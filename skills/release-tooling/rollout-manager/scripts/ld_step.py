"""Change a flag's moving part with one guarded semantic patch, then assert the result.

Usage:
  ld_step.py step --folder <dir> --to <pct> --expect-version <v> --comment <text>
                  --how auto|go|off [--quote <text>] [--owner-id <id>] [--environment <env>]
  ld_step.py init --folder <dir> --quote <text> [--owner-id <id>] [--environment <env>]
--environment must be listed in config flag.test_environments; a step there needs --how go.
An auto or go step, and init, on the config's environment needs --owner-id equal to state.json's
lease owner; the state lock is held for the whole read, write, assert and save, and the lease is
checked again before each write.
Exit 0 done, 1 refused (nothing written), 2 the flag may have changed and something is wrong
(assert failed, state not saved, or unknown), 64 config or usage error, 66 ldcli unavailable.
"""
import argparse
import contextlib
import json
import subprocess
import sys

import ld_state
import policy
import rm_common


class Refused(Exception):
    pass


class Uncertain(Exception):
    """The update call failed and the flag could not be re-read: it may have changed."""


def _ids(norm, new_value):
    if not isinstance(new_value, bool) or not all(isinstance(v["value"], bool) for v in norm["variations"]):
        raise rm_common.UsageError("only boolean flags with a boolean new-path variation are supported")
    new = [v["id"] for v in norm["variations"] if v["value"] == new_value]
    old = [v["id"] for v in norm["variations"] if v["value"] != new_value]
    if len(new) != 1 or len(old) != 1:
        raise rm_common.UsageError("only boolean flags with one new-path variation are supported")
    return new[0], old[0]


def _bucketing(serve, flag_cfg):
    """Context kind and bucket-by a step writes: the live rollout's own, the config's only for a fixed serve."""
    if "value" in serve:
        return flag_cfg["context_kind"], flag_cfg.get("bucket_by")
    return serve.get("context_kind") or flag_cfg["context_kind"], serve.get("bucket_by")


def build_instruction(norm, flag_cfg, pct):
    if not 0 <= pct <= 100:
        raise rm_common.UsageError(f"step {pct} is outside 0-100")
    serve = ld_state.moving_serve(norm, flag_cfg["moving_part"])
    new_id, old_id = _ids(norm, flag_cfg["new_path_variation"])
    new = round(pct * 1000)
    context_kind, bucket_by = _bucketing(serve, flag_cfg)
    instruction = {"rolloutWeights": {new_id: new, old_id: rm_common.FULL - new},
                   "rolloutContextKind": context_kind}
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
        env_override = env_override or None
        self.env = env_override or self.flag_cfg["environment"]
        self.override = env_override is not None and env_override != self.flag_cfg["environment"]
        if self.override and env_override not in self.flag_cfg.get("test_environments", []):
            raise rm_common.UsageError(f"--environment {env_override!r} is not listed in flag.test_environments")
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

    def reread(self, what):
        try:
            flag, norm = self.read()
            self.weights(norm)
            return flag, norm
        except (rm_common.CliError, rm_common.Unavailable, rm_common.UsageError) as error:
            raise Uncertain(f"{what} and the re-read failed ({error})") from None

    @contextlib.contextmanager
    def transaction(self):
        """Hold the state lock for a whole read, write, assert and save; state is re-read once it is held.

        The lock file is not re-entrant, so nothing inside may take it again. A test-environment
        session never touches state.json and takes no lock.
        """
        if self.override:
            yield
            return
        with contextlib.ExitStack() as stack:
            try:
                stack.enter_context(rm_common.state_lock(self.paths["state"]))
            except rm_common.Locked as error:
                raise Refused(str(error)) from None
            self.state = rm_common.load_doc(self.paths["state"], "state")
            yield

    def check_lease(self, owner_id):
        """Raise Refused unless the lease re-read from disk still names owner_id."""
        lease = rm_common.load_doc(self.paths["state"], "state").get("lease")
        if not lease or lease["owner_id"] != owner_id:
            raise Refused("this session does not hold the rollout's lease")

    def write(self, before_flag, before, instructions, comment, *, lease_owner_id=None, needs_lease=False):
        """Send one patch; return the re-read (flag, state), or raise Refused when nothing was written."""
        if needs_lease and not self.override:
            self.check_lease(lease_owner_id)
        try:
            self.snapshot(before_flag, before["version"])
        except OSError as error:
            raise Refused(f"the flag snapshot could not be saved ({error})") from None
        body = {"environmentKey": self.env, "comment": comment, "instructions": instructions}
        try:
            rm_common.run_json([self.ldcli, "flags", "update", "--project", self.flag_cfg["project"],
                                "--flag", self.flag_cfg["key"], "--semantic-patch",
                                "--data", json.dumps(body), "-o", "json"], run=self.run)
        except (rm_common.CliError, rm_common.Unavailable) as error:
            after_flag, after = self.reread(f"ldcli update failed ({error})")
            if after["version"] == before["version"]:
                raise Refused(f"ldcli update failed and the flag is unchanged: {error}") from None
            return after_flag, after
        return self.reread("the update was sent")

    def save(self, version, weights, step):
        """Record the verified write inside the open transaction; return a problem line if it could not be saved."""
        if self.override:
            return None
        try:
            state = rm_common.load_doc(self.paths["state"], "state")
            state["flag_version"] = version
            state["flag_weights"] = weights
            if step:
                state["steps"].append(step)
            rm_common.write_json_atomic(self.paths["state"], state)
        except (OSError, rm_common.UsageError) as error:
            return f"the flag change is live but state.json was not saved: {error}"
        return None


def _authorise(s, folder, before, *, to_pct, how, quote, owner_id, decide, clock):
    """Raise Refused unless this step has the authority and the flag is as last verified."""
    if s.override and how != "go":
        raise Refused("a write to another environment needs --how go")
    if how == "go" and not (quote or "").strip():
        raise Refused("a go step needs the user's words in --quote")
    if how == "off" and s.config.get("flag_off_grant") is not True and not (quote or "").strip():
        raise Refused("an off step needs the user's words in --quote when flag_off_grant is not true")
    lease = s.state.get("lease")
    if not s.override and how != "off" and (not lease or lease["owner_id"] != owner_id):
        raise Refused("this session does not hold the rollout's lease")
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


def step(folder, to_pct, *, expect_version, comment, how, quote=None, env_override=None, owner_id=None,
         run=subprocess.run, ldcli="ldcli", clock=rm_common.now_ms, decide=None):
    if how not in ("auto", "go", "off"):
        raise rm_common.UsageError(f"--how must be auto, go or off, not {how!r}")
    if how == "off" and to_pct != 0:
        raise rm_common.UsageError("--how off only sets the moving part to 0%")
    if not (comment or "").strip():
        return 1, {"result": "refused", "reason": "an empty comment is not allowed"}
    s = _Session(folder, env_override, run, ldcli)
    try:
        with s.transaction():
            return _run_step(s, folder, to_pct, expect_version=expect_version, comment=comment, how=how,
                             quote=quote, owner_id=owner_id, clock=clock, decide=decide)
    except Refused as error:
        return 1, {"result": "refused", "reason": str(error)}


def _run_step(s, folder, to_pct, *, expect_version, comment, how, quote, owner_id, clock, decide):
    moving = s.flag_cfg["moving_part"]
    target = {"new": round(to_pct * 1000), "old": rm_common.FULL - round(to_pct * 1000)}
    before_flag, before = s.read()
    known = s.state.get("flag_version")
    outside_edit = how == "off" and not s.override and known is not None and before["version"] != known
    try:
        if how != "off" and before["version"] != expect_version:
            raise Refused(f"live version {before['version']} is not the expected {expect_version}")
        _authorise(s, folder, before, to_pct=to_pct, how=how, quote=quote, owner_id=owner_id,
                   decide=decide or policy.decide, clock=clock)
        live = s.weights(before)
        unchanged = live == target and (how == "off" or "rollout" in ld_state.moving_serve(before, moving))
        if unchanged:
            after = before
        else:
            instructions = build_instruction(before, s.flag_cfg, to_pct)
            _, after = s.write(before_flag, before, instructions, comment,
                               lease_owner_id=owner_id, needs_lease=how != "off")
    except Refused as error:
        return 1, {"result": "refused", "reason": str(error)}
    except Uncertain as error:
        return 2, {"result": "unknown", "problems": [f"{error}; read the flag before doing anything else"]}
    problems = []
    if not unchanged:
        if after["version"] != before["version"] + 1:
            problems.append(f"version is {after['version']}, expected {before['version'] + 1}")
        if s.weights(after) != target:
            problems.append(f"moving part weights are {s.weights(after)}, expected {target}")
        after_serve = ld_state.moving_serve(after, moving)
        if "rollout" in after_serve and (after_serve["context_kind"], after_serve["bucket_by"]) != \
                _bucketing(ld_state.moving_serve(before, moving), s.flag_cfg):
            problems.append("the moving part's context kind or bucket-by changed")
        problems += ld_state.diff_outside(before, after, moving, label_rule=bool(s.flag_cfg.get("rule_label")))
    result = {"flag": s.flag_cfg["key"], "environment": s.env, "from": ld_state.pct_of(live),
              "to": to_pct, "version": after["version"]}
    if outside_edit:
        result["outside_change"] = f"the flag was at v{known} in state.json, not v{before['version']}; adopt it"
    if problems:
        return 2, {**result, "result": "assert failed", "problems": problems}
    if unchanged:
        return 0, {**result, "result": "verified"}
    saved_version = known if outside_edit else after["version"]
    not_saved = s.save(saved_version, target, {"from": ld_state.pct_of(live), "to": to_pct,
                                               "version": after["version"], "at": clock(), "how": how,
                                               "quote": quote})
    if not_saved:
        return 2, {**result, "result": "verified, not saved", "problems": [not_saved]}
    return 0, {**result, "result": "verified"}


def _exposed_serves(s, norm):
    """Names of the serves other than the moving part that give ordinary contexts the new variation."""
    new_key = json.dumps(s.flag_cfg["new_path_variation"])
    moving = s.flag_cfg["moving_part"]
    serves = [] if moving == "fallthrough" else [("fallthrough", norm["fallthrough"])]
    serves += [(f"rule {r['id']}", r["serve"]) for r in norm["rules"]
               if moving == "fallthrough" or r["id"] != moving["rule_id"]]
    return [name for name, serve in serves
            if (serve["value"] == s.flag_cfg["new_path_variation"] if "value" in serve
                else serve["rollout"].get(new_key, 0) > 0)]


def _unexpected_targets(s, norm):
    """Individual targets on the new variation that are not the configured internal contexts."""
    internal = set(s.config["contexts"].get("internal_targets", []))
    return sorted(f"{t['context_kind']}:{v}" for t in norm["targets"]
                  if t["value"] == s.flag_cfg["new_path_variation"]
                  for v in t["values"]
                  if v not in internal or t["context_kind"] != s.flag_cfg["context_kind"])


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


def init(folder, *, quote, env_override=None, owner_id=None, run=subprocess.run, ldcli="ldcli",
         clock=rm_common.now_ms):
    if not (quote or "").strip():
        return 1, {"result": "refused", "reason": "init needs the user's go, quoted"}
    s = _Session(folder, env_override, run, ldcli)
    try:
        with s.transaction():
            return _run_init(s, quote=quote, owner_id=owner_id, clock=clock)
    except Refused as error:
        return 1, {"result": "refused", "reason": str(error), "done": []}


def _run_init(s, *, quote, owner_id, clock):
    lease = s.state.get("lease")
    if not s.override and (not lease or lease["owner_id"] != owner_id):
        return 1, {"result": "refused", "reason": "this session does not hold the rollout's lease", "done": []}
    label_rule = bool(s.flag_cfg.get("rule_label"))
    done = []
    flag, norm = s.read()
    if not s.override:
        exposed = _exposed_serves(s, norm)
        if exposed:
            return 1, {"result": "refused", "done": done,
                       "reason": f"{', '.join(exposed)} serve the new path outside the moving part; "
                                 "set them to the old path first, or adopt the rollout if it is in flight"}
        unexpected = _unexpected_targets(s, norm)
        if unexpected:
            return 1, {"result": "refused", "done": done,
                       "reason": f"individual targets {unexpected} get the new path and are not internal "
                                 "contexts; remove them first, or adopt the rollout if it is in flight"}
        if norm["on"] and s.weights(norm)["new"] > 0:
            return 1, {"result": "refused", "done": done,
                       "reason": f"the flag is on and serves the new path to {ld_state.pct_of(s.weights(norm)):g}%; "
                                 "this rollout is in flight, adopt it"}
    while (op := _next_init_op(s, norm)) is not None:
        label, instructions, allowed, took_effect = op
        try:
            after_flag, after = s.write(flag, norm, instructions, f"rollout-manager step 0: {label}",
                                        lease_owner_id=owner_id, needs_lease=True)
        except Refused as error:
            if done:
                return 2, {"result": "unknown", "done": done,
                           "problems": [f"{error}; earlier step 0 writes were applied"]}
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
        flag, norm = after_flag, after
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
    p_step.add_argument("--owner-id")
    p_step.add_argument("--environment")
    p_init = sub.add_parser("init")
    p_init.add_argument("--folder", required=True)
    p_init.add_argument("--quote", required=True)
    p_init.add_argument("--owner-id")
    p_init.add_argument("--environment")
    args = parser.parse_args(argv)
    try:
        ldcli = rm_common.find_cli("ldcli", **({"which": which} if which else {}))
        if args.cmd == "step":
            code, result = step(args.folder, args.to, expect_version=args.expect_version,
                                comment=args.comment, how=args.how, quote=args.quote,
                                env_override=args.environment, owner_id=args.owner_id, run=run, ldcli=ldcli, clock=clock)
        else:
            code, result = init(args.folder, quote=args.quote, env_override=args.environment,
                                owner_id=args.owner_id, run=run, ldcli=ldcli, clock=clock)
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
