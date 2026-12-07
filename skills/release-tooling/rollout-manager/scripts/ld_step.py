"""Change a flag's moving part with one guarded semantic patch, then assert the result.

Usage:
  ld_step.py step --folder <dir> --to <pct> --expect-version <v> --comment <text>
                  --how auto|go|off [--quote <text>] [--environment <env>]
  ld_step.py init --folder <dir> --quote <text> [--environment <env>]
Exit 0 done, 1 refused (nothing written), 2 the flag may have changed and something is wrong
(assert failed, state not saved, or unknown), 64 config or usage error, 66 ldcli unavailable.
"""
import argparse
import json
import subprocess
import sys

import ld_state
import policy
import rm_common

FULL = ld_state.FULL


class Refused(Exception):
    pass


class Uncertain(Exception):
    """The update call failed and the flag could not be re-read: it may have changed."""


def _ids(norm, new_value):
    new = [v["id"] for v in norm["variations"] if v["value"] == new_value]
    old = [v["id"] for v in norm["variations"] if v["value"] != new_value]
    if len(new) != 1 or len(old) != 1:
        raise rm_common.UsageError("only boolean flags with one new-path variation are supported")
    return new[0], old[0]


def build_instruction(norm, flag_cfg, pct):
    if not 0 <= pct <= 100:
        raise rm_common.UsageError(f"step {pct} is outside 0-100")
    serve = ld_state.moving_serve(norm, flag_cfg["moving_part"])
    new_id, old_id = _ids(norm, flag_cfg["new_path_variation"])
    new = round(pct * 1000)
    instruction = {"rolloutWeights": {new_id: new, old_id: FULL - new},
                   "rolloutContextKind": serve.get("context_kind") or flag_cfg["context_kind"]}
    bucket_by = serve.get("bucket_by") or flag_cfg.get("bucket_by")
    if bucket_by:
        instruction["rolloutBucketBy"] = bucket_by
    moving = flag_cfg["moving_part"]
    if moving == "fallthrough":
        return [{"kind": "updateFallthroughVariationOrRollout", **instruction}]
    out = [{"kind": "updateRuleVariationOrRollout", "ruleId": moving["rule_id"], **instruction}]
    if flag_cfg.get("rule_label"):
        out.append({"kind": "updateRuleDescription", "ruleId": moving["rule_id"],
                    "description": flag_cfg["rule_label"].replace("{pct}", f"{pct:g}")})
    return out


class _Session:
    def __init__(self, folder, env_override, run, ldcli):
        self.paths = rm_common.folder_paths(folder)
        self.config = rm_common.load_doc(self.paths["config"], "config")
        self.state = rm_common.load_doc(self.paths["state"], "state")
        self.flag_cfg = self.config["flag"]
        self.env = env_override or self.flag_cfg["environment"]
        self.override = env_override is not None and env_override != self.flag_cfg["environment"]
        self.run = run
        self.ldcli = ldcli

    def read(self):
        flag = ld_state.get_flag(self.config, run=self.run, ldcli=self.ldcli)
        return flag, ld_state.normalise(flag, self.env)

    def weights(self, norm):
        return ld_state.moving_weights(norm, self.flag_cfg["moving_part"], self.flag_cfg["new_path_variation"])

    def snapshot(self, flag, version):
        name = f"{self.env}-{version}.json" if self.override else f"{version}.json"
        rm_common.write_json_atomic(self.paths["snapshots"] / name, flag)

    def write(self, before_flag, before, instructions, comment):
        """Send one patch; return the re-read state, or raise Refused when nothing was written."""
        self.snapshot(before_flag, before["version"])
        body = {"environmentKey": self.env, "comment": comment, "instructions": instructions}
        try:
            rm_common.run_json([self.ldcli, "flags", "update", "--project", self.flag_cfg["project"],
                                "--flag", self.flag_cfg["key"], "--semantic-patch",
                                "--data", json.dumps(body), "-o", "json"], run=self.run)
        except (rm_common.CliError, rm_common.Unavailable) as error:
            try:
                _, after = self.read()
            except rm_common.Unavailable as reread:
                raise Uncertain(f"ldcli update failed ({error}) and the re-read failed ({reread})") from None
            if after["version"] == before["version"]:
                raise Refused(f"ldcli update failed and the flag is unchanged: {error}") from None
        return self.read()[1]

    def save(self, version, weights, step):
        """Record the verified write; return a problem line when the state file could not be saved."""
        if self.override:
            return None
        try:
            with rm_common.state_lock(self.paths["state"]):
                state = rm_common.load_doc(self.paths["state"], "state")
                state["flag_version"] = version
                state["flag_weights"] = weights
                if step:
                    state["steps"].append(step)
                rm_common.write_json_atomic(self.paths["state"], state)
        except (OSError, rm_common.Locked, rm_common.UsageError) as error:
            return f"the flag change is live but state.json was not saved: {error}"
        return None


def _authorise(s, folder, before, to_pct, how, quote, decide, clock):
    """Raise Refused unless this step has the authority and the flag is as last verified."""
    if how == "go" and not (quote or "").strip():
        raise Refused("a go step needs the user's words in --quote")
    known = s.state.get("flag_version")
    if not s.override and how != "off" and known is not None and before["version"] != known:
        raise Refused(f"the flag changed outside the skill (v{known} -> v{before['version']}); adopt it first")
    try:
        serve = ld_state.moving_serve(before, s.flag_cfg["moving_part"])
    except rm_common.UsageError as error:
        raise Refused(str(error)) from None
    if "value" in serve and how == "auto":
        raise Refused("the moving part serves a fixed variation; only a go step can turn it into a rollout")
    live, expected = s.weights(before), s.state.get("flag_weights")
    if not s.override and how != "off" and expected and live != expected:
        raise Refused(f"live weights {live} differ from the last verified {expected}")
    if how == "auto" and not s.override:
        decision = decide(folder, now_ms=clock(), live_version=before["version"])
        if not decision["allowed"]:
            failing = [c["name"] for c in decision["conditions"] if not c["ok"]]
            raise Refused(f"policy does not allow an automatic step; failing: {failing}")
        if decision["next"] != to_pct:
            raise Refused(f"an automatic step goes only to the policy's next rung, {decision['next']}")


def step(folder, to_pct, *, expect_version, comment, how, quote=None, env_override=None,
         run=subprocess.run, ldcli="ldcli", clock=rm_common.now_ms, decide=None):
    if how not in ("auto", "go", "off"):
        raise rm_common.UsageError(f"--how must be auto, go or off, not {how!r}")
    if how == "off" and to_pct != 0:
        raise rm_common.UsageError("--how off only sets the moving part to 0%")
    if not (comment or "").strip():
        return 1, {"result": "refused", "reason": "an empty comment is not allowed"}
    s = _Session(folder, env_override, run, ldcli)
    moving = s.flag_cfg["moving_part"]
    before_flag, before = s.read()
    try:
        if before["version"] != expect_version:
            raise Refused(f"live version {before['version']} is not the expected {expect_version}")
        _authorise(s, folder, before, to_pct, how, quote, decide or policy.decide, clock)
        live = s.weights(before)
        instructions = build_instruction(before, s.flag_cfg, to_pct)
        after = s.write(before_flag, before, instructions, comment)
    except Refused as error:
        return 1, {"result": "refused", "reason": str(error)}
    except Uncertain as error:
        return 2, {"result": "unknown", "problems": [f"{error}; read the flag before doing anything else"]}
    target = {"new": round(to_pct * 1000), "old": FULL - round(to_pct * 1000)}
    problems = []
    if after["version"] != expect_version + 1:
        problems.append(f"version is {after['version']}, expected {expect_version + 1}")
    if s.weights(after) != target:
        problems.append(f"moving part weights are {s.weights(after)}, expected {target}")
    problems += ld_state.diff_outside(before, after, moving, label_rule=bool(s.flag_cfg.get("rule_label")))
    result = {"flag": s.flag_cfg["key"], "environment": s.env, "from": ld_state.pct_of(live),
              "to": to_pct, "version": after["version"]}
    if problems:
        return 2, {**result, "result": "assert failed", "problems": problems}
    not_saved = s.save(after["version"], target, {"from": ld_state.pct_of(live), "to": to_pct,
                                                  "version": after["version"], "at": clock(), "how": how,
                                                  "quote": quote})
    if not_saved:
        return 2, {**result, "result": "verified, not saved", "problems": [not_saved]}
    return 0, {**result, "result": "verified"}


def _next_init_op(s, norm):
    """The next step-0 write as (label, instructions, keys it may change, effect check), or None."""
    cfg = s.flag_cfg
    new_value = cfg["new_path_variation"]
    new_id, _ = _ids(norm, new_value)

    def targeted(state):
        return {v for t in state["targets"] if t["value"] == new_value
                and t["context_kind"] == cfg["context_kind"] for v in t["values"]}

    missing = [k for k in s.config["contexts"].get("internal_targets", []) if k not in targeted(norm)]
    if s.weights(norm)["new"] != 0 or "value" in ld_state.moving_serve(norm, cfg["moving_part"]):
        return ("moving part to 0%", build_instruction(norm, cfg, 0), (),
                lambda after: s.weights(after)["new"] == 0)
    if missing:
        return (f"internal targets {missing}",
                [{"kind": "addTargets", "variationId": new_id, "values": missing,
                  "contextKind": cfg["context_kind"]}], ("targets",),
                lambda after: set(missing) <= targeted(after))
    if not norm["on"]:
        return "turn on", [{"kind": "turnFlagOn"}], ("on",), lambda after: after["on"]
    return None


def init(folder, *, quote, env_override=None, run=subprocess.run, ldcli="ldcli", clock=rm_common.now_ms):
    if not (quote or "").strip():
        return 1, {"result": "refused", "reason": "init needs the user's go, quoted"}
    s = _Session(folder, env_override, run, ldcli)
    label_rule = bool(s.flag_cfg.get("rule_label"))
    done = []
    flag, norm = s.read()
    if norm["on"] and s.weights(norm)["new"] > 0:
        return 1, {"result": "refused", "done": done,
                   "reason": f"the flag is on and serves the new path to {ld_state.pct_of(s.weights(norm)):g}%; "
                             "this rollout is in flight, adopt it"}
    while (op := _next_init_op(s, norm)) is not None:
        label, instructions, allowed, took_effect = op
        try:
            after = s.write(flag, norm, instructions, f"rollout-manager step 0: {label}")
        except Refused as error:
            return 1, {"result": "refused", "reason": str(error), "done": done}
        except Uncertain as error:
            return 2, {"result": "unknown", "problems": [str(error)], "done": done}
        problems = [line for line in ld_state.diff_outside(norm, after, s.flag_cfg["moving_part"],
                                                           label_rule=label_rule)
                    if not line.startswith(allowed)]
        if after["version"] != norm["version"] + 1:
            problems.append(f"version is {after['version']}, expected {norm['version'] + 1}")
        if not took_effect(after):
            problems.append(f"{label} did not take effect")
        if problems:
            return 2, {"result": "assert failed", "op": label, "problems": problems, "done": done}
        done.append(label)
        flag, norm = s.read()
    step_entry = None if s.state["steps"] else {"from": None, "to": 0, "version": norm["version"],
                                                "at": clock(), "how": "init", "quote": quote}
    not_saved = s.save(norm["version"], s.weights(norm), step_entry)
    result = {"result": "verified", "environment": s.env, "version": norm["version"], "done": done}
    if not_saved:
        return 2, {**result, "result": "verified, not saved", "problems": [not_saved]}
    return 0, result


def main(argv=None, *, run=subprocess.run, which=None, clock=rm_common.now_ms):
    parser = argparse.ArgumentParser(description="Guarded LaunchDarkly writes for a rollout.")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_step = sub.add_parser("step")
    p_step.add_argument("--folder", required=True)
    p_step.add_argument("--to", type=float, required=True)
    p_step.add_argument("--expect-version", type=int, required=True)
    p_step.add_argument("--comment", required=True)
    p_step.add_argument("--how", required=True, choices=["auto", "go", "off"])
    p_step.add_argument("--quote")
    p_step.add_argument("--environment")
    p_init = sub.add_parser("init")
    p_init.add_argument("--folder", required=True)
    p_init.add_argument("--quote", required=True)
    p_init.add_argument("--environment")
    args = parser.parse_args(argv)
    try:
        ldcli = rm_common.find_cli("ldcli", **({"which": which} if which else {}))
        if args.cmd == "step":
            code, result = step(args.folder, args.to, expect_version=args.expect_version,
                                comment=args.comment, how=args.how, quote=args.quote,
                                env_override=args.environment, run=run, ldcli=ldcli, clock=clock)
        else:
            code, result = init(args.folder, quote=args.quote, env_override=args.environment,
                                run=run, ldcli=ldcli, clock=clock)
    except rm_common.CliError as error:
        print(f"ldcli failed: {error}", file=sys.stderr)
        return 66
    except (rm_common.UsageError, rm_common.Unavailable) as error:
        print(str(error), file=sys.stderr)
        return rm_common.exit_for(error)
    rm_common.emit(result, f"{result.get('result')}: {result.get('reason') or result.get('problems') or ''}")
    return code


if __name__ == "__main__":
    sys.exit(main())
