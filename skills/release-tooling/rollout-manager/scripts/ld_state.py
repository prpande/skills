"""Read a LaunchDarkly flag and normalise one environment's state.

Usage: ld_state.py --config <config.json>
Exit 0 ok, 64 config or usage error, 66 ldcli unavailable or failing.
"""
import argparse
import json
import subprocess
import sys

import rm_common



def get_flag(config, *, run=subprocess.run, ldcli="ldcli"):
    flag = config["flag"]
    return rm_common.run_json([ldcli, "flags", "get", "--project", flag["project"],
                               "--flag", flag["key"], "-o", "json"], run=run)


def _vkey(value):
    return json.dumps(value)


def _serve(raw, values):
    if raw.get("rollout"):
        roll = raw["rollout"]
        weights = {}
        for entry in roll.get("variations", []):
            key = _vkey(values[entry["variation"]])
            weights[key] = weights.get(key, 0) + entry["weight"]
        return {"rollout": weights, "context_kind": roll.get("contextKind"),
                "bucket_by": roll.get("bucketBy")}
    return {"value": values[raw["variation"]]}


def normalise(flag, env):
    envs = flag.get("environments") or {}
    if env not in envs:
        raise rm_common.UsageError(f"flag {flag.get('key')!r} has no environment {env!r}")
    data = envs[env]
    variations = [{"id": v["_id"], "value": v["value"]} for v in flag["variations"]]
    values = [v["value"] for v in variations]
    targets = []
    for entry in list(data.get("targets") or []) + list(data.get("contextTargets") or []):
        if entry.get("values"):
            targets.append({"value": values[entry["variation"]], "values": sorted(entry["values"]),
                            "context_kind": entry.get("contextKind", "user")})
    off = data.get("offVariation")
    return {
        "on": data["on"],
        "version": data["version"],
        "variations": variations,
        "fallthrough": _serve(data["fallthrough"], values),
        "rules": [{"id": r["_id"], "description": r.get("description", ""),
                   "clauses": r.get("clauses", []), "serve": _serve(r, values)}
                  for r in data.get("rules") or []],
        "targets": sorted(targets, key=lambda t: (_vkey(t["value"]), t["context_kind"])),
        "prerequisites": data.get("prerequisites") or [],
        "off_value": None if off is None else values[off],
    }


def moving_serve(norm, moving_part):
    if moving_part == "fallthrough":
        return norm["fallthrough"]
    rule_id = moving_part["rule_id"]
    for entry in norm["rules"]:
        if entry["id"] == rule_id:
            return entry["serve"]
    raise rm_common.UsageError(f"rule {rule_id!r} not found on the flag")


def moving_weights(norm, moving_part, new_value):
    serve = moving_serve(norm, moving_part)
    if "value" in serve:
        new = rm_common.FULL if serve["value"] == new_value else 0
    else:
        new = serve["rollout"].get(_vkey(new_value), 0)
    return {"new": new, "old": rm_common.FULL - new}


def pct_of(weights):
    return weights["new"] / 1000


def diff_outside(before, after, moving_part, *, label_rule):
    lines = []
    for key in ("on", "targets", "prerequisites", "off_value", "variations"):
        if before[key] != after[key]:
            lines.append(f"{key} changed: {before[key]!r} -> {after[key]!r}")
    if moving_part != "fallthrough" and before["fallthrough"] != after["fallthrough"]:
        lines.append("fallthrough changed")
    moving_id = None if moving_part == "fallthrough" else moving_part["rule_id"]
    old_rules = {r["id"]: r for r in before["rules"]}
    new_rules = {r["id"]: r for r in after["rules"]}
    for rule_id in old_rules.keys() - new_rules.keys():
        lines.append(f"rule {rule_id} removed")
    for rule_id in new_rules.keys() - old_rules.keys():
        lines.append(f"rule {rule_id} added")
    for rule_id in old_rules.keys() & new_rules.keys():
        old, new = dict(old_rules[rule_id]), dict(new_rules[rule_id])
        if rule_id == moving_id:
            old.pop("serve"), new.pop("serve")
            if label_rule:
                old.pop("description"), new.pop("description")
        if old != new:
            lines.append(f"rule {rule_id} changed")
    if [r["id"] for r in before["rules"] if r["id"] in new_rules] != \
            [r["id"] for r in after["rules"] if r["id"] in old_rules]:
        lines.append("rule order changed")
    return lines


def main(argv=None, *, run=subprocess.run, which=None):
    parser = argparse.ArgumentParser(description="Read and normalise a flag's state.")
    parser.add_argument("--config", required=True)
    args = parser.parse_args(argv)
    try:
        config = rm_common.load_doc(args.config, "config")
        ldcli = rm_common.find_cli("ldcli", **({"which": which} if which else {}))
        flag_cfg = config["flag"]
        state = normalise(get_flag(config, run=run, ldcli=ldcli), flag_cfg["environment"])
        weights = moving_weights(state, flag_cfg["moving_part"], flag_cfg["new_path_variation"])
    except rm_common.CliError as error:
        print(f"ldcli failed: {error}", file=sys.stderr)
        return 66
    except (rm_common.UsageError, rm_common.Unavailable) as error:
        print(str(error), file=sys.stderr)
        return rm_common.exit_for(error)
    rm_common.emit({"state": state, "moving_weights": weights, "pct": pct_of(weights)},
                   f"{flag_cfg['key']} v{state['version']} on={state['on']} "
                   f"moving part at {pct_of(weights):g}%")
    return 0


if __name__ == "__main__":
    sys.exit(main())
