"""The rollout's state file: approval, calibration, check windows, coverage, trips, lease.

Usage: rollout_state.py <sub> --folder <dir> [options]
  init | approve --quote | calibrate --quote --check-end <ms>
  windows --now <ms> (also prints next_step_window: start ms and local cron fields) | record-check --start --end --verdict --report [--session-verdict --reason]
  record-pooled --start --end --verdict --report | record-uncovered --start --end --why
  adopt-baseline --version --new --at [--quote]
  open-trip --kind --summary | resolve-trip --id --resolution
  lease claim|refresh|release --owner-name --owner-id --now [--go-quote]
  finish --quote
  validate-config [--allow-placeholders] [--only <top-level keys, comma separated>]: prints a JSON list of {path, problem}; needs no state.json
Exit 0 ok, 1 refused, 64 config or usage error.
"""
import argparse
import datetime as dt
import json
import os
import pathlib
import re
import sys

import nr_gate
import rm_common

VERDICTS = ("clean", "trip", "hard", "thin", "short", "empty")
SETTLE_MS = 5 * 60_000
LATE_FIRE_MS = 30 * 60_000


class Refused(Exception):
    pass


def registry_dir(env=os.environ):
    if env.get("ROLLOUT_MANAGER_HOME"):
        return pathlib.Path(env["ROLLOUT_MANAGER_HOME"])
    return pathlib.Path.home() / ".claude" / "rollout-manager"


def flip_time(state):
    return state["steps"][-1]["at"] if state.get("steps") else None


def watched_from(state):
    """When this rung's evidence starts counting: the flip, or plan approval on an adopted rung; None before any step."""
    flip = flip_time(state)
    approved_at = (state.get("plan") or {}).get("approved_at")
    if flip is not None and state["steps"][-1]["how"] == "adopted" and approved_at:
        return max(flip, approved_at)
    return flip


def step_at(state, t):
    """The percentage in force at time t, or None before the first step."""
    pct = None
    for s in state.get("steps", []):
        if s["at"] <= t:
            pct = s["to"]
    return pct


def baseline_reach_ms(config):
    """How far before a window's start the gates read their baseline."""
    offsets = [int(g.get("baseline", {}).get("offset_hours", 168) * rm_common.HOUR)
               for g in config.get("gates", []) if g.get("rule") == "max_ratio_vs_baseline"]
    return max(offsets, default=0)


def retention_shortfall_ms(config):
    """How far the slowest check's baseline reach, settle time and late-fire margin overrun retention; 0 when it fits."""
    slowest = max((rm_common.cadence_ms(config, band["max_pct"]) for band in config["cadence"]), default=0)
    need = baseline_reach_ms(config) + slowest + SETTLE_MS + LATE_FIRE_MS
    return max(0, need - config["newrelic"].get("retention_days", 8) * rm_common.DAY)


def due_windows(state, config, now_ms):
    """Settled windows since the last check, each [start, end, step]; a window never spans a flip."""
    start = state.get("last_end") or flip_time(state)
    if start is None:
        return {"due": [], "expired": []}
    flips = sorted(s["at"] for s in state.get("steps", []))
    retention_start = now_ms - config["newrelic"].get("retention_days", 8) * rm_common.DAY
    reach = baseline_reach_ms(config)
    settled_until = now_ms - SETTLE_MS
    due, expired = [], []
    while True:
        pct = step_at(state, start)
        boundary = next((f for f in flips if f > start), None)
        end = start + rm_common.cadence_ms(config, pct)
        if boundary is not None:
            end = min(end, boundary)
        if end > settled_until:
            break
        (expired if start - reach < retention_start else due).append([start, end, pct])
        start = end
    return {"due": due, "expired": expired}


def next_step_window(config, now_ms, tz=None):
    """The next step-window start after now, as epoch ms and local cron fields; None when no day matches."""
    ladder = config.get("ladder", {})
    start_minute, _ = rm_common.parse_window(ladder["step_window_utc"])
    midnight = now_ms - now_ms % rm_common.DAY
    for day in range(8):
        start = midnight + day * rm_common.DAY + start_minute * 60_000
        if start > now_ms and rm_common.weekday(start) in ladder["step_days"]:
            local = dt.datetime.fromtimestamp(start / 1000, tz=tz).astimezone(tz)
            return {"start": start, "cron": f"{local.minute} {local.hour} {local.day} {local.month} *"}
    return None


def gaps(state, since_ms, until_ms):
    covered = sorted((c["start"], c["end"]) for c in state.get("checks", []))
    out, cursor = [], since_ms
    for start, end in covered:
        if end <= cursor:
            continue
        if start >= until_ms:
            break
        if start > cursor:
            out.append([cursor, start])
        cursor = max(cursor, end)
    if cursor < until_ms:
        out.append([cursor, until_ms])
    return out


def open_trips(state):
    return [t for t in state.get("trips", []) if t.get("resolved_at") is None]


def lease_age_ms(state, now_ms):
    lease = state.get("lease")
    return None if not lease else now_ms - lease["heartbeat_at"]


def _registry_update(env, change):
    path = registry_dir(env) / "active.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    with rm_common.state_lock(path):
        try:
            registry = rm_common.read_json(path)
        except FileNotFoundError:
            registry = {"rollouts": []}
        registry["rollouts"] = change(registry.get("rollouts", []))
        rm_common.write_json_atomic(path, registry)


def _sync_registry(args, paths, env):
    path = str(paths["state"].parent.resolve())
    if args.cmd == "approve":
        entry = {"path": path, "flag": rm_common.load_doc(paths["config"], "config")["flag"]["key"]}
        _registry_update(env, lambda rows: [r for r in rows if r["path"] != path] + [entry])
    elif args.cmd == "finish":
        _registry_update(env, lambda rows: [r for r in rows if r["path"] != path])


def _need_span(args, now):
    if args.start >= args.end:
        raise Refused("--start must be before --end")
    if args.end > now:
        raise Refused("--end is in the future")


def _need(text, what):
    if not (text or "").strip():
        raise Refused(f"{what} must not be empty")


def cmd_init(paths, args, now, env):
    if paths["state"].exists():
        raise Refused(f"{paths['state']} already exists")
    return {"schema_version": rm_common.SCHEMA_VERSION, "plan": None, "calibrated": None,
            "flag_version": None, "flag_weights": None, "steps": [], "checks": [], "uncovered": [],
            "last_end": None, "trips": [], "lease": None, "done": False}, {"created": str(paths["state"])}


def _shas(paths):
    return {"plan_sha": rm_common.file_sha(paths["plan"]), "config_sha": rm_common.file_sha(paths["config"])}


def cmd_approve(paths, state, args, now, env):
    _need(args.quote, "--quote")
    config = rm_common.load_doc(paths["config"], "config")
    config["flag"]["key"]
    shortfall = retention_shortfall_ms(config)
    if shortfall:
        raise Refused(f"newrelic.retention_days is {-(-shortfall // rm_common.HOUR)} h short of the slowest cadence "
                      "plus the baseline offset, settle time and a late cron fire; every check at that cadence would expire")
    state["plan"] = {"approved_at": now, "quote": args.quote, **_shas(paths)}
    return state["plan"]


def cmd_calibrate(paths, state, args, now, env):
    _need(args.quote, "--quote")
    if not state.get("plan"):
        raise Refused("the plan is not approved yet")
    check = next((c for c in state["checks"] if c["end"] == args.check_end), None)
    if check is None:
        raise Refused(f"no recorded check ends at {args.check_end}")
    if check["start"] < state["plan"]["approved_at"]:
        raise Refused("the calibration check must start after the plan was approved")
    state["calibrated"] = {"at": now, "quote": args.quote, "check_end": args.check_end}
    state["plan"].update(_shas(paths))
    return {"calibrated": state["calibrated"], "plan": state["plan"]}


def cmd_windows(paths, state, args, now, env):
    if args.now > now:
        raise Refused("--now is ahead of the clock")
    config = rm_common.load_doc(paths["config"], "config")
    result = due_windows(state, config, args.now)
    if result["expired"]:
        first, last = result["expired"][0][0], result["expired"][-1][1]
        state["uncovered"].append({"start": first, "end": last, "why": "past retention"})
        state["last_end"] = max(state.get("last_end") or 0, last)
    return {"due": result["due"], "recorded_uncovered": result["expired"],
            "next_step_window": next_step_window(config, args.now)}


def _need_one_window(state, config, args):
    if any(args.start < f < args.end for f in (s["at"] for s in state.get("steps", []))):
        raise Refused("--start and --end span a step flip; record one check per step")
    if args.end - args.start > rm_common.cadence_ms(config, step_at(state, args.start)):
        raise Refused("the span is longer than one cadence window; record one check per window")


def _need_verdict(verdict):
    if verdict not in VERDICTS:
        raise rm_common.UsageError(f"verdict {verdict!r} is not one of {VERDICTS}")


def _span_summary(label, args):
    return f"{label} {rm_common.iso_z(args.start)} to {rm_common.iso_z(args.end)}: {args.verdict}"


def cmd_record_check(paths, state, args, now, env):
    _need_span(args, now)
    _need_one_window(state, rm_common.load_doc(paths["config"], "config"), args)
    for verdict in filter(None, (args.verdict, args.session_verdict)):
        _need_verdict(verdict)
    if args.session_verdict and not (args.reason or "").strip():
        raise Refused("a session verdict needs --reason")
    if args.verdict in ("thin", "short", "empty") and args.session_verdict == "clean":
        raise Refused(f"a {args.verdict} result is never clean")
    if args.verdict in ("thin", "empty") and args.session_verdict == "short":
        raise Refused(f"a {args.verdict} result is never short")
    if args.verdict == "thin" and args.session_verdict == "empty":
        raise Refused("a thin result is never empty")
    check = {"start": args.start, "end": args.end, "verdict": args.verdict,
             "session_verdict": args.session_verdict, "reason": args.reason, "report": args.report}
    state["checks"].append(check)
    state["last_end"] = max(state.get("last_end") or 0, args.end)
    kind = next((v for v in (args.verdict, args.session_verdict) if v in ("trip", "hard")), None)
    if kind:
        summary = _span_summary("check", args)
        if args.session_verdict:
            summary += f" (session verdict {args.session_verdict}: {args.reason})"
        _open_trip(state, now, kind, summary)
    return {"recorded": check, "open_trips": open_trips(state)}


def cmd_record_pooled(paths, state, args, now, env):
    _need_span(args, now)
    _need_verdict(args.verdict)
    flip, watched = flip_time(state), watched_from(state)
    if flip is None or not flip <= args.start <= watched:
        raise Refused("a pooled check starts between the current step's flip and the point its evidence "
                      "starts counting (the flip, or plan approval on an adopted step)")
    current = [p for p in state.get("pooled", []) if flip <= p["start"] <= watched]
    if current and args.end <= max(p["end"] for p in current):
        raise Refused("a pooled check must end after the newest pooled check for this step")
    record = {"start": args.start, "end": args.end, "verdict": args.verdict, "report": args.report,
              "recorded_at": now}
    state.setdefault("pooled", []).append(record)
    severity = {"trip": 1, "hard": 2}
    opened = [severity[t["kind"]] for t in state["trips"] if t.get("source") == "pooled" and t["opened_at"] >= flip]
    if severity.get(args.verdict, 0) > max(opened, default=0):
        _open_trip(state, now, args.verdict, _span_summary("pooled check", args), source="pooled")
    return {"recorded": record, "open_trips": open_trips(state)}


def cmd_record_uncovered(paths, state, args, now, env):
    _need(args.why, "--why")
    _need_span(args, now)
    entry = {"start": args.start, "end": args.end, "why": args.why}
    state["uncovered"].append(entry)
    state["last_end"] = max(state.get("last_end") or 0, args.end)
    return entry


def cmd_adopt_baseline(paths, state, args, now, env):
    if not 0 <= args.new <= rm_common.FULL:
        raise rm_common.UsageError("--new is in thousandths, 0 to 100000")
    state["calibrated"] = None
    state["flag_version"] = args.version
    state["flag_weights"] = {"new": args.new, "old": rm_common.FULL - args.new}
    state["steps"].append({"from": None, "to": args.new / 1000, "version": args.version,
                           "at": args.at, "how": "adopted", "quote": args.quote})
    return {"flag_version": args.version, "flag_weights": state["flag_weights"]}


def _open_trip(state, now, kind, summary, source=None):
    trip = {"id": f"t{len(state['trips']) + 1}", "opened_at": now, "kind": kind, "summary": summary,
            "resolved_at": None, "resolution": None, **({"source": source} if source else {})}
    state["trips"].append(trip)
    return trip


def cmd_open_trip(paths, state, args, now, env):
    _need(args.summary, "--summary")
    return _open_trip(state, now, args.kind, args.summary)


def cmd_resolve_trip(paths, state, args, now, env):
    _need(args.resolution, "--resolution")
    trip = next((t for t in state["trips"] if t["id"] == args.id), None)
    if trip is None or trip["resolved_at"] is not None:
        raise Refused(f"no open trip {args.id!r}")
    trip.update(resolved_at=now, resolution=args.resolution)
    return trip


def cmd_lease(paths, state, args, now, env):
    if args.now > now:
        raise Refused("--now is ahead of the clock")
    lease = state.get("lease")
    mine = lease is not None and lease["owner_id"] == args.owner_id
    if args.action == "claim":
        if lease and not mine:
            config = rm_common.load_doc(paths["config"], "config")
            age, limit = args.now - lease["heartbeat_at"], 2 * rm_common.cadence_ms(config, rm_common.current_step(state))
            if age <= limit:
                raise Refused(f"lease held by {lease['owner_name']} (heartbeat {age // 60000} min ago)")
            if not (args.go_quote or "").strip():
                raise Refused(f"lease held by {lease['owner_name']} is stale "
                              f"({age // 60000} min); taking it over needs the user's go")
        state["lease"] = {"owner_name": args.owner_name, "owner_id": args.owner_id, "heartbeat_at": args.now}
    elif args.action == "refresh":
        if not mine:
            raise Refused("this session does not hold the lease")
        lease["heartbeat_at"] = args.now
    else:
        if lease and not mine and not (args.go_quote or "").strip():
            raise Refused("this session does not hold the lease")
        state["lease"] = None
    return {"lease": state["lease"]}


def cmd_finish(paths, state, args, now, env):
    _need(args.quote, "--quote")
    state["done"] = True
    state["lease"] = None
    return {"done": True}


GATE_ROLES = ("errors", "wrong_host", "latency", "volume", "cohort", "extra")
SOURCE_KINDS = ("aggregate", "facet", "raw")
QUERY_PLACEHOLDERS = ("since", "until", "sites", "exclusions")
TOP_LEVEL_KEYS = ("schema_version", "flag", "ladder", "cadence", "contexts", "newrelic", "gates", "hard",
                  "exclusions", "flag_off_grant", "rollback_lag_measured", "hold_at_100_days")
STRING_LITERAL = re.compile(r"'(?:[^'\\]|\\.)*'")
PLACEHOLDER_VALUE = re.compile(r"<[A-Za-z][\w.-]*>|\b(?:REPLACE\w*|TODO|CHANGEME)\b|^example-|^0{5,}$")


def _is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _is_text(value):
    return isinstance(value, str) and bool(value.strip())


class _Problems:
    def __init__(self):
        self.items = []

    def add(self, path, text):
        self.items.append({"path": path, "problem": text})

    def text(self, container, key, path):
        if not _is_text(container.get(key)):
            self.add(path, "needs a non-empty string")

    def number(self, container, key, path, *, required=False, minimum=None, above=None, maximum=None,
               integer=False):
        if key not in container:
            if required:
                self.add(path, "is required")
            return
        value = container[key]
        if not _is_number(value):
            self.add(path, f"must be a number, got {value!r}")
        elif integer and not isinstance(value, int):
            self.add(path, f"must be an integer, got {value!r}")
        elif ((minimum is not None and value < minimum) or (above is not None and value <= above)
              or (maximum is not None and value > maximum)):
            self.add(path, f"is out of range: {value!r}")

    def listing(self, container, key, path, *, required=False):
        if key not in container:
            if required:
                self.add(path, "is required")
            return None
        if not isinstance(container[key], list):
            self.add(path, "must be a list")
            return None
        return container[key]

    def mapping(self, container, key, path, *, required=True):
        if key not in container:
            if required:
                self.add(path, "is required")
            return None
        if not isinstance(container[key], dict):
            self.add(path, "must be an object")
            return None
        return container[key]


def _check_flag(config, out):
    flag = out.mapping(config, "flag", "flag")
    if flag is None:
        return
    for key in ("project", "environment", "key", "context_kind"):
        out.text(flag, key, f"flag.{key}")
    if flag.get("kind") not in ("backend", "app"):
        out.add("flag.kind", f"must be backend or app, got {flag.get('kind')!r}")
    if not isinstance(flag.get("new_path_variation"), bool):
        out.add("flag.new_path_variation", "must be true or false")
    part = flag.get("moving_part")
    if part != "fallthrough" and not (isinstance(part, dict) and _is_text(part.get("rule_id"))):
        out.add("flag.moving_part", 'must be "fallthrough" or {"rule_id": "<id>"}')
    for key in ("bucket_by", "rule_label"):
        if flag.get(key) is not None and not _is_text(flag[key]):
            out.add(f"flag.{key}", "must be null or a non-empty string")
    envs = out.listing(flag, "test_environments", "flag.test_environments")
    if envs is not None and not all(_is_text(e) for e in envs):
        out.add("flag.test_environments", "must hold non-empty strings")
    out.number(flag, "version_ceiling", "flag.version_ceiling", above=0, maximum=1)


def _is_percentage_key(key):
    try:
        return 0 < float(key) <= 100 and key == f"{float(key):g}"
    except ValueError:
        return False


def _check_ladder(config, out):
    ladder = out.mapping(config, "ladder", "ladder")
    if ladder is None:
        return
    steps = out.listing(ladder, "steps", "ladder.steps", required=True)
    if steps is not None and (not steps or not all(_is_number(s) and 0 < s <= 100 for s in steps)
                              or steps != sorted(set(steps))):
        out.add("ladder.steps", "must be a non-empty, strictly ascending list of percentages above 0 up to 100")
    dwell = out.mapping(ladder, "dwell_hours", "ladder.dwell_hours")
    for key, hours in (dwell or {}).items():
        path = f"ladder.dwell_hours.{key}"
        if not _is_percentage_key(key):
            out.add(path, "must be a percentage above 0 up to 100, written as policy reads it (37, 12.5)")
        elif not _is_number(hours) or hours <= 0:
            out.add(path, f"must be hours above 0, got {hours!r}")
    out.number(ladder, "auto_ceiling", "ladder.auto_ceiling", minimum=0)
    window = ladder.get("step_window_utc")
    if not isinstance(window, str):
        out.add("ladder.step_window_utc", f"must be a string HH:MM-HH:MM, got {window!r}")
    else:
        try:
            rm_common.parse_window(window)
        except rm_common.UsageError as error:
            out.add("ladder.step_window_utc", str(error))
    days = ladder.get("step_days")
    if (not isinstance(days, list) or not days or not all(isinstance(d, str) for d in days)
            or not set(days) <= set(rm_common.WEEKDAYS)):
        out.add("ladder.step_days", f"must be a non-empty list drawn from {rm_common.WEEKDAYS}")


def _check_cadence(config, out):
    bands = out.listing(config, "cadence", "cadence", required=True)
    if bands is None:
        return
    top = 0
    previous = None
    for i, band in enumerate(bands):
        path = f"cadence[{i}]"
        if not isinstance(band, dict):
            out.add(path, "must be an object")
            continue
        out.number(band, "max_pct", f"{path}.max_pct", required=True, above=0)
        out.number(band, "hours", f"{path}.hours", required=True, above=0)
        if _is_number(band.get("max_pct")):
            if previous is not None and band["max_pct"] <= previous:
                out.add(f"{path}.max_pct", f"must be above the previous band's max_pct {previous:g}")
            previous = band["max_pct"]
            top = max(top, band["max_pct"])
    ladder = config.get("ladder")
    steps = ladder.get("steps") if isinstance(ladder, dict) else None
    reach = max((s for s in steps if _is_number(s)), default=100) if isinstance(steps, list) else 100
    if not bands or top < reach:
        out.add("cadence", f"no band covers up to {reach:g}%")


def _check_entries(contexts, key, out):
    entries = out.listing(contexts, key, f"contexts.{key}")
    for i, entry in enumerate(entries or []):
        path = f"contexts.{key}[{i}]"
        if not isinstance(entry, dict) or not _is_text(entry.get("key")):
            out.add(f"{path}.key", "needs a non-empty string")
        elif not isinstance(entry.get("attributes", {}), dict):
            out.add(f"{path}.attributes", "must be an object")


def _check_query(path, query, out, *, sites_allowed=False):
    if not _is_text(query):
        out.add(path, "needs a query string")
        return
    try:
        nr_gate.render(query, 0, 1, sites=["x"])
    except rm_common.UsageError as error:
        out.add(path, str(error))
    outside_literals = STRING_LITERAL.sub("''", query)
    for name in sorted(set(re.findall(r"\{(\w+)\}", outside_literals)) - set(QUERY_PLACEHOLDERS)):
        out.add(f"{path}.placeholder", f"unknown placeholder {{{name}}}")
    if "{sites}" in query and not sites_allowed:
        out.add(f"{path}.sites", "{sites} is only allowed in the baseline query of a max_ratio_vs_baseline gate")


def _alias_pattern(alias):
    return rf"(?i:\bAS)\s+{alias}(?!\w)"


def _check_source(path, src, out, *, needs_n=False, sites_allowed=False):
    if not isinstance(src, dict):
        out.add(path, "must be an object")
        return
    kind = src.get("kind")
    if kind not in SOURCE_KINDS:
        out.add(f"{path}.kind", f"must be one of {SOURCE_KINDS}, got {kind!r}")
    if "ranking" in src and not isinstance(src["ranking"], bool):
        out.add(f"{path}.ranking", "must be true or false")
    query = src.get("query")
    _check_query(f"{path}.query", query, out, sites_allowed=sites_allowed and kind == "raw")
    if kind == "raw":
        if not _is_text(src.get("value_field")):
            out.add(f"{path}.value_field", "needs a non-empty string")
        stat_name = src.get("stat", "count")
        if not isinstance(stat_name, str):
            out.add(f"{path}.stat", f"must be a string, got {stat_name!r}")
        else:
            try:
                nr_gate.stat([1], stat_name)
            except rm_common.UsageError as error:
                out.add(f"{path}.stat", str(error))
    elif kind in ("aggregate", "facet") and _is_text(query):
        for alias in ("value", "n") if needs_n else ("value",):
            if not re.search(_alias_pattern(alias), query):
                out.add(f"{path}.query.alias", f"must alias a column AS {alias}")


def _check_old_path(path, gate, config, out):
    old_path = out.mapping(gate, "old_path", f"{path}.old_path", required=False)
    if old_path is None:
        return
    source = out.mapping(old_path, "source", f"{path}.old_path.source")
    if source is not None:
        _check_source(f"{path}.old_path.source", source, out)
        query = source.get("query")
        if source.get("kind") in SOURCE_KINDS and source["kind"] != "facet":
            out.add(f"{path}.old_path.source.kind", "an old_path source must be a facet source so sites can be counted")
        if _is_text(query) and not re.search(r"\bFACET\b", query, re.I):
            out.add(f"{path}.old_path.source.query.facet", "an old_path source query needs a FACET clause on the site")
        if config.get("exclusions") and "{exclusions}" not in str(query):
            out.add(f"{path}.old_path.source.query.exclusions",
                    "exclusions are configured but the query has no {exclusions}")
    n_source = out.mapping(old_path, "n_source", f"{path}.old_path.n_source")
    if n_source is not None:
        _check_source(f"{path}.old_path.n_source", n_source, out)


def _check_downstream(path, gate, out):
    if "downstream" not in gate:
        return
    entries = gate["downstream"]
    if not isinstance(entries, list) or not entries:
        out.add(f"{path}.downstream", "must be a non-empty list")
        return
    names = set()
    for j, entry in enumerate(entries):
        where = f"{path}.downstream[{j}]"
        if not isinstance(entry, dict):
            out.add(where, "must be an object")
            continue
        name = entry.get("name")
        if not _is_text(name):
            out.add(f"{where}.name", "needs a non-empty string")
        elif name in names:
            out.add(f"{where}.name", f"duplicates another downstream name {name!r}")
        else:
            names.add(name)
        own = entry.get("self")
        if not isinstance(own, list) or not own or not all(_is_text(v) for v in own):
            out.add(f"{where}.self", "must be a non-empty list of non-empty strings")
        if "min_n" not in entry:
            out.add(f"{where}.min_n", "is required")
        else:
            out.number(entry, "min_n", f"{where}.min_n", above=0)
        source = out.mapping(entry, "source", f"{where}.source")
        if source is None:
            continue
        _check_source(f"{where}.source", source, out, needs_n=True)
        if source.get("kind") in SOURCE_KINDS and source["kind"] != "facet":
            out.add(f"{where}.source.kind", "a downstream source needs a facet source on the caller")
        if _is_text(source.get("query")) and not re.search(r"\bFACET\b", source["query"], re.I):
            out.add(f"{where}.source.query.facet", "a downstream query needs a FACET clause on the caller")


def _refuse_ranking(path, gate, out):
    sources = {"source": gate.get("source"), "n_source": gate.get("n_source")}
    old_path = gate.get("old_path")
    if isinstance(old_path, dict):
        sources["old_path.source"] = old_path.get("source")
        sources["old_path.n_source"] = old_path.get("n_source")
    downstream = gate.get("downstream")
    for j, entry in enumerate(downstream if isinstance(downstream, list) else []):
        if isinstance(entry, dict):
            sources[f"downstream[{j}].source"] = entry.get("source")
    for where, source in sources.items():
        if isinstance(source, dict) and source.get("ranking") is True:
            out.add(f"{path}.{where}.ranking",
                    "the wider-outage check needs complete counts, and ranking hides a result cut off at its LIMIT")


def _check_gate(i, gate, config, accounts, out):
    path = f"gates[{i}]"
    if not isinstance(gate, dict):
        out.add(path, "must be an object")
        return
    out.text(gate, "name", f"{path}.name")
    role = gate.get("role")
    if role not in GATE_ROLES:
        out.add(f"{path}.role", f"must be one of {GATE_ROLES}, got {role!r}")
    account = gate.get("account", "main")
    if not isinstance(account, str) or account not in accounts:
        out.add(f"{path}.account", f"{account!r} is not a key of newrelic.accounts")
    out.number(gate, "min_n", f"{path}.min_n", minimum=0)
    rule = gate.get("rule")
    judged = role not in ("errors", "wrong_host")
    if (judged or rule is not None) and (not isinstance(rule, str) or rule not in nr_gate.RULES):
        out.add(f"{path}.rule", f"must be one of {nr_gate.RULES}, got {rule!r}")
        rule = None
    out.number(gate, "threshold", f"{path}.threshold", minimum=0,
               maximum=1 if rule in nr_gate.SHARE_RULES else None)
    out.number(gate, "per", f"{path}.per", above=0)
    out.number(gate, "threshold_factor", f"{path}.threshold_factor", minimum=0)
    if judged and "threshold" not in gate:
        if rule not in nr_gate.SHARE_RULES:
            out.add(f"{path}.threshold", "is required")
        elif not _is_number(gate.get("threshold_factor")):
            out.add(f"{path}.threshold_factor", "needs threshold or threshold_factor")
    min_n = gate.get("min_n")
    wants_n = _is_number(min_n) and min_n > 0
    needs_n = (role == "wrong_host" or rule == "max_rate" or rule in nr_gate.SHARE_RULES
               or (wants_n and role != "errors"))
    source = out.mapping(gate, "source", f"{path}.source")
    if source is not None:
        _check_source(f"{path}.source", source, out, needs_n=needs_n)
        if "sites_field" in source and source.get("kind") != "raw":
            out.add(f"{path}.source.sites_field", "is only read from a raw source")
    facet_rules = {
        "errors": ("an errors gate needs a facet source so sites can be counted",
                   "an errors gate query needs a FACET clause on the site"),
        "wrong_host": ("a wrong_host gate needs a facet source so each host is judged alone",
                       "a wrong_host gate query needs a FACET clause on the host"),
    }
    if role in facet_rules:
        kind_message, facet_message = facet_rules[role]
        if source is not None and source.get("kind") in SOURCE_KINDS and source["kind"] != "facet":
            out.add(f"{path}.source.kind", kind_message)
        if source is not None and _is_text(source.get("query")) and not re.search(r"\bFACET\b", source["query"], re.I):
            out.add(f"{path}.source.query.facet", facet_message)
    if "old_path" in gate and role != "errors":
        out.add(f"{path}.old_path", "only an errors gate takes old_path")
    if "downstream" in gate and role != "errors":
        out.add(f"{path}.downstream", "only an errors gate takes downstream")
    if role == "errors":
        n_source = out.mapping(gate, "n_source", f"{path}.n_source")
        if n_source is not None:
            _check_source(f"{path}.n_source", n_source, out)
        if config.get("exclusions") and source and "{exclusions}" not in str(source.get("query")):
            out.add(f"{path}.source.query.exclusions", "exclusions are configured but the query has no {exclusions}")
        _check_old_path(path, gate, config, out)
        _check_downstream(path, gate, out)
        if "old_path" in gate or "downstream" in gate:
            _refuse_ranking(path, gate, out)
    other = {"max_ratio_vs_baseline": "baseline", "max_ratio_vs_control": "control"}.get(rule)
    if other:
        side = out.mapping(gate, other, f"{path}.{other}")
        if side is not None:
            _check_source(f"{path}.{other}", side, out, needs_n=wants_n,
                          sites_allowed=rule == "max_ratio_vs_baseline")
            if other == "baseline":
                out.number(side, "offset_hours", f"{path}.baseline.offset_hours", above=0)
            if "{sites}" in str(side.get("query")) and not _is_text((source or {}).get("sites_field")):
                out.add(f"{path}.source.sites_field", "is required because the baseline query uses {sites}")


def _check_contexts(config, accounts, out):
    contexts = out.mapping(config, "contexts", "contexts")
    if contexts is None:
        return
    for key in ("internal", "excluded"):
        _check_entries(contexts, key, out)
    targets = out.listing(contexts, "internal_targets", "contexts.internal_targets")
    if targets is not None and not all(_is_text(t) for t in targets):
        out.add("contexts.internal_targets", "must hold non-empty strings")
    out.number(contexts, "sample_size", "contexts.sample_size", above=0, integer=True)
    out.number(contexts, "min_call_interval_seconds", "contexts.min_call_interval_seconds", minimum=0)
    attributes = out.listing(contexts, "segment_attributes", "contexts.segment_attributes")
    if attributes is not None and not all(_is_text(a) for a in attributes):
        out.add("contexts.segment_attributes", "must hold non-empty strings")
    sample = out.mapping(contexts, "sample", "contexts.sample")
    if sample is None:
        return
    if "fixed" in sample:
        _check_entries(sample, "fixed", out)
    elif "nrql" not in sample:
        out.add("contexts.sample", 'needs "fixed" or "nrql"')
    else:
        _check_query("contexts.sample.nrql", sample["nrql"], out)
        out.text(sample, "key_field", "contexts.sample.key_field")
        sample_account = sample.get("account")
        if not isinstance(sample_account, str) or sample_account not in accounts:
            out.add("contexts.sample.account", f"{sample.get('account')!r} is not a key of newrelic.accounts")
        fields = out.mapping(sample, "attribute_fields", "contexts.sample.attribute_fields", required=False)
        for attribute, field in (fields or {}).items():
            if not _is_text(field):
                out.add(f"contexts.sample.attribute_fields.{attribute}", "needs a non-empty string")


def _placeholder_paths(node, path=""):
    if isinstance(node, dict):
        for key, value in node.items():
            yield from _placeholder_paths(value, f"{path}.{key}" if path else str(key))
    elif isinstance(node, list):
        for i, value in enumerate(node):
            yield from _placeholder_paths(value, f"{path}[{i}]")
    elif isinstance(node, str) and PLACEHOLDER_VALUE.search(node):
        yield path, node


def _check_raw_limits(gates, out):
    for i, gate in enumerate(gates):
        if not isinstance(gate, dict):
            continue
        for key, src in nr_gate.gate_sources(gate):
            if isinstance(src, dict) and src.get("kind") == "raw" and _is_text(src.get("query")):
                try:
                    nr_gate.require_limit_max(src["query"])
                except rm_common.UsageError as error:
                    out.add(f"gates[{i}].{key}.query.limit", str(error))


def config_problems(config, *, allow_placeholders=False):
    """Problems in a parsed config.json as [{path, problem}]; empty when the scripts can read it."""
    try:
        return _config_problems(config, allow_placeholders)
    except Exception as error:
        return [{"path": "", "problem": f"{type(error).__name__}: {error}"}]


def _config_problems(config, allow_placeholders):
    out = _Problems()
    if config.get("schema_version") != rm_common.SCHEMA_VERSION:
        out.add("schema_version", f"is {config.get('schema_version')!r}; this skill reads {rm_common.SCHEMA_VERSION}")
    _check_flag(config, out)
    _check_ladder(config, out)
    _check_cadence(config, out)
    newrelic = out.mapping(config, "newrelic", "newrelic")
    accounts = {}
    if newrelic is not None:
        accounts = out.mapping(newrelic, "accounts", "newrelic.accounts") or {}
        if not accounts:
            out.add("newrelic.accounts", "needs at least one account")
        for name, account_id in accounts.items():
            if not (isinstance(account_id, str) and account_id.isdigit()):
                out.add(f"newrelic.accounts.{name}", f"must be an account id of digits, got {account_id!r}")
        out.number(newrelic, "retention_days", "newrelic.retention_days", above=0)
    _check_contexts(config, accounts, out)
    gates = out.listing(config, "gates", "gates", required=True)
    for i, gate in enumerate(gates or []):
        _check_gate(i, gate, config, accounts, out)
    _check_raw_limits(gates or [], out)
    hard = out.mapping(config, "hard", "hard")
    if hard is not None:
        out.number(hard, "min_sites", "hard.min_sites", required=True, minimum=1, integer=True)
        out.number(hard, "max_rate_pct", "hard.max_rate_pct", required=True, minimum=0)
        out.number(hard, "wrong_host_share", "hard.wrong_host_share", required=True, above=0, maximum=1)
        out.number(hard, "min_rows_for_rate", "hard.min_rows_for_rate", required=True, minimum=0)
    for i, entry in enumerate(out.listing(config, "exclusions", "exclusions") or []):
        for key in ("where", "reason"):
            if not isinstance(entry, dict) or not _is_text(entry.get(key)):
                out.add(f"exclusions[{i}].{key}", "needs a non-empty string")
    for key in ("flag_off_grant", "rollback_lag_measured"):
        if key in config and not isinstance(config[key], bool):
            out.add(key, "must be true or false")
    out.number(config, "hold_at_100_days", "hold_at_100_days", minimum=0)
    if not allow_placeholders:
        for path, value in _placeholder_paths(config):
            out.add(path, f"placeholder value still present: {value!r}")
    return out.items


def cmd_validate_config(paths, args):
    try:
        config = rm_common.read_json(paths["config"])
    except FileNotFoundError:
        return [{"path": "config.json", "problem": f"not found: {paths['config']}"}]
    except (json.JSONDecodeError, UnicodeDecodeError) as error:
        return [{"path": "config.json", "problem": f"is not valid UTF-8 JSON: {error}"}]
    if not isinstance(config, dict):
        return [{"path": "config.json", "problem": "must be a JSON object"}]
    wanted = None
    if args.only:
        wanted = {name.strip() for name in args.only.split(",")}
        unknown = sorted(wanted - set(TOP_LEVEL_KEYS))
        if unknown:
            raise rm_common.UsageError(f"--only names unknown top-level keys {unknown}; known: {list(TOP_LEVEL_KEYS)}")
    problems = config_problems(config, allow_placeholders=args.allow_placeholders)
    if wanted is not None:
        problems = [p for p in problems if not p["path"] or re.split(r"[.\[]", p["path"], maxsplit=1)[0] in wanted]
    return problems


def _parser():
    parser = argparse.ArgumentParser(description="Rollout state file operations.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    def add(name, *options):
        p = sub.add_parser(name)
        p.add_argument("--folder", required=True)
        for flag, kind, required in options:
            p.add_argument(flag, type=kind, required=required)
        return p

    add("init")
    add("approve", ("--quote", str, True))
    add("calibrate", ("--quote", str, True), ("--check-end", int, True))
    add("windows", ("--now", int, True))
    add("record-check", ("--start", int, True), ("--end", int, True), ("--verdict", str, True),
        ("--report", str, True), ("--session-verdict", str, False), ("--reason", str, False))
    add("record-pooled", ("--start", int, True), ("--end", int, True), ("--verdict", str, True),
        ("--report", str, True))
    add("record-uncovered", ("--start", int, True), ("--end", int, True), ("--why", str, True))
    add("adopt-baseline", ("--version", int, True), ("--new", int, True), ("--at", int, True),
        ("--quote", str, False))
    add("open-trip", ("--kind", str, True), ("--summary", str, True))
    add("resolve-trip", ("--id", str, True), ("--resolution", str, True))
    lease = add("lease", ("--owner-name", str, True), ("--owner-id", str, True), ("--now", int, True),
                ("--go-quote", str, False))
    lease.add_argument("action", choices=["claim", "refresh", "release"])
    add("finish", ("--quote", str, True))
    check = add("validate-config", ("--only", str, False))
    check.add_argument("--allow-placeholders", action="store_true")
    return parser


COMMANDS = {"approve": cmd_approve, "calibrate": cmd_calibrate, "windows": cmd_windows,
            "record-check": cmd_record_check, "record-pooled": cmd_record_pooled,
            "record-uncovered": cmd_record_uncovered,
            "adopt-baseline": cmd_adopt_baseline, "open-trip": cmd_open_trip,
            "resolve-trip": cmd_resolve_trip, "lease": cmd_lease, "finish": cmd_finish}


def main(argv=None, *, now=rm_common.now_ms, env=os.environ):
    args = _parser().parse_args(argv)
    paths = rm_common.folder_paths(args.folder)
    if args.cmd == "validate-config":
        try:
            problems = cmd_validate_config(paths, args)
        except rm_common.UsageError as error:
            print(str(error), file=sys.stderr)
            return 64
        rm_common.emit(problems, f"validate-config: {len(problems)} problem(s)" if problems else "validate-config: ok")
        return 64 if problems else 0
    try:
        with rm_common.state_lock(paths["state"]):
            if args.cmd == "init":
                state, result = cmd_init(paths, args, now(), env)
            else:
                state = rm_common.load_doc(paths["state"], "state")
                result = COMMANDS[args.cmd](paths, state, args, now(), env)
            rm_common.write_json_atomic(paths["state"], state)
            _sync_registry(args, paths, env)
    except (Refused, rm_common.Locked) as error:
        print(f"refused: {error}", file=sys.stderr)
        return 1
    except rm_common.UsageError as error:
        print(str(error), file=sys.stderr)
        return 64
    except OSError as error:
        print(f"could not write {paths['state']}: {error}", file=sys.stderr)
        return 1
    rm_common.emit(result, f"{args.cmd}: ok")
    return 0


if __name__ == "__main__":
    sys.exit(main())
