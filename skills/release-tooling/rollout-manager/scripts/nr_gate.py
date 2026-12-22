"""Run a rollout's New Relic gates over one window and print a verdict.

Usage: nr_gate.py --config <config.json> --since <ms> --until <ms> --step <pct> [--pooled]
--pooled judges a whole step: errors gates use only the rate prong, max_count gates pass (judged per window).
Exit 0 clean, 1 trip, 2 hard, 3 thin, 4 short, 5 empty (no flag-path rows), 64 config or usage error,
66 newrelic unavailable.
Never touches LaunchDarkly.
"""
import argparse
import math
import re
import subprocess
import sys
import time

import rm_common

CAP = 5000
SITE_CHUNK = 250
DEFAULT_FACET_LIMIT = 10
EXIT = {"clean": 0, "trip": 1, "hard": 2, "thin": 3, "short": 4, "empty": 5}
RULES = ("max_count", "max_rate", "max_ratio_vs_baseline", "max_ratio_vs_control", "min_share", "max_share")
SHARE_RULES = ("min_share", "max_share")
SHARE_MARGIN_SIGMAS = 3
OUTAGE_RATE_FACTOR = 0.5
SOURCE_KEYS = ("source", "baseline", "control", "n_source")
QUERY_REJECTED = re.compile(r"syntax error|nrql[_ ]syntax|parse error|failed to parse|invalid nrql|"
                            r"mismatched input|extraneous input|no viable alternative", re.I)


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        self.print_usage(sys.stderr)
        print(f"no verdict: {message}", file=sys.stderr)
        sys.exit(64)


def nrql(account_id, query, *, run=subprocess.run, cli="newrelic"):
    try:
        rows = rm_common.run_json([cli, "nrql", "query", "--accountId", str(account_id), "--query", query], run=run)
    except rm_common.CliError as error:
        if QUERY_REJECTED.search(f"{error} {error.stdout} {error.stderr}"):
            raise rm_common.UsageError(f"newrelic rejected the query: {error}: {query}") from None
        raise rm_common.Unavailable(f"newrelic query failed: {error}") from None
    except OSError as error:
        raise rm_common.Unavailable(f"newrelic could not run: {error}") from None
    if not isinstance(rows, list):
        raise rm_common.Unavailable(f"newrelic returned {type(rows).__name__}, not a list of rows")
    return rows


def _quote(value):
    return "'" + str(value).replace("\\", "\\\\").replace("'", "\\'") + "'"


def render(template, since, until, *, sites=None, exclusions=""):
    if "SINCE {since}" not in template or "UNTIL {until}" not in template:
        raise rm_common.UsageError(f"query must use SINCE {{since}} UNTIL {{until}}: {template}")
    if re.search(r"\bFACET\b", template, re.I) and re.search(r"\bTIMESERIES\b", template, re.I):
        raise rm_common.UsageError("FACET with TIMESERIES breaks the newrelic CLI; use dateOf/hourOf facets")
    if (re.search(r"\b(dateOf|hourOf)\s*\(", template, re.I)
            and not re.search(r"\bWITH\s+TIMEZONE\s+'UTC'", template, re.I)):
        raise rm_common.UsageError(f"a dateOf/hourOf facet needs WITH TIMEZONE 'UTC': {template}")
    if "{sites}" in template and sites is None:
        raise rm_common.UsageError("query uses {sites} but no site list was given")
    text = template.replace("{since}", str(since)).replace("{until}", str(until))
    text = text.replace("{exclusions}", exclusions)
    if sites is not None:
        text = text.replace("{sites}", ", ".join(_quote(s) for s in sites))
    return text


def limit_token(template):
    match = re.search(r"\bLIMIT\s+(\d+|MAX)\b", template, re.I)
    return match.group(1).upper() if match else None


def require_limit_max(template):
    if limit_token(template) != "MAX":
        raise rm_common.UsageError(f"a raw query needs LIMIT MAX, or New Relic truncates it silently: {template}")


def gate_sources(gate):
    """(key, source) pairs for every source a gate carries, including the old_path ones."""
    for key in SOURCE_KEYS:
        yield key, gate.get(key)
    old_path = gate.get("old_path")
    if isinstance(old_path, dict):
        for key in ("source", "n_source"):
            yield f"old_path.{key}", old_path.get(key)


def validate_config(config):
    for gate in config["gates"]:
        for _, src in gate_sources(gate):
            if isinstance(src, dict) and src.get("kind") == "raw":
                require_limit_max(src["query"])


def pull_raw(query_fn, template, since, until, *, cap=CAP, min_span_ms=60_000, sites=None):
    require_limit_max(template)
    rows = query_fn(render(template, since, until, sites=sites))
    if len(rows) < cap:
        return rows, False
    if until - since <= min_span_ms:
        return rows, True
    middle = (since + until) // 2
    left, left_capped = pull_raw(query_fn, template, since, middle, cap=cap, min_span_ms=min_span_ms, sites=sites)
    right, right_capped = pull_raw(query_fn, template, middle, until, cap=cap, min_span_ms=min_span_ms, sites=sites)
    return left + right, left_capped or right_capped


def facet_capped(rows, template):
    token = limit_token(template)
    limit = DEFAULT_FACET_LIMIT if token is None else CAP if token == "MAX" else int(token)
    return len(rows) >= limit


def stat(values, name):
    if not values:
        return None
    if name == "count":
        return len(values)
    if name == "mean":
        return sum(values) / len(values)
    match = re.fullmatch(r"p(\d{1,2})", name)
    if not match:
        raise rm_common.UsageError(f"unknown stat {name!r}")
    ordered = sorted(values)
    return ordered[max(0, math.ceil(int(match.group(1)) / 100 * len(ordered)) - 1)]


def run_source(src, since, until, *, query_fn, sites=None, exclusions=""):
    kind = src.get("kind")
    template = src["query"]
    if kind == "raw":
        if "{sites}" in template:
            sites = list(sites or [])
            rows, capped = [], False
            for i in range(0, len(sites), SITE_CHUNK):
                part, part_capped = pull_raw(query_fn, template.replace("{exclusions}", exclusions),
                                             since, until, sites=sites[i:i + SITE_CHUNK])
                rows += part
                capped = capped or part_capped
        else:
            rows, capped = pull_raw(query_fn, template.replace("{exclusions}", exclusions), since, until)
        values = [r[src["value_field"]] for r in rows if r.get(src["value_field"]) is not None]
        return {"value": stat(values, src.get("stat", "count")), "n": len(values), "rows": rows, "capped": capped}
    if "{sites}" in template:
        raise rm_common.UsageError("{sites} is only allowed in raw sources")
    rows = query_fn(render(template, since, until, exclusions=exclusions))
    if kind == "facet" and any("value" not in r for r in rows):
        raise rm_common.UsageError(f"facet source rows need value (AS value): {template}")
    if kind == "aggregate":
        row = rows[0] if rows else {}
        return {"value": row.get("value"), "n": row.get("n"), "rows": rows, "capped": False}
    if kind == "facet":
        has_n = any("n" in r for r in rows)
        return {"value": sum(r.get("value") or 0 for r in rows),
                "n": sum(r.get("n") or 0 for r in rows) if has_n else None,
                "rows": rows, "capped": facet_capped(rows, template) and not src.get("ranking")}
    raise rm_common.UsageError(f"unknown source kind {kind!r}")


def _result(gate, result, value=None, threshold=None, n=None, detail="", **extra):
    return {"name": gate.get("name"), "role": gate.get("role"), "rule": gate.get("rule"), "value": value,
            "threshold": threshold, "n": n, "result": result, "detail": detail, **extra}


def _short(n, min_n):
    return min_n > 0 and (n is None or n < min_n)


def _other_side(gate, flag, since, until, query_fn):
    if gate["rule"] == "max_ratio_vs_baseline":
        src = gate["baseline"]
        offset = int(src.get("offset_hours", 168) * rm_common.HOUR)
        sites = None
        if "{sites}" in src["query"]:
            field = gate["source"].get("sites_field")
            if not field:
                raise rm_common.UsageError(f"gate {gate['name']}: baseline uses {{sites}} but source has no sites_field")
            sites = sorted({str(r[field]) for r in flag["rows"] if r.get(field) is not None})
        return run_source(src, since - offset, until - offset, query_fn=query_fn, sites=sites)
    return run_source(gate["control"], since, until, query_fn=query_fn)


def _errors_source(gate, src, since, until, query_fn, exclusions):
    result = run_source(src, since, until, query_fn=query_fn, exclusions=exclusions)
    if src.get("kind") != "raw" and any("value" not in r for r in result["rows"]):
        raise rm_common.UsageError(f"gate {gate['name']}: errors source rows need value (AS value)")
    return result


def _old_path_outage(gate, since, until, query_fn, clause, count, total, min_sites, flag_capped):
    if flag_capped:
        return {"downgraded": False, "error": "the flag-path error count hit its LIMIT, so its rate is a lower bound"}
    old_path = gate["old_path"]
    try:
        old = _errors_source(gate, old_path["source"], since, until, query_fn, clause)
        if any((r.get("value") or 0) > 0 and "facet" not in r for r in old["rows"]):
            raise rm_common.UsageError(f"gate {gate['name']}: old_path source needs a FACET on the site, rows have no facet")
        old_n = run_source(old_path["n_source"], since, until, query_fn=query_fn)
    except (rm_common.Unavailable, rm_common.UsageError) as error:
        problem = "rejected" if isinstance(error, rm_common.UsageError) else "unavailable"
        return {"downgraded": False, "error": f"newrelic {problem}: {error}"}
    if old["capped"] or old_n["capped"]:
        return {"downgraded": False, "error": "an old path result hit its LIMIT, rows may be missing"}
    old_total = old_n["value"] or 0
    old_count = old["value"] or 0
    old_sites = sorted(str(r.get("facet")) for r in old["rows"] if (r.get("value") or 0) > 0)
    old_rate = old_count / old_total * 100 if old_total else 0.0
    flag_rate = count / total * 100 if total else None
    wider = bool(total and old_total > 0 and len(old_sites) >= min_sites
                 and old_rate >= OUTAGE_RATE_FACTOR * flag_rate)
    return {"old_count": old_count, "old_sites": old_sites, "old_total": old_total,
            "old_rate_pct": round(old_rate, 6), "flag_rate_pct": None if flag_rate is None else round(flag_rate, 6),
            "downgraded": wider}


def _old_path_note(outage):
    if outage["downgraded"]:
        return (f"; old path shows the same errors: {outage['old_count']} at {len(outage['old_sites'])} sites, "
                f"{outage['old_rate_pct']:.3f}% of {outage['old_total']} rows, "
                "so this looks like a wider outage, not the flag")
    if "error" in outage:
        if outage["error"].startswith("newrelic "):
            return f"; old path query {outage['error'].removeprefix('newrelic ')}, hard stands"
        return f"; old path not judged, {outage['error']}, hard stands"
    return "; old path checked: not a wider outage"


def _downstream_outage(gate, entry, since, until, query_fn, flag_count, not_comparable):
    name = entry["name"]
    if not_comparable:
        return {"name": name, "downgraded": False, "error": not_comparable}
    try:
        result = run_source(entry["source"], since, until, query_fn=query_fn)
        if any("n" not in r for r in result["rows"]):
            raise rm_common.UsageError(f"gate {gate['name']}: downstream {name} rows need value and n (AS value, AS n)")
    except (rm_common.Unavailable, rm_common.UsageError) as error:
        problem = "rejected" if isinstance(error, rm_common.UsageError) else "unavailable"
        return {"name": name, "downgraded": False, "error": f"newrelic {problem}: {error}"}
    if result["capped"]:
        return {"name": name, "downgraded": False, "error": "result hit its LIMIT, callers may be missing"}
    own = set(entry["self"])
    ours = [r for r in result["rows"] if str(r.get("facet")) in own]
    others = [r for r in result["rows"] if str(r.get("facet")) not in own]
    our_errors, our_n = sum(r.get("value") or 0 for r in ours), sum(r.get("n") or 0 for r in ours)
    other_errors, other_n = sum(r.get("value") or 0 for r in others), sum(r.get("n") or 0 for r in others)
    our_rate = our_errors / our_n * 100 if our_n else 0.0
    other_rate = other_errors / other_n * 100 if other_n else 0.0
    wider = (our_n > 0 and our_errors >= OUTAGE_RATE_FACTOR * flag_count and our_errors > 0
             and other_n >= entry["min_n"] and other_errors > 0 and other_rate >= OUTAGE_RATE_FACTOR * our_rate)
    return {"name": name, "our_errors": our_errors, "our_n": our_n, "our_rate_pct": round(our_rate, 6),
            "other_errors": other_errors, "other_n": other_n, "other_rate_pct": round(other_rate, 6),
            "downgraded": wider}


def _downstream_note(entry):
    name = entry["name"]
    if "error" in entry:
        if entry["error"].startswith("newrelic "):
            return f"; downstream {name}: query {entry['error'].removeprefix('newrelic ')}, not judged"
        return f"; downstream {name}: not judged, {entry['error']}"
    if entry["downgraded"]:
        return (f"; downstream {name}: other callers at {entry['other_rate_pct']:.3f}% of {entry['other_n']} calls "
                f"vs ours {entry['our_rate_pct']:.3f}%, looks like a wider outage")
    return f"; downstream {name}: not a wider outage"


def errors_check(gate, since, until, *, config, query_fn, pooled=False):
    hard_cfg = config["hard"]
    exclusions = config.get("exclusions", [])
    clause = "".join(f" AND NOT ({e['where']})" for e in exclusions)
    src = gate["source"]
    if exclusions and "{exclusions}" not in src["query"]:
        raise rm_common.UsageError(f"gate {gate['name']}: exclusions are configured but the errors source query "
                                   "has no {exclusions} placeholder")
    counted = _errors_source(gate, src, since, until, query_fn, clause)
    count = counted["value"] or 0
    threshold = gate.get("threshold", 0)
    if any((r.get("value") or 0) > 0 and "facet" not in r for r in counted["rows"]):
        raise rm_common.UsageError(f"gate {gate['name']}: errors source needs a FACET on the site, rows have no facet")
    sites = sorted(str(r.get("facet")) for r in counted["rows"] if (r.get("value") or 0) > 0)
    hard_by_sites = not pooled and len(sites) >= hard_cfg["min_sites"]
    try:
        denominator = run_source(gate["n_source"], since, until, query_fn=query_fn)
    except (rm_common.Unavailable, rm_common.UsageError) as error:
        if not hard_by_sites and (pooled or count <= threshold):
            raise
        total = None
        denominator_problem = "rejected" if isinstance(error, rm_common.UsageError) else "unavailable"
    else:
        total = None if denominator["capped"] else denominator["value"] or 0
        denominator_problem = "hit its LIMIT"
    min_rows = hard_cfg.get("min_rows_for_rate")
    if min_rows is None and not hard_by_sites:
        raise rm_common.UsageError(f"gate {gate['name']}: config has no hard.min_rows_for_rate")
    rate_pct = count / total * 100 if total else 0.0
    rate_counts = min_rows is not None and total is not None and total >= min_rows
    hard = hard_by_sites or (rate_counts and rate_pct > hard_cfg["max_rate_pct"])
    window_was_hard = hard
    outage = None
    notes = ""
    if hard and not pooled and ("old_path" in gate or "downstream" in gate):
        outage = {"downgraded": False}
        not_comparable = ("the flag-path error count hit its LIMIT, so it cannot be compared" if counted["capped"]
                          else "the flag-path total is unknown, so it cannot be compared" if total is None else None)
        if "old_path" in gate:
            outage = _old_path_outage(gate, since, until, query_fn, clause, count, total, hard_cfg["min_sites"],
                                      counted["capped"])
            notes += _old_path_note(outage)
        entries = [_downstream_outage(gate, entry, since, until, query_fn, count, not_comparable)
                   for entry in gate.get("downstream", [])]
        if entries:
            outage["downstream"] = entries
            outage["downgraded"] = outage["downgraded"] or any(e["downgraded"] for e in entries)
            notes += "".join(_downstream_note(e) for e in entries)
        hard = not outage["downgraded"]
    failure_established = window_was_hard or (not pooled and count > threshold)
    excluded = []
    for e in exclusions:
        try:
            excluded_count = _errors_source(gate, src, since, until, query_fn, f" AND ({e['where']})")["value"] or 0
        except (rm_common.Unavailable, rm_common.UsageError) as error:
            if not failure_established:
                raise
            problem = "rejected" if isinstance(error, rm_common.UsageError) else "unavailable"
            excluded.append({"reason": e["reason"], "count": None, "error": f"newrelic {problem}: {error}"})
        else:
            excluded.append({"reason": e["reason"], "count": excluded_count})
    if failure_established:
        outcome = "fail"
    elif counted["capped"] or total is None:
        outcome = "thin"
    elif total == 0 or _short(total, gate.get("min_n", 0)):
        outcome = "short"
    else:
        outcome = "pass"
    detail = (f"{count} countable errors at {len(sites)} sites, flag-path total and rate unknown: "
              f"denominator query {denominator_problem}" if total is None else
              f"{count} countable errors at {len(sites)} sites, {rate_pct:.3f}% of {total} flag-path rows")
    extra = {}
    if outage is not None:
        extra["outage"] = outage
        detail += notes
    return _result(gate, outcome, count, threshold, total, detail, hard=hard, sites=sites, excluded=excluded, **extra)


def wrong_host_check(gate, since, until, *, config, query_fn):
    share = config["hard"]["wrong_host_share"]
    min_n = gate.get("min_n", 0)
    source = run_source(gate["source"], since, until, query_fn=query_fn)
    rows = source["rows"]
    if any("n" not in r or "value" not in r for r in rows):
        raise rm_common.UsageError(f"gate {gate['name']}: wrong_host source rows need value and n (AS value, AS n)")
    over = [r for r in rows if r["n"] and (r["value"] or 0) / r["n"] > share]
    hard_hosts = [r.get("facet") for r in over if r["n"] >= min_n]
    hosts = [{"host": r.get("facet"), "bad": r["value"] or 0, "n": r["n"]} for r in rows]
    failing = [h for h in hosts if h["n"] and h["n"] >= min_n and h["bad"] / h["n"] > share]
    worst = max(failing or [h for h in hosts if h["n"]], key=lambda h: (h["bad"] / h["n"], h["n"]), default=None)
    if worst:
        value, n = round(worst["bad"] / worst["n"], 6), worst["n"]
        summary = (f"worst host {worst['host']}: {worst['bad']} of {worst['n']} ({value * 100:.3f}%) "
                   f"vs threshold {share * 100:.3f}%")
    else:
        value, n, summary = None, None, "no host rows"
    report = {"value": value, "threshold": share, "n": n, "hosts": hosts, "hard": bool(hard_hosts)}
    if hard_hosts:
        return _result(gate, "fail", **report, detail=f"{summary}; hosts failing: {hard_hosts}")
    if source["capped"] or not rows:
        return _result(gate, "thin", **report, detail=f"{summary}; host query empty or hit its facet limit")
    if over:
        return _result(gate, "thin", **report, detail=f"{summary}; failing hosts below min_n")
    return _result(gate, "pass", **report, detail=summary)


def _share_threshold(rule, factor, expected, n):
    """The step-derived share limit, with room for sampling noise at small n."""
    margin = SHARE_MARGIN_SIGMAS * math.sqrt(expected * (1 - expected) / n)
    if rule == "min_share":
        return max(0.0, min(factor * expected, expected - margin))
    return max(factor * expected, expected + margin, 1 / n)


def _beyond_retention(gate, since, config, now_ms):
    retention_days = config["newrelic"].get("retention_days", 8)
    retention_start = (time.time() * 1000 if now_ms is None else now_ms) - retention_days * rm_common.DAY
    if gate.get("rule") == "max_ratio_vs_baseline":
        offset = int(gate["baseline"].get("offset_hours", 168) * rm_common.HOUR)
        if since - offset < retention_start:
            return _result(gate, "short", detail=f"baseline window starts before newrelic retention ({retention_days} days)")
    if since < retention_start:
        return _result(gate, "short", detail=f"pooled span starts before newrelic retention ({retention_days} days)")
    return None


def evaluate(gate, since, until, *, step_pct, config, query_fn, pooled=False, now_ms=None):
    role = gate.get("role")
    if pooled:
        out_of_retention = _beyond_retention(gate, since, config, now_ms)
        if out_of_retention:
            return out_of_retention
    if role == "errors":
        return errors_check(gate, since, until, config=config, query_fn=query_fn, pooled=pooled)
    if role == "wrong_host":
        return wrong_host_check(gate, since, until, config=config, query_fn=query_fn)
    rule = gate.get("rule")
    if rule not in RULES:
        raise rm_common.UsageError(f"gate {gate.get('name')}: unknown rule {rule!r}")
    min_n = gate.get("min_n", 0)
    threshold = gate.get("threshold")
    if threshold is None and not (rule in SHARE_RULES and "threshold_factor" in gate):
        raise rm_common.UsageError(f"gate {gate.get('name')}: rule {rule} needs a threshold")
    if pooled and rule == "max_count":
        return _result(gate, "pass", threshold=threshold, detail="counts are judged per window, not pooled")
    flag = run_source(gate["source"], since, until, query_fn=query_fn)
    if min_n > 0 and flag["n"] is None and flag["rows"]:
        raise rm_common.UsageError(f"gate {gate.get('name')}: min_n is set but the source returns no n (AS n)")
    if rule == "max_count" and flag["value"] is not None and flag["value"] > threshold:
        return _result(gate, "fail", flag["value"], threshold, flag["n"])
    if flag["capped"]:
        return _result(gate, "thin", n=flag["n"], detail="flag-path query hit its cap")
    needs_n = rule == "max_rate" or rule in SHARE_RULES
    if _short(flag["n"], min_n) or flag["value"] is None or (needs_n and not flag["n"]):
        return _result(gate, "short", n=flag["n"], detail=f"below min_n {min_n}")
    if rule == "max_count":
        value, ok = flag["value"], flag["value"] <= threshold
    elif rule == "max_rate":
        value = flag["value"] / flag["n"] * gate.get("per", 1000)
        ok = value <= threshold
    elif rule in SHARE_RULES:
        value = flag["value"] / flag["n"]
        if threshold is None:
            expected = step_pct / 100 * config["flag"].get("version_ceiling", 1.0)
            threshold = _share_threshold(rule, gate["threshold_factor"], expected, flag["n"])
        ok = value >= threshold if rule == "min_share" else value <= threshold
    else:
        other = _other_side(gate, flag, since, until, query_fn)
        if min_n > 0 and other["n"] is None and other["rows"]:
            raise rm_common.UsageError(f"gate {gate.get('name')}: min_n is set but the comparison source returns "
                                       "no n (AS n)")
        if other["capped"]:
            return _result(gate, "thin", n=flag["n"], detail="comparison query hit its cap")
        if _short(other["n"], min_n) or not other["value"]:
            return _result(gate, "short", n=flag["n"], detail=f"comparison side below min_n {min_n} or zero",
                           other_n=other["n"])
        value = flag["value"] / other["value"]
        ok = value <= threshold
        return _result(gate, "pass" if ok else "fail", round(value, 6), threshold, flag["n"],
                       f"{flag['value']} vs {other['value']}", other_n=other["n"])
    return _result(gate, "pass" if ok else "fail", round(value, 6), threshold, flag["n"])


def verdict(results):
    if any(r.get("hard") for r in results):
        return "hard"
    if any(r["result"] == "fail" for r in results):
        return "trip"
    if not results:
        return "thin"
    flag_rows = [r.get("n") for r in results if r.get("role") == "errors"]
    no_flag_rows = bool(flag_rows) and all(n == 0 for n in flag_rows)
    thin = [r for r in results if r["result"] == "thin"]
    if thin and not (no_flag_rows and all(r.get("role") == "wrong_host" and r.get("hosts") == [] for r in thin)):
        return "thin"
    if no_flag_rows:
        return "empty"
    if any(r["result"] == "short" for r in results):
        return "short"
    return "clean"


def main(argv=None, *, run=subprocess.run, which=None):
    parser = _Parser(description="Run a rollout's New Relic gates over one window.")
    parser.add_argument("--config", required=True)
    parser.add_argument("--since", type=int, required=True)
    parser.add_argument("--until", type=int, required=True)
    parser.add_argument("--step", type=float, required=True)
    parser.add_argument("--pooled", action="store_true")
    args = parser.parse_args(argv)
    queries = []
    try:
        config = rm_common.load_doc(args.config, "config")
        if args.until <= args.since:
            raise rm_common.UsageError("--until must be after --since")
        cli = rm_common.find_cli("newrelic", **({"which": which} if which else {}))
        accounts = config["newrelic"]["accounts"]

        def query_for(account):
            if account not in accounts:
                raise rm_common.UsageError(f"unknown newrelic account {account!r}")

            def query_fn(query):
                queries.append(query)
                return nrql(accounts[account], query, run=run, cli=cli)
            return query_fn

        validate_config(config)
        results, unavailable, rejected = [], [], []
        for g in config["gates"]:
            try:
                results.append(evaluate(g, args.since, args.until, step_pct=args.step, config=config,
                                        query_fn=query_for(g.get("account", "main")), pooled=args.pooled))
            except rm_common.Unavailable as error:
                unavailable.append(error)
                results.append(_result(g, "thin", detail=f"newrelic unavailable: {error}"))
            except (rm_common.UsageError, KeyError) as error:
                if isinstance(error, KeyError):
                    error = rm_common.UsageError(f"gate {g.get('name')}: missing config key {error}")
                rejected.append(error)
                results.append(_result(g, "thin", detail=f"configuration error: {error}"))
        if rejected and not any(r.get("hard") for r in results):
            raise rejected[0]
        if unavailable and len(unavailable) == len(results):
            raise unavailable[0]
    except (rm_common.UsageError, rm_common.Unavailable) as error:
        print(f"no verdict: {error}", file=sys.stderr)
        return rm_common.exit_for(error)
    except Exception as error:
        print(f"no verdict: config or internal error: {type(error).__name__}: {error}", file=sys.stderr)
        return 64
    outcome = verdict(results)
    excluded = [e for r in results for e in r.get("excluded", [])]
    rm_common.emit({"verdict": outcome, "since": args.since, "until": args.until, "pooled": args.pooled, "results": results,
                    "excluded": excluded, "config_errors": [str(e) for e in rejected], "queries": queries},
                   f"{outcome}: {sum(r['result'] == 'pass' for r in results)}/{len(results)} gates passed")
    return EXIT[outcome]


if __name__ == "__main__":
    sys.exit(main())
