"""Fake ldcli and newrelic runners, and builders for flag documents."""
import copy
import json
import pathlib
import re
import sys
import types

REPO = pathlib.Path(__file__).resolve().parents[3]
SCRIPTS = REPO / "skills" / "release-tooling" / "rollout-manager" / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

TRUE_ID = "v-true"
FALSE_ID = "v-false"
VARIATIONS = [{"_id": TRUE_ID, "value": True}, {"_id": FALSE_ID, "value": False}]


def rollout(pct, context_kind="user", bucket_by=None):
    new = round(pct * 1000)
    out = {"variations": [{"variation": 0, "weight": new}, {"variation": 1, "weight": 100000 - new}],
           "contextKind": context_kind}
    if bucket_by:
        out["bucketBy"] = bucket_by
    return out


def rule(rid, pct=None, variation=None, description="", clauses=None, bucket_by=None):
    out = {"_id": rid, "description": description,
           "clauses": clauses if clauses is not None else [
               {"attribute": "platform", "op": "in", "values": ["iOS"], "contextKind": "user", "negate": False}]}
    if pct is not None:
        out["rollout"] = rollout(pct, bucket_by=bucket_by)
    else:
        out["variation"] = 1 if variation is None else variation
    return out


def flag_json(env="production", on=True, version=5, fallthrough_pct=10.0, fixed=None,
              rules=(), targets=(), bucket_by=None, key="enable-x"):
    fallthrough = {"variation": fixed} if fixed is not None else {
        "rollout": rollout(fallthrough_pct, bucket_by=bucket_by)}
    return {
        "key": key,
        "variations": copy.deepcopy(VARIATIONS),
        "environments": {env: {
            "on": on, "version": version, "fallthrough": fallthrough,
            "rules": [copy.deepcopy(r) for r in rules],
            "targets": [copy.deepcopy(t) for t in targets],
            "contextTargets": [], "prerequisites": [], "offVariation": 1,
        }},
    }


def done(stdout="", code=0, stderr=""):
    return types.SimpleNamespace(returncode=code, stdout=stdout, stderr=stderr)


def arg(argv, name):
    return argv[argv.index(name) + 1]


class FakeLd:
    """Stands in for `subprocess.run` when the argv is an ldcli call."""

    def __init__(self, flag, evaluator=None, audit=None):
        self.flag = flag
        self.calls = []
        self.updates = []
        self.before_update = None
        self.mutate_other = None
        self.evaluator = evaluator
        self.audit = audit or []
        self.fail = None
        self.fail_evaluate = None
        self.rate_limited_evaluations = set()
        self.rate_limit_body = '{"code":"rate_limited","message":"Rate limit exceeded"}'
        self.evaluations = 0

    def __call__(self, argv, **kwargs):
        self.calls.append(list(argv))
        if self.fail:
            code, out = self.fail
            return done(out, code)
        verb = argv[1:3]
        if verb == ["contexts", "evaluate-instance"]:
            self.evaluations += 1
            if self.fail_evaluate:
                code, out = self.fail_evaluate
                return done(out, code)
            if self.evaluations in self.rate_limited_evaluations:
                return done(self.rate_limit_body, 1)
        if verb == ["flags", "get"]:
            return done(json.dumps(self.flag))
        if verb == ["flags", "update"]:
            assert "--semantic-patch" in argv
            body = json.loads(arg(argv, "--data"))
            self.updates.append(body)
            if self.before_update:
                self.before_update(self)
            env = self.flag["environments"][body["environmentKey"]]
            for instruction in body["instructions"]:
                self._apply(env, instruction)
            env["version"] += 1
            if self.mutate_other:
                self.mutate_other(env)
            return done(json.dumps(self.flag))
        if verb == ["contexts", "evaluate-instance"]:
            context = json.loads(arg(argv, "--data"))
            value, kind, rule_id = self.evaluator(context)
            reason = {"kind": kind, "ruleIndex": -1, "ruleID": rule_id or "", "prerequisiteKey": "",
                      "inExperiment": False, "errorKind": ""}
            return done(json.dumps({"totalCount": 2, "_links": {}, "items": [
                {"key": "other-flag", "name": "Other", "_value": False, "reason": {"kind": "OFF"}},
                {"key": self.flag["key"], "name": "Display Name", "_value": value, "reason": reason}]}))
        if verb == ["audit-log", "list"]:
            return done(json.dumps({"items": self.audit}))
        return done("", 1, f"unexpected argv {argv}")

    def _index(self, variation_id):
        return [v["_id"] for v in self.flag["variations"]].index(variation_id)

    def _serve(self, instruction):
        if "variationId" in instruction:
            return {"variation": self._index(instruction["variationId"])}
        out = {"variations": [{"variation": self._index(vid), "weight": w}
                              for vid, w in instruction["rolloutWeights"].items()],
               "contextKind": instruction.get("rolloutContextKind", "user")}
        if instruction.get("rolloutBucketBy"):
            out["bucketBy"] = instruction["rolloutBucketBy"]
        return {"rollout": out}

    def _rule(self, env, rule_id):
        return next(r for r in env["rules"] if r["_id"] == rule_id)

    def _apply(self, env, instruction):
        kind = instruction["kind"]
        if kind == "updateFallthroughVariationOrRollout":
            env["fallthrough"] = self._serve(instruction)
        elif kind == "updateRuleVariationOrRollout":
            target = self._rule(env, instruction["ruleId"])
            target.pop("variation", None)
            target.pop("rollout", None)
            target.update(self._serve(instruction))
        elif kind == "updateRuleDescription":
            self._rule(env, instruction["ruleId"])["description"] = instruction["description"]
        elif kind == "addTargets":
            index = self._index(instruction["variationId"])
            entry = next((t for t in env["targets"] if t["variation"] == index), None)
            if entry is None:
                entry = {"variation": index, "values": [], "contextKind": instruction["contextKind"]}
                env["targets"].append(entry)
            entry["values"].extend(v for v in instruction["values"] if v not in entry["values"])
        elif kind == "turnFlagOn":
            env["on"] = True
        else:
            raise AssertionError(f"unknown instruction {kind}")


class FakeNr:
    """Stands in for `subprocess.run` when the argv is a newrelic nrql call."""

    def __init__(self, rows):
        self.rows = rows
        self.calls = []
        self.queries = []
        self.fail_on = None

    def __call__(self, argv, **kwargs):
        self.calls.append(list(argv))
        query = arg(argv, "--query")
        self.queries.append(query)
        if self.fail_on and self.fail_on in query:
            return done("", 1, "Error: query failed")
        since = int(re.search(r"SINCE (\d+)", query).group(1))
        until = int(re.search(r"UNTIL (\d+)", query).group(1))
        return done(json.dumps(self.rows(query, since, until)))


def routed(ld=None, nr=None):
    """One runner that sends ldcli argv to `ld` and newrelic argv to `nr`."""
    def run(argv, **kwargs):
        name = pathlib.Path(argv[0]).stem.lower()
        if name == "ldcli":
            return ld(argv, **kwargs)
        if name == "newrelic":
            return nr(argv, **kwargs)
        raise AssertionError(f"unexpected binary {argv[0]}")
    return run


def example_config(**overrides):
    config = {
        "schema_version": 1,
        "flag": {"project": "proj", "environment": "production", "key": "enable-x",
                 "kind": "backend", "new_path_variation": True, "moving_part": "fallthrough",
                 "rule_label": None, "context_kind": "user", "bucket_by": None,
                 "version_ceiling": 1.0},
        "ladder": {"steps": [1, 10, 25, 50, 75, 100],
                   "dwell_hours": {"1": 24, "10": 24, "25": 24, "50": 48, "75": 24, "100": 336},
                   "auto_ceiling": 50, "step_window_utc": "04:00-06:00",
                   "step_days": ["Mon", "Tue", "Wed", "Thu"]},
        "cadence": [{"max_pct": 1, "hours": 1}, {"max_pct": 25, "hours": 2},
                    {"max_pct": 75, "hours": 6}, {"max_pct": 100, "hours": 24}],
        "contexts": {"internal": [{"key": "i-1", "attributes": {}}], "internal_targets": ["i-1"],
                     "excluded": [{"key": "x-1", "attributes": {}}],
                     "sample": {"fixed": [{"key": f"s-{i}", "attributes": {}} for i in range(10)]},
                     "sample_size": 200},
        "newrelic": {"accounts": {"main": "0"}, "retention_days": 8},
        "gates": [],
        "hard": {"min_sites": 2, "max_rate_pct": 0.1, "min_rows_for_rate": 1000, "wrong_host_share": 0.5},
        "exclusions": [],
        "flag_off_grant": True, "rollback_lag_measured": False,
        "hold_at_100_days": 14,
    }
    for key, value in overrides.items():
        config[key] = value
    return config


def empty_state():
    return {"schema_version": 1, "plan": None, "calibrated": None, "flag_version": None,
            "flag_weights": None, "steps": [], "checks": [], "uncovered": [], "last_end": None,
            "trips": [], "lease": None, "done": False}


def make_folder(root, config=None, state=None, plan="# plan\n"):
    folder = pathlib.Path(root)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "plan.md").write_text(plan, encoding="utf-8")
    (folder / "config.json").write_text(json.dumps(config or example_config(), indent=2), encoding="utf-8")
    if state is not False:
        (folder / "state.json").write_text(json.dumps(state or empty_state(), indent=2), encoding="utf-8")
    return folder
