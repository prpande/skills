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

SKIPPED_ATTRIBUTES = {"key", "kind"}
ZERO_HIT_ODDS = 0.01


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


def evaluate(config, context, *, run=subprocess.run, ldcli="ldcli"):
    flag = config["flag"]
    doc = rm_common.run_json([ldcli, "contexts", "evaluate-instance", "--project", flag["project"],
                              "--environment", flag["environment"], "--data", json.dumps(context),
                              "-o", "json"], run=run)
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
    """True when a correct step would show no hits in n contexts less than 1% of the time."""
    return n > 0 and (1 - pct / 100) ** n <= ZERO_HIT_ODDS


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
        needed = clause_attributes(norm) | segment_attributes(norm, config)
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
        for entry in sample_entries(config, run=run, which=which, now_ms=now(), size=args.sample,
                                     required=required_attributes(config, needed)):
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
    exempt_keys = {e["key"] for e in config["contexts"].get("internal", [])}
    strays = [s["key"] for s in sampled
              if pct <= 0 and s["value"] == new_value and s["key"] not in exempt_keys
              and s["reason_kind"] == "TARGET_MATCH"]
    ok = all(c["ok"] for c in internal + excluded) and sample_ok and not strays
    summary = {"pct": pct, "internal": internal, "excluded": excluded, "strays_on_new_path": strays,
               "sample": {"n": len(sampled), "considered": len(considered), "hits": hits,
                          "share": hits / len(considered) if considered else None, "ok": sample_ok,
                          "detects_zero": sees_zero_hits(len(considered), pct)},
               "ok": ok}
    note = "" if pct <= 0 or sees_zero_hits(len(considered), pct) else "; too few contexts to tell zero hits from a correct step"
    rm_common.emit(summary, f"{'as expected' if ok else 'NOT as expected'}: {hits}/{len(considered)} "
                            f"sampled contexts on the new path at {pct:g}%{note}"
                            + (f"; {len(strays)} sampled contexts outside the moving part still on the new path"
                               if strays else ""))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
