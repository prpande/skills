import contextlib
import io
import json
import pathlib
import subprocess
import tempfile
import unittest
from unittest import mock

import fakes
import ld_step
import rm_common

ENV = "production"
T = 1_800_000_000_000


def clock():
    return T


class StepBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def folder(self, config=None, state=None):
        return fakes.make_folder(pathlib.Path(self.tmp.name) / "r", config=config, state=state)

    def state_at(self, pct, version=5):
        state = fakes.empty_state()
        state["flag_version"] = version
        state["flag_weights"] = {"new": round(pct * 1000), "old": 100000 - round(pct * 1000)}
        state["steps"] = [{"from": None, "to": pct, "version": version, "at": T - 1, "how": "adopted", "quote": None}]
        return state

    def read_state(self, folder):
        return rm_common.read_json(folder / "state.json")

    def step(self, folder, ld, to, version=5, how="go", **kw):
        kw.setdefault("comment", "10% -> 25%, go 7 Dec")
        return ld_step.step(folder, to, expect_version=version, how=how, quote="go",
                            run=ld, ldcli="ldcli", clock=clock, **kw)


class StepTests(StepBase):
    def test_fallthrough_step_weights_and_state(self):
        folder = self.folder(state=self.state_at(10))
        ld = fakes.FakeLd(fakes.flag_json(fallthrough_pct=10, bucket_by="siteId"))
        code, result = self.step(folder, ld, 25)
        self.assertEqual(code, 0, result)
        instruction = ld.updates[0]["instructions"][0]
        self.assertEqual(instruction["kind"], "updateFallthroughVariationOrRollout")
        self.assertEqual(instruction["rolloutWeights"], {"v-true": 25000, "v-false": 75000})
        self.assertEqual(instruction["rolloutBucketBy"], "siteId")
        self.assertEqual(instruction["rolloutContextKind"], "user")
        self.assertEqual(ld.updates[0]["environmentKey"], ENV)
        self.assertEqual(ld.updates[0]["comment"], "10% -> 25%, go 7 Dec")
        state = self.read_state(folder)
        self.assertEqual(state["flag_version"], 6)
        self.assertEqual(state["flag_weights"], {"new": 25000, "old": 75000})
        self.assertEqual(state["steps"][-1], {"from": 10.0, "to": 25, "version": 6, "at": T,
                                              "how": "go", "quote": "go"})
        snapshot = folder / "ld-snapshots" / "5.json"
        self.assertEqual(rm_common.read_json(snapshot)["environments"][ENV]["version"], 5)

    def test_rule_step_with_label(self):
        config = fakes.example_config()
        config["flag"]["moving_part"] = {"rule_id": "r-ios"}
        config["flag"]["rule_label"] = "iOS {pct}%"
        folder = self.folder(config=config, state=self.state_at(10))
        ld = fakes.FakeLd(fakes.flag_json(rules=[fakes.rule("r-ios", pct=10, description="iOS 10%"),
                                                 fakes.rule("r-and", pct=50)]))
        code, result = self.step(folder, ld, 25)
        self.assertEqual(code, 0, result)
        kinds = [(i["kind"], i.get("ruleId")) for i in ld.updates[0]["instructions"]]
        self.assertEqual(kinds, [("updateRuleVariationOrRollout", "r-ios"),
                                 ("updateRuleDescription", "r-ios")])
        self.assertEqual(ld.updates[0]["instructions"][1]["description"], "iOS 25%")

    def test_refuses_version_mismatch(self):
        folder = self.folder(state=self.state_at(10))
        before = (folder / "state.json").read_bytes()
        ld = fakes.FakeLd(fakes.flag_json(fallthrough_pct=10, version=7))
        code, result = self.step(folder, ld, 25, version=5)
        self.assertEqual(code, 1)
        self.assertIn("version", result["reason"])
        self.assertEqual(ld.updates, [])
        self.assertEqual((folder / "state.json").read_bytes(), before)

    def test_refuses_weight_mismatch(self):
        folder = self.folder(state=self.state_at(10))
        ld = fakes.FakeLd(fakes.flag_json(fallthrough_pct=12))
        code, result = self.step(folder, ld, 25)
        self.assertEqual(code, 1)
        self.assertIn("weights", result["reason"])
        self.assertEqual(ld.updates, [])

    def test_refuses_empty_comment(self):
        folder = self.folder(state=self.state_at(10))
        ld = fakes.FakeLd(fakes.flag_json(fallthrough_pct=10))
        code, _ = self.step(folder, ld, 25, comment="  ")
        self.assertEqual(code, 1)
        self.assertEqual(ld.calls, [])

    def test_refuses_missing_rule_and_fixed_variation(self):
        config = fakes.example_config()
        config["flag"]["moving_part"] = {"rule_id": "gone"}
        folder = self.folder(config=config, state=self.state_at(10))
        ld = fakes.FakeLd(fakes.flag_json(fallthrough_pct=10))
        code, result = self.step(folder, ld, 25)
        self.assertEqual(code, 1)
        self.assertIn("gone", result["reason"])
        self.assertEqual(ld.updates, [])

        folder = fakes.make_folder(pathlib.Path(self.tmp.name) / "fixed")
        ld = fakes.FakeLd(fakes.flag_json(fixed=1))
        code, result = self.step(folder, ld, 25, how="auto", decide=allow(25))
        self.assertEqual(code, 1)
        self.assertIn("fixed", result["reason"])
        self.assertEqual(ld.updates, [])

    def test_other_rule_changed_exits_2(self):
        folder = self.folder(state=self.state_at(10))
        ld = fakes.FakeLd(fakes.flag_json(fallthrough_pct=10, rules=[fakes.rule("r-and", pct=5)]))
        ld.mutate_other = lambda env: env["rules"][0].update(rollout=fakes.rollout(50))
        code, result = self.step(folder, ld, 25)
        self.assertEqual(code, 2)
        self.assertTrue(any("r-and" in line for line in result["problems"]))
        state = self.read_state(folder)
        self.assertEqual(state["flag_version"], 5)
        self.assertEqual(len(state["steps"]), 1)

    def test_concurrent_writer_between_read_and_write_exits_2(self):
        folder = self.folder(state=self.state_at(10))
        ld = fakes.FakeLd(fakes.flag_json(fallthrough_pct=10))

        def other_writer(fake):
            fake.flag["environments"][ENV]["version"] += 1

        ld.before_update = other_writer
        code, result = self.step(folder, ld, 25)
        self.assertEqual(code, 2)
        self.assertTrue(any("version" in line for line in result["problems"]))
        self.assertEqual(self.read_state(folder)["flag_version"], 5)

    def test_update_cli_error_without_write_is_refused(self):
        folder = self.folder(state=self.state_at(10))
        ld = fakes.FakeLd(fakes.flag_json(fallthrough_pct=10))
        real = ld.__call__

        def failing(argv, **kwargs):
            if argv[1:3] == ["flags", "update"]:
                ld.calls.append(list(argv))
                return fakes.done('{"message": "conflict"}', 1)
            return real(argv, **kwargs)

        code, result = ld_step.step(folder, 25, expect_version=5, how="go", quote="go",
                                    comment="c", run=failing, ldcli="ldcli", clock=clock)
        self.assertEqual(code, 1)
        self.assertIn("conflict", result["reason"])
        self.assertEqual(self.read_state(folder)["flag_version"], 5)

    def test_env_override_leaves_state(self):
        folder = self.folder(state=self.state_at(10))
        before = (folder / "state.json").read_bytes()
        flag = fakes.flag_json(env="test", fallthrough_pct=0)
        ld = fakes.FakeLd(flag)
        code, result = self.step(folder, ld, 1, env_override="test")
        self.assertEqual(code, 0, result)
        self.assertEqual(ld.updates[0]["environmentKey"], "test")
        self.assertEqual((folder / "state.json").read_bytes(), before)
        self.assertTrue((folder / "ld-snapshots" / "test-5.json").exists())

    def test_off_works_after_outside_change(self):
        folder = self.folder(state=self.state_at(10))
        ld = fakes.FakeLd(fakes.flag_json(fallthrough_pct=30, version=9))
        code, result = self.step(folder, ld, 0, version=9, how="off", comment="flag-off: hard verdict")
        self.assertEqual(code, 0, result)
        state = self.read_state(folder)
        self.assertEqual(state["flag_weights"], {"new": 0, "old": 100000})
        self.assertEqual(state["steps"][-1]["how"], "off")
        with self.assertRaises(rm_common.UsageError):
            self.step(folder, ld, 10, version=10, how="off")


def allow(next_pct):
    return lambda folder, *, now_ms, live_version: {
        "allowed": True, "next": next_pct, "conditions": []}


def deny(*names):
    return lambda folder, *, now_ms, live_version: {
        "allowed": False, "next": 25, "conditions": [{"name": n, "ok": False} for n in names]}


class AuthorityTests(StepBase):
    def test_auto_needs_policy_allowed(self):
        folder = self.folder(state=self.state_at(10))
        ld = fakes.FakeLd(fakes.flag_json(fallthrough_pct=10))
        code, result = self.step(folder, ld, 25, how="auto", decide=deny("dwell_passed"))
        self.assertEqual(code, 1)
        self.assertIn("dwell_passed", result["reason"])
        self.assertEqual(ld.updates, [])

    def test_auto_only_to_policy_next(self):
        folder = self.folder(state=self.state_at(10))
        ld = fakes.FakeLd(fakes.flag_json(fallthrough_pct=10))
        code, result = self.step(folder, ld, 50, how="auto", decide=allow(25))
        self.assertEqual(code, 1)
        self.assertIn("25", result["reason"])
        self.assertEqual(ld.updates, [])
        code, result = self.step(folder, ld, 25, how="auto", decide=allow(25))
        self.assertEqual(code, 0, result)

    def test_go_needs_quote(self):
        folder = self.folder(state=self.state_at(10))
        ld = fakes.FakeLd(fakes.flag_json(fallthrough_pct=10))
        code, result = ld_step.step(folder, 25, expect_version=5, how="go", quote=" ", comment="c",
                                    run=ld, ldcli="ldcli", clock=clock)
        self.assertEqual(code, 1)
        self.assertIn("quote", result["reason"])
        self.assertEqual(ld.updates, [])

    def test_go_refuses_outside_change_but_off_does_not(self):
        folder = self.folder(state=self.state_at(10, version=5))
        ld = fakes.FakeLd(fakes.flag_json(fallthrough_pct=10, version=7))
        code, result = self.step(folder, ld, 25, version=7)
        self.assertEqual(code, 1)
        self.assertIn("adopt", result["reason"])
        self.assertEqual(ld.updates, [])
        code, result = self.step(folder, ld, 0, version=7, how="off", comment="flag-off")
        self.assertEqual(code, 0, result)

    def test_fixed_variation_go_and_off_convert_auto_refuses(self):
        folder = self.folder(state=self.state_at(0))
        ld = fakes.FakeLd(fakes.flag_json(fixed=1))
        code, result = self.step(folder, ld, 1, how="auto", decide=allow(1))
        self.assertEqual(code, 1)
        self.assertIn("fixed", result["reason"])
        code, result = self.step(folder, ld, 1)
        self.assertEqual(code, 0, result)
        self.assertEqual(ld.updates[0]["instructions"][0]["rolloutWeights"], {"v-true": 1000, "v-false": 99000})

        folder = fakes.make_folder(pathlib.Path(self.tmp.name) / "fixed-on", state=self.state_at(100, version=5))
        ld = fakes.FakeLd(fakes.flag_json(fixed=0))
        code, result = self.step(folder, ld, 0, how="off", comment="flag-off")
        self.assertEqual(code, 0, result)
        self.assertEqual(ld.updates[0]["instructions"][0]["rolloutWeights"], {"v-true": 0, "v-false": 100000})


class WriteFailureTests(StepBase):
    def timing_out(self, ld, *, lands):
        def run(argv, **kwargs):
            if argv[1:3] == ["flags", "update"]:
                if lands:
                    ld(argv, **kwargs)
                raise subprocess.TimeoutExpired(argv, 120)
            return ld(argv, **kwargs)
        return run

    def test_update_timeout_without_write_is_refused(self):
        folder = self.folder(state=self.state_at(10))
        ld = fakes.FakeLd(fakes.flag_json(fallthrough_pct=10))
        code, result = ld_step.step(folder, 25, expect_version=5, how="go", quote="go", comment="c",
                                    run=self.timing_out(ld, lands=False), ldcli="ldcli", clock=clock)
        self.assertEqual(code, 1, result)
        self.assertEqual(self.read_state(folder)["flag_version"], 5)

    def test_update_timeout_after_write_is_verified(self):
        folder = self.folder(state=self.state_at(10))
        ld = fakes.FakeLd(fakes.flag_json(fallthrough_pct=10))
        code, result = ld_step.step(folder, 25, expect_version=5, how="go", quote="go", comment="c",
                                    run=self.timing_out(ld, lands=True), ldcli="ldcli", clock=clock)
        self.assertEqual(code, 0, result)
        self.assertEqual(self.read_state(folder)["flag_version"], 6)

    def test_state_save_failure_after_write_exits_2(self):
        folder = self.folder(state=self.state_at(10))
        ld = fakes.FakeLd(fakes.flag_json(fallthrough_pct=10))
        real = rm_common.write_json_atomic

        def failing(path, obj, **kw):
            if pathlib.Path(path).name == "state.json":
                raise PermissionError("locked by another process")
            return real(path, obj, **kw)

        with mock.patch.object(rm_common, "write_json_atomic", failing):
            code, result = self.step(folder, ld, 25)
        self.assertEqual(code, 2, result)
        self.assertTrue(any("not saved" in p for p in result["problems"]))

    def test_check_recorded_during_write_is_kept(self):
        folder = self.folder(state=self.state_at(10))
        ld = fakes.FakeLd(fakes.flag_json(fallthrough_pct=10))

        def tick_records_a_check(fake):
            state = rm_common.read_json(folder / "state.json")
            state["checks"].append({"start": T - 2, "end": T - 1, "verdict": "clean", "session_verdict": None,
                                    "reason": None, "report": "c.md"})
            rm_common.write_json_atomic(folder / "state.json", state)

        ld.before_update = tick_records_a_check
        code, result = self.step(folder, ld, 25)
        self.assertEqual(code, 0, result)
        state = self.read_state(folder)
        self.assertEqual(len(state["checks"]), 1)
        self.assertEqual(state["steps"][-1]["to"], 25)


class InitTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.folder = fakes.make_folder(pathlib.Path(self.tmp.name) / "r")

    def test_init_order_and_skip(self):
        ld = fakes.FakeLd(fakes.flag_json(on=False, fixed=0))
        code, result = ld_step.init(self.folder, quote="go init", run=ld, ldcli="ldcli", clock=clock)
        self.assertEqual(code, 0, result)
        kinds = [u["instructions"][0]["kind"] for u in ld.updates]
        self.assertEqual(kinds, ["updateFallthroughVariationOrRollout", "addTargets", "turnFlagOn"])
        self.assertEqual(ld.updates[0]["instructions"][0]["rolloutWeights"],
                         {"v-true": 0, "v-false": 100000})
        self.assertEqual(ld.updates[1]["instructions"][0],
                         {"kind": "addTargets", "variationId": "v-true", "values": ["i-1"],
                          "contextKind": "user"})
        state = rm_common.read_json(self.folder / "state.json")
        self.assertEqual(state["flag_version"], 8)
        self.assertEqual(state["flag_weights"], {"new": 0, "old": 100000})
        self.assertEqual(state["steps"], [{"from": None, "to": 0, "version": 8, "at": T,
                                           "how": "init", "quote": "go init"}])

        ld = fakes.FakeLd(fakes.flag_json(on=True, fallthrough_pct=0))
        folder = fakes.make_folder(pathlib.Path(self.tmp.name) / "r2")
        code, _ = ld_step.init(folder, quote="go", run=ld, ldcli="ldcli", clock=clock)
        self.assertEqual(code, 0)
        self.assertEqual([u["instructions"][0]["kind"] for u in ld.updates], ["addTargets"])

    def test_init_stops_when_an_op_changes_more_than_itself(self):
        ld = fakes.FakeLd(fakes.flag_json(on=False, fixed=0, rules=[fakes.rule("r-and", pct=5)]))
        ld.mutate_other = lambda env: env["rules"][0].update(rollout=fakes.rollout(60))
        code, result = ld_step.init(self.folder, quote="go", run=ld, ldcli="ldcli", clock=clock)
        self.assertEqual(code, 2)
        self.assertEqual(len(ld.updates), 1)
        self.assertIsNone(rm_common.read_json(self.folder / "state.json")["flag_version"])

    def test_init_refuses_rollout_in_flight(self):
        ld = fakes.FakeLd(fakes.flag_json(on=True, fallthrough_pct=10))
        code, result = ld_step.init(self.folder, quote="go", run=ld, ldcli="ldcli", clock=clock)
        self.assertEqual(code, 1)
        self.assertIn("adopt", result["reason"])
        self.assertEqual(ld.updates, [])

    def test_init_requires_quote(self):
        ld = fakes.FakeLd(fakes.flag_json(on=False, fixed=0))
        code, _ = ld_step.init(self.folder, quote="", run=ld, ldcli="ldcli", clock=clock)
        self.assertEqual(code, 1)
        self.assertEqual(ld.calls, [])


class MainTests(unittest.TestCase):
    def test_main_step_exit_codes(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = fakes.make_folder(pathlib.Path(tmp) / "r")
            ld = fakes.FakeLd(fakes.flag_json(fallthrough_pct=10))
            out = io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                code = ld_step.main(["step", "--folder", str(folder), "--to", "25", "--expect-version", "5",
                                     "--comment", "c", "--how", "go", "--quote", "go to 25"],
                                    run=ld, which=lambda n: "ldcli", clock=clock)
                self.assertEqual(code, 0)
                self.assertEqual(json.loads(out.getvalue())["version"], 6)
                code = ld_step.main(["step", "--folder", str(folder), "--to", "10", "--expect-version", "6",
                                     "--comment", "c", "--how", "off"],
                                    run=ld, which=lambda n: "ldcli", clock=clock)
                self.assertEqual(code, 64)
                code = ld_step.main(["step", "--folder", str(folder), "--to", "50", "--expect-version", "6",
                                     "--comment", "c", "--how", "auto"],
                                    run=ld, which=lambda n: None, clock=clock)
                self.assertEqual(code, 66)


if __name__ == "__main__":
    unittest.main()
