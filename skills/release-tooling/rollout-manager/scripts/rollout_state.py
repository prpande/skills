"""The rollout's state file: approval, calibration, check windows, coverage, trips, lease.

Usage: rollout_state.py <sub> --folder <dir> [options]
  init | approve --quote | calibrate --quote --check-end <ms>
  windows --now <ms> (also prints next_step_window: start ms and local cron fields) | record-check --start --end --verdict --report [--session-verdict --reason]
  record-uncovered --start --end --why | adopt-baseline --version --new --at [--quote]
  open-trip --kind --summary | resolve-trip --id --resolution
  lease claim|refresh|release --owner-name --owner-id --now [--go-quote]
  finish --quote
Exit 0 ok, 1 refused, 64 config or usage error.
"""
import argparse
import datetime as dt
import os
import pathlib
import sys

import rm_common

VERDICTS = ("clean", "trip", "hard", "thin")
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


def cmd_record_check(paths, state, args, now, env):
    _need_span(args, now)
    _need_one_window(state, rm_common.load_doc(paths["config"], "config"), args)
    for verdict in filter(None, (args.verdict, args.session_verdict)):
        if verdict not in VERDICTS:
            raise rm_common.UsageError(f"verdict {verdict!r} is not one of {VERDICTS}")
    if args.session_verdict and not (args.reason or "").strip():
        raise Refused("a session verdict needs --reason")
    if args.verdict == "thin" and args.session_verdict == "clean":
        raise Refused("a thin result is never clean")
    check = {"start": args.start, "end": args.end, "verdict": args.verdict,
             "session_verdict": args.session_verdict, "reason": args.reason, "report": args.report}
    state["checks"].append(check)
    state["last_end"] = max(state.get("last_end") or 0, args.end)
    kind = next((v for v in (args.verdict, args.session_verdict) if v in ("trip", "hard")), None)
    if kind:
        summary = f"check {rm_common.iso_z(args.start)} to {rm_common.iso_z(args.end)}: {args.verdict}"
        if args.session_verdict:
            summary += f" (session verdict {args.session_verdict}: {args.reason})"
        _open_trip(state, now, kind, summary)
    return {"recorded": check, "open_trips": open_trips(state)}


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


def _open_trip(state, now, kind, summary):
    trip = {"id": f"t{len(state['trips']) + 1}", "opened_at": now, "kind": kind, "summary": summary,
            "resolved_at": None, "resolution": None}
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
    add("record-uncovered", ("--start", int, True), ("--end", int, True), ("--why", str, True))
    add("adopt-baseline", ("--version", int, True), ("--new", int, True), ("--at", int, True),
        ("--quote", str, False))
    add("open-trip", ("--kind", str, True), ("--summary", str, True))
    add("resolve-trip", ("--id", str, True), ("--resolution", str, True))
    lease = add("lease", ("--owner-name", str, True), ("--owner-id", str, True), ("--now", int, True),
                ("--go-quote", str, False))
    lease.add_argument("action", choices=["claim", "refresh", "release"])
    add("finish", ("--quote", str, True))
    return parser


COMMANDS = {"approve": cmd_approve, "calibrate": cmd_calibrate, "windows": cmd_windows,
            "record-check": cmd_record_check, "record-uncovered": cmd_record_uncovered,
            "adopt-baseline": cmd_adopt_baseline, "open-trip": cmd_open_trip,
            "resolve-trip": cmd_resolve_trip, "lease": cmd_lease, "finish": cmd_finish}


def main(argv=None, *, now=rm_common.now_ms, env=os.environ):
    args = _parser().parse_args(argv)
    paths = rm_common.folder_paths(args.folder)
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
