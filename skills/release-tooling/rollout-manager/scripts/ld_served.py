"""Check what LaunchDarkly actually serves: internal, excluded and sampled ordinary contexts.

Usage: ld_served.py --config <config.json> [--sample <n>] [--max-seconds <s>]
Exit 0 as the plan expects, 1 not (also when a run stopped early after a wrong context), 64 config
or usage error, 66 a CLI unavailable before any evaluation, or a run stopped early by a CLI failure,
rate limiting or its time limit with every evaluated context as expected. A run stopped early prints
partial JSON with "complete": false.
"""
import argparse
import json
import math
import re
import subprocess
import sys
import time

import ld_state
import nr_gate
import rm_common

SKIPPED_ATTRIBUTES = {"key", "kind"}
ZERO_HIT_ODDS = 0.01
DEFAULT_CALL_INTERVAL_SECONDS = 1.0
BACKOFF_SECONDS = (2, 4, 8, 16)
MAX_RETRY_AFTER_SECONDS = 30
MAX_TOTAL_BACKOFF_SECONDS = 60
DEFAULT_MAX_RUN_SECONDS = 540
CALL_TIMEOUT_SECONDS = 120
RATE_LIMITED = re.compile(r"rate_limited|\b429\b|too many requests", re.IGNORECASE)
RETRY_AFTER = re.compile(r"retry-after\W{0,3}(\d+)", re.IGNORECASE)


class Incomplete(Exception):
    pass


class RateLimited(Incomplete):
    pass


class OutOfTime(Incomplete):
    pass


class Deadline:
    def __init__(self, seconds, clock):
        self.seconds, self.clock = seconds, clock
        self.at = clock() + seconds

    def remaining(self):
        return self.at - self.clock()

    def out_of_time(self):
        return OutOfTime(f"the run reached its time limit of {self.seconds:g} s")

    def allow_wait(self, wait):
        if wait >= self.remaining():
            raise self.out_of_time()


def clause_attributes(norm):
    return {c["attribute"] for r in norm["rules"] for c in r["clauses"]
            if c.get("op") != "segmentMatch" and c.get("attribute") not in SKIPPED_ATTRIBUTES}


def uses_segments(norm):
    return any(c.get("op") == "segmentMatch" for r in norm["rules"] for c in r["clauses"])


def segment_attributes(norm, config):
    if not uses_segments(norm):
        return set()
    listed = config["contexts"].get("segment_attributes")
    if listed is None:
        raise rm_common.UsageError("a rule matches a segment, so contexts.segment_attributes must list the "
                                   "attributes the segments test (an empty list if they test none)")
    return set(listed) - SKIPPED_ATTRIBUTES


def required_attributes(config, needed):
    required = set(needed)
    bucket_by = config["flag"].get("bucket_by")
    if bucket_by and bucket_by != "key":
        required.add(bucket_by)
    return required


def build_context(entry, config, needed):
    flag = config["flag"]
    context = {"kind": flag["context_kind"], "key": entry["key"], **entry.get("attributes", {})}
    required = required_attributes(config, needed)
    missing = sorted(a for a in required if a not in context)
    if missing:
        raise rm_common.UsageError(f"context {entry['key']!r} lacks attributes {missing}; "
                                   "without them the evaluation does not test the real targeting")
    return context


def _call(argv, run, deadline):
    if deadline is None:
        return rm_common.run_json(argv, run=run, timeout=CALL_TIMEOUT_SECONDS)
    deadline.allow_wait(0)
    timeout = min(CALL_TIMEOUT_SECONDS, deadline.remaining())
    try:
        return rm_common.run_json(argv, run=run, timeout=timeout)
    except rm_common.TimedOut:
        if timeout < CALL_TIMEOUT_SECONDS:
            raise deadline.out_of_time() from None
        raise


def _evaluate_instance(argv, run, sleep, deadline=None):
    waited = 0
    for attempt, backoff in enumerate((*BACKOFF_SECONDS, None), start=1):
        try:
            return _call(argv, run, deadline)
        except rm_common.CliError as error:
            text = f"{error} {error.stdout} {error.stderr}"
            if not RATE_LIMITED.search(text):
                raise
            hinted = RETRY_AFTER.search(text)
            wait = min(int(hinted.group(1)), MAX_RETRY_AFTER_SECONDS) if hinted else backoff
            if backoff is None or waited + wait > MAX_TOTAL_BACKOFF_SECONDS:
                raise RateLimited(f"LaunchDarkly rate limited evaluate-instance after {attempt} attempts: "
                                  f"{error}") from None
            if deadline is not None:
                deadline.allow_wait(wait)
            sleep(wait)
            waited += wait


def evaluate(config, context, *, run=subprocess.run, ldcli="ldcli", sleep=time.sleep, deadline=None):
    flag = config["flag"]
    doc = _evaluate_instance([ldcli, "contexts", "evaluate-instance", "--project", flag["project"],
                              "--environment", flag["environment"], "--data", json.dumps(context),
                              "-o", "json"], run, sleep, deadline)
    item = next((i for i in doc.get("items", []) if i.get("key") == flag["key"]), None)
    if item is None:
        raise rm_common.UsageError(f"flag {flag['key']!r} missing from evaluate-instance results")
    reason = item.get("reason") or {}
    if reason.get("kind") == "ERROR" or reason.get("errorKind") or not isinstance(item.get("_value"), bool):
        raise rm_common.UsageError(f"evaluating flag {flag['key']!r} for context {context.get('key')!r} gave no "
                                   f"Boolean value (reason {reason.get('kind')!r}, error {reason.get('errorKind')!r}); "
                                   "served values are unchecked")
    return {"value": item.get("_value"), "reason_kind": reason.get("kind"), "rule_id": reason.get("ruleID") or ""}


def sees_zero_hits(n, pct):
    """True when a correct step would show no hits in n contexts at most 1% of the time."""
    return n > 0 and (1 - pct / 100) ** n <= ZERO_HIT_ODDS


def zero_hits_unconfirmed(hits, n, pct):
    """No sampled context hit the new path, and a correct step could also give none in this sample."""
    return hits == 0 and pct > 0 and not sees_zero_hits(n, pct)


def share_ok(hits, n, pct, z=3.0):
    if n <= 0:
        return False
    p = pct / 100
    if p <= 0:
        return hits == 0
    if p >= 1:
        return hits == n
    if hits == 0 and sees_zero_hits(n, pct):
        return False
    return abs(hits / n - p) <= z * math.sqrt(p * (1 - p) / n)


def sample_entries(config, *, run=subprocess.run, which=None, now_ms=None, size=None, required=()):
    contexts = config["contexts"]
    size = size or contexts.get("sample_size", 200)
    src = contexts["sample"]
    if "fixed" in src:
        return src["fixed"][:size]
    now_ms = now_ms if now_ms is not None else rm_common.now_ms()
    cli = rm_common.find_cli("newrelic", **({"which": which} if which else {}))
    account = config["newrelic"]["accounts"][src["account"]]
    query = nr_gate.render(src["nrql"], now_ms - rm_common.DAY, now_ms)
    rows = nr_gate.nrql(account, query, run=run, cli=cli)
    attribute_fields = src.get("attribute_fields", {})
    needed_fields = [attribute_fields[a] for a in required if a in attribute_fields]
    entries, seen = [], set()
    for row in rows:
        if row.get(src["key_field"]) is None or any(row.get(f) is None for f in needed_fields):
            continue
        key = str(row[src["key_field"]])
        if key in seen:
            continue
        seen.add(key)
        entries.append({"key": key, "attributes": {attr: row[field] for attr, field in attribute_fields.items()
                                                   if row.get(field) is not None}})
        if len(entries) == size:
            break
    if rows and not entries:
        raise rm_common.UsageError("no sampled row carries every attribute the rules test; "
                                   "check contexts.sample.attribute_fields")
    return entries


def _reaches_moving_part(served, moving_part):
    if moving_part == "fallthrough":
        return served["reason_kind"] == "FALLTHROUGH"
    return served["reason_kind"] == "RULE_MATCH" and served["rule_id"] == moving_part["rule_id"]


def main(argv=None, *, run=subprocess.run, which=None, now=rm_common.now_ms, sleep=time.sleep,
         clock=time.monotonic):
    parser = argparse.ArgumentParser(description="Check served values against the plan.")
    parser.add_argument("--config", required=True)
    parser.add_argument("--sample", type=int)
    parser.add_argument("--max-seconds", type=float, default=DEFAULT_MAX_RUN_SECONDS)
    args = parser.parse_args(argv)
    if args.max_seconds <= 0:
        print("--max-seconds must be above 0", file=sys.stderr)
        return 64
    deadline = Deadline(args.max_seconds, clock)

    def bounded_run(call_argv, **kwargs):
        deadline.allow_wait(0)
        given, remaining = kwargs.get("timeout"), deadline.remaining()
        capped = given is None or remaining < given
        kwargs["timeout"] = remaining if capped else given
        try:
            return run(call_argv, **kwargs)
        except subprocess.TimeoutExpired:
            if capped:
                raise deadline.out_of_time() from None
            raise

    try:
        config = rm_common.load_doc(args.config, "config")
        flag_cfg = config["flag"]
        ldcli = rm_common.find_cli("ldcli", **({"which": which} if which else {}))
        norm = ld_state.normalise(ld_state.get_flag(config, run=bounded_run, ldcli=ldcli), flag_cfg["environment"])
        pct = ld_state.pct_of(ld_state.moving_weights(norm, flag_cfg["moving_part"], flag_cfg["new_path_variation"]))
        needed = clause_attributes(norm) | segment_attributes(norm, config)
        new_value = flag_cfg["new_path_variation"]

        interval = config["contexts"].get("min_call_interval_seconds", DEFAULT_CALL_INTERVAL_SECONDS)
        calls = 0

        def paced_evaluate(entry):
            nonlocal calls
            if calls and interval:
                deadline.allow_wait(interval)
                sleep(interval)
            calls += 1
            return evaluate(config, build_context(entry, config, needed), run=run, ldcli=ldcli, sleep=sleep,
                            deadline=deadline)

        internal, excluded, sampled = [], [], []
        incomplete = None

        def check(entries, want_new, out):
            for entry in entries:
                served = paced_evaluate(entry)
                out.append({"key": entry["key"], **served, "ok": (served["value"] == new_value) == want_new})

        try:
            check(config["contexts"].get("internal", []), True, internal)
            check(config["contexts"].get("excluded", []), False, excluded)
            for entry in sample_entries(config, run=bounded_run, which=which, now_ms=now(), size=args.sample,
                                         required=required_attributes(config, needed)):
                sampled.append({"key": entry["key"], **paced_evaluate(entry)})
        except (Incomplete, rm_common.CliError, rm_common.Unavailable) as error:
            incomplete = str(error)
    except rm_common.CliError as error:
        print(f"CLI failed: {error}", file=sys.stderr)
        return 66
    except Incomplete as error:
        print(str(error), file=sys.stderr)
        return 66
    except (rm_common.UsageError, rm_common.Unavailable) as error:
        print(str(error), file=sys.stderr)
        return rm_common.exit_for(error)
    considered = [s for s in sampled if _reaches_moving_part(s, flag_cfg["moving_part"])]
    hits = sum(s["value"] == new_value for s in considered)
    sample_ok = share_ok(hits, len(considered), pct)
    exempt_keys = {e["key"] for e in config["contexts"].get("internal", [])}
    strays = [s["key"] for s in sampled
              if pct <= 0 and s["value"] == new_value and s["key"] not in exempt_keys
              and s["reason_kind"] == "TARGET_MATCH"]
    off_endpoint = (pct <= 0 and hits > 0) or (pct >= 100 and hits < len(considered))
    wrong_seen = not all(c["ok"] for c in internal + excluded) or bool(strays) or off_endpoint
    ok = incomplete is None and not wrong_seen and sample_ok
    evaluated = len(internal) + len(excluded) + len(sampled)
    summary = {"complete": incomplete is None, "evaluated": evaluated, "pct": pct, "internal": internal,
               "excluded": excluded, "strays_on_new_path": strays,
               "sample": {"n": len(sampled), "considered": len(considered), "hits": hits,
                          "share": hits / len(considered) if considered else None,
                          "ok": sample_ok if incomplete is None else None,
                          "detects_zero": sees_zero_hits(len(considered), pct)},
               "ok": ok}
    if incomplete:
        summary["incomplete_reason"] = incomplete
        found = "NOT as expected, rest unchecked" if wrong_seen else "INCOMPLETE, not a pass"
        rm_common.emit(summary, f"{found}: {incomplete}; {len(internal)} internal, "
                                f"{len(excluded)} excluded, {len(sampled)} sampled contexts evaluated")
        return 1 if wrong_seen else 66
    note = "; too few contexts to tell zero hits from a correct step" if zero_hits_unconfirmed(hits, len(considered), pct) else ""
    rm_common.emit(summary, f"{'as expected' if ok else 'NOT as expected'}: {hits}/{len(considered)} "
                            f"sampled contexts on the new path at {pct:g}%{note}"
                            + (f"; {len(strays)} sampled contexts outside the moving part still on the new path"
                               if strays else ""))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
