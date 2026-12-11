import contextlib
import io
import json
import pathlib
import tempfile
import unittest

import fakes
import ld_state
import rm_common

ENV = "production"


def norm(flag):
    return ld_state.normalise(flag, ENV)


class NormaliseTests(unittest.TestCase):
    def test_normalise_fallthrough_rollout(self):
        state = norm(fakes.flag_json(fallthrough_pct=10, bucket_by="siteId"))
        self.assertEqual(state["version"], 5)
        self.assertTrue(state["on"])
        self.assertEqual(state["variations"], [{"id": "v-true", "value": True},
                                               {"id": "v-false", "value": False}])
        self.assertEqual(state["fallthrough"]["bucket_by"], "siteId")
        weights = ld_state.moving_weights(state, "fallthrough", True)
        self.assertEqual(weights, {"new": 10000, "old": 90000})
        self.assertEqual(ld_state.pct_of(weights), 10.0)

    def test_normalise_rule_rollout_and_unknown_rule(self):
        state = norm(fakes.flag_json(rules=[fakes.rule("r-ios", pct=25, description="iOS 25%")]))
        self.assertEqual(state["rules"][0]["id"], "r-ios")
        self.assertEqual(state["rules"][0]["description"], "iOS 25%")
        self.assertEqual(ld_state.moving_weights(state, {"rule_id": "r-ios"}, True),
                         {"new": 25000, "old": 75000})
        with self.assertRaises(rm_common.UsageError):
            ld_state.moving_weights(state, {"rule_id": "nope"}, True)

    def test_fixed_variation_moving_part(self):
        off = norm(fakes.flag_json(fixed=1))
        self.assertEqual(ld_state.moving_weights(off, "fallthrough", True), {"new": 0, "old": 100000})
        on = norm(fakes.flag_json(fixed=0))
        self.assertEqual(ld_state.moving_weights(on, "fallthrough", True), {"new": 100000, "old": 0})

    def test_off_ladder_weight_reported(self):
        state = norm(fakes.flag_json(fallthrough_pct=37))
        self.assertEqual(ld_state.pct_of(ld_state.moving_weights(state, "fallthrough", True)), 37.0)

    def test_missing_environment_is_usage_error(self):
        with self.assertRaises(rm_common.UsageError):
            ld_state.normalise(fakes.flag_json(env="test"), ENV)

    def test_targets_merge_user_and_context_targets(self):
        flag = fakes.flag_json(targets=[{"variation": 0, "values": ["b", "a"]}])
        flag["environments"][ENV]["contextTargets"] = [
            {"variation": 0, "values": [], "contextKind": "user"},
            {"variation": 1, "values": ["o-1"], "contextKind": "org"}]
        targets = norm(flag)["targets"]
        self.assertIn({"value": True, "values": ["a", "b"], "context_kind": "user"}, targets)
        self.assertIn({"value": False, "values": ["o-1"], "context_kind": "org"}, targets)
        self.assertEqual(len(targets), 2)


class DiffOutsideTests(unittest.TestCase):
    def base(self):
        return fakes.flag_json(rules=[fakes.rule("r-ios", pct=25, description="iOS 25%"),
                                      fakes.rule("r-and", pct=5, description="Android 5%")],
                               targets=[{"variation": 0, "values": ["i-1"]}])

    def test_moving_part_change_is_not_reported(self):
        before, after = self.base(), self.base()
        after["environments"][ENV]["fallthrough"]["rollout"] = fakes.rollout(25)
        after["environments"][ENV]["version"] = 6
        self.assertEqual(ld_state.diff_outside(norm(before), norm(after), "fallthrough",
                                               label_rule=False), [])

    def test_diff_outside_detects_other_rule_and_target_changes(self):
        before, after = self.base(), self.base()
        after["environments"][ENV]["rules"][1]["rollout"] = fakes.rollout(50)
        lines = ld_state.diff_outside(norm(before), norm(after), {"rule_id": "r-ios"}, label_rule=False)
        self.assertEqual(len(lines), 1)
        self.assertIn("r-and", lines[0])
        after = self.base()
        after["environments"][ENV]["targets"][0]["values"].append("new-site")
        lines = ld_state.diff_outside(norm(before), norm(after), "fallthrough", label_rule=False)
        self.assertEqual(len(lines), 1)
        self.assertIn("targets", lines[0])

    def test_diff_outside_reports_on_off_and_removed_rule(self):
        before, after = self.base(), self.base()
        after["environments"][ENV]["on"] = False
        del after["environments"][ENV]["rules"][1]
        lines = ld_state.diff_outside(norm(before), norm(after), "fallthrough", label_rule=False)
        self.assertEqual(len(lines), 2)

    def test_diff_outside_label_rule(self):
        before, after = self.base(), self.base()
        after["environments"][ENV]["rules"][0]["description"] = "iOS 50%"
        mp = {"rule_id": "r-ios"}
        self.assertEqual(ld_state.diff_outside(norm(before), norm(after), mp, label_rule=True), [])
        self.assertEqual(len(ld_state.diff_outside(norm(before), norm(after), mp, label_rule=False)), 1)

    def test_moving_rule_clause_change_is_reported(self):
        before, after = self.base(), self.base()
        after["environments"][ENV]["rules"][0]["clauses"][0]["values"] = ["iOS", "Android"]
        lines = ld_state.diff_outside(norm(before), norm(after), {"rule_id": "r-ios"}, label_rule=True)
        self.assertEqual(len(lines), 1)


class MainTests(unittest.TestCase):
    def test_main_prints_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = pathlib.Path(tmp) / "config.json"
            config.write_text(json.dumps(fakes.example_config()), encoding="utf-8")
            ld = fakes.FakeLd(fakes.flag_json(fallthrough_pct=10))
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = ld_state.main(["--config", str(config)], run=ld, which=lambda n: "ldcli")
        self.assertEqual(code, 0)
        payload = json.loads(out.getvalue())
        self.assertEqual(payload["pct"], 10.0)
        self.assertEqual(payload["state"]["version"], 5)
        self.assertNotIn("--environment", ld.calls[0])
        self.assertEqual(ld.calls[0][1:3], ["flags", "get"])

    def test_main_usage_and_unavailable(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = pathlib.Path(tmp) / "config.json"
            config.write_text(json.dumps(fakes.example_config()), encoding="utf-8")
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(ld_state.main(["--config", str(config)], run=fakes.FakeLd({}),
                                               which=lambda n: None), 66)
                self.assertEqual(ld_state.main(["--config", str(pathlib.Path(tmp) / "x.json")],
                                               run=fakes.FakeLd({}), which=lambda n: "ldcli"), 64)
                ld = fakes.FakeLd({})
                ld.fail = (1, '{"message": "unauthorized"}')
                self.assertEqual(ld_state.main(["--config", str(config)], run=ld,
                                               which=lambda n: "ldcli"), 66)


if __name__ == "__main__":
    unittest.main()
