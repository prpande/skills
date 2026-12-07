"""Check what LaunchDarkly actually serves: internal, excluded and sampled ordinary contexts.

Usage: ld_served.py --config <config.json> [--sample <n>]
Exit 0 as the plan expects, 1 not, 64 config or usage error, 66 a CLI unavailable.
"""
import argparse
import json
import math
import subprocess
import sys

import ld_state
import nr_gate
import rm_common

DAY = 24 * 3_600_000
SKIPPED_ATTRIBUTES = {"key", "kind"}


def clause_attributes(norm):
    return {c["attribute"] for r in norm["rules"] for c in r["clauses"]
            if c.get("op") != "segmentMatch" and c.get("attribute") not in SKIPPED_ATTRIBUTES}


def build_context(entry, config, needed):
    flag = config["flag"]
    context = {"kind": flag["context_kind"], "key": entry["key"], **entry.get("attributes", {})}
    required = set(needed)
    if flag.get("bucket_by") and flag["bucket_by"] != "key":
        required.add(flag["bucket_by"])
    missing = sorted(a for a in required if a not in context)
    if missing:
        raise rm_common.UsageError(f"context {entry['key']!r} lacks attributes {missing}; "
                                   "without them the evaluation does not test the real targeting")
    return context


def evaluate(config, context, *, run=subprocess.run, ldcli="ldcli"):
    flag = config["flag"]
    doc = rm_common.run_json([ldcli, "contexts", "evaluate-instance", "--project", flag["project"],
                              "--environment", flag["environment"], "--data", json.dumps(context),
                              "-o", "json"], run=run)
    item = next((i for i in doc.get("items", []) if i.get("key") == flag["key"]), None)
    if item is None:
        raise rm_common.UsageError(f"flag {flag['key']!r} missing from evaluate-instance results")
    reason = item.get("reason") or {}
    return {"value": item.get("_value"), "reason_kind": reason.get("kind"), "rule_id": reason.get("ruleID") or ""}


def share_ok(hits, n, pct, z=3.0):
    if n <= 0:
        return False
    p = pct / 100
    if p <= 0:
        return hits == 0
    if p >= 1:
        return hits == n
    return abs(hits / n - p) <= z * math.sqrt(p * (1 - p) / n)


def sample_entries(config, *, run=subprocess.run, which=None, now_ms=None, size=None):
    contexts = config["contexts"]
    size = size or contexts.get("sample_size", 200)
    src = contexts["sample"]
    if "fixed" in src:
        return src["fixed"][:size]
    now_ms = now_ms if now_ms is not None else rm_common.now_ms()
    cli = rm_common.find_cli("newrelic", **({"which": which} if which else {}))
    account = config["newrelic"]["accounts"][src["account"]]
    rows, _ = nr_gate.pull_raw(lambda q: nr_gate.nrql(account, q, run=run, cli=cli), src["nrql"],
                               now_ms - DAY, now_ms)
    entries, seen = [], set()
    for row in rows:
        if row.get(src["key_field"]) is None:
            continue
        key = str(row[src["key_field"]])
        if key in seen:
            continue
        seen.add(key)
        entries.append({"key": key, "attributes": {attr: row[field] for attr, field
                                                   in src.get("attribute_fields", {}).items()
                                                   if row.get(field) is not None}})
        if len(entries) == size:
            break
    return entries


def _reaches_moving_part(served, moving_part):
    if moving_part == "fallthrough":
        return served["reason_kind"] == "FALLTHROUGH"
    return served["reason_kind"] == "RULE_MATCH" and served["rule_id"] == moving_part["rule_id"]


def main(argv=None, *, run=subprocess.run, which=None, now=rm_common.now_ms):
    parser = argparse.ArgumentParser(description="Check served values against the plan.")
    parser.add_argument("--config", required=True)
    parser.add_argument("--sample", type=int)
    args = parser.parse_args(argv)
    try:
        config = rm_common.load_doc(args.config, "config")
        flag_cfg = config["flag"]
        ldcli = rm_common.find_cli("ldcli", **({"which": which} if which else {}))
        norm = ld_state.normalise(ld_state.get_flag(config, run=run, ldcli=ldcli), flag_cfg["environment"])
        pct = ld_state.pct_of(ld_state.moving_weights(norm, flag_cfg["moving_part"], flag_cfg["new_path_variation"]))
        needed = clause_attributes(norm)
        new_value = flag_cfg["new_path_variation"]

        def check(entries, want_new):
            out = []
            for entry in entries:
                served = evaluate(config, build_context(entry, config, needed), run=run, ldcli=ldcli)
                out.append({"key": entry["key"], **served, "ok": (served["value"] == new_value) == want_new})
            return out

        internal = check(config["contexts"].get("internal", []), True)
        excluded = check(config["contexts"].get("excluded", []), False)
        sampled = []
        for entry in sample_entries(config, run=run, which=which, now_ms=now(), size=args.sample):
            served = evaluate(config, build_context(entry, config, needed), run=run, ldcli=ldcli)
            sampled.append({"key": entry["key"], **served})
    except rm_common.CliError as error:
        print(f"CLI failed: {error}", file=sys.stderr)
        return 66
    except (rm_common.UsageError, rm_common.Unavailable) as error:
        print(str(error), file=sys.stderr)
        return rm_common.exit_for(error)
    considered = [s for s in sampled if _reaches_moving_part(s, flag_cfg["moving_part"])]
    hits = sum(s["value"] == new_value for s in considered)
    sample_ok = share_ok(hits, len(considered), pct)
    ok = all(c["ok"] for c in internal + excluded) and sample_ok
    summary = {"pct": pct, "internal": internal, "excluded": excluded,
               "sample": {"n": len(sampled), "considered": len(considered), "hits": hits,
                          "share": hits / len(considered) if considered else None, "ok": sample_ok},
               "ok": ok}
    rm_common.emit(summary, f"{'as expected' if ok else 'NOT as expected'}: {hits}/{len(considered)} "
                            f"sampled contexts on the new path at {pct:g}%")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
