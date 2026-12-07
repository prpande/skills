import contextlib
import io
import json
import pathlib
import subprocess
import tempfile
import unittest
from unittest import mock

import fakes
import ld_state
import ld_step
import rm_common

ENV = "production"
T = 1_800_000_000_000
OWNER = "owner-1"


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
        state["lease"] = {"owner_name": "session", "owner_id": OWNER, "heartbeat_at": T - 1}
        return state

    def read_state(self, folder):
        return rm_common.read_json(folder / "state.json")

    def step(self, folder, ld, to, version=5, how="go", **kw):
        kw.setdefault("comment", "10% -> 25%, go 7 Dec")
        kw.setdefault("owner_id", OWNER)
        quote = kw.pop("quote", "go")
        return ld_step.step(folder, to, expect_version=version, how=how, quote=quote,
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

        folder = fakes.make_folder(pathlib.Path(self.tmp.name) / "fixed", state=self.state_at(10))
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

        code, result = ld_step.step(folder, 25, expect_version=5, how="go", quote="go", owner_id=OWNER,
                                    comment="c", run=failing, ldcli="ldcli", clock=clock)
        self.assertEqual(code, 1)
        self.assertIn("conflict", result["reason"])
        self.assertEqual(self.read_state(folder)["flag_version"], 5)

    def test_env_override_leaves_state(self):
        folder = self.folder(config=test_env_config(), state=self.state_at(10))
        before = (folder / "state.json").read_bytes()
        flag = fakes.flag_json(env="test", fallthrough_pct=0)
        ld = fakes.FakeLd(flag)
        code, result = self.step(folder, ld, 1, env_override="test")
        self.assertEqual(code, 0, result)
        self.assertEqual(ld.updates[0]["environmentKey"], "test")
        self.assertEqual((folder / "state.json").read_bytes(), before)
        self.assertTrue((folder / "ld-snapshots" / "test-5.json").exists())

    def test_env_override_must_be_a_listed_test_environment(self):
        folder = self.folder(state=self.state_at(10))
        ld = fakes.FakeLd(fakes.flag_json(fallthrough_pct=10))
        with self.assertRaises(rm_common.UsageError):
            self.step(folder, ld, 100, how="auto", decide=allow(100), env_override="staging")
        self.assertEqual(ld.calls, [])

    def test_env_override_refuses_auto_and_off(self):
        folder = self.folder(config=test_env_config(), state=self.state_at(10))
        for how, to in (("auto", 25), ("off", 0)):
            with self.subTest(how=how):
                ld = fakes.FakeLd(fakes.flag_json(env="test", fallthrough_pct=0))
                code, result = self.step(folder, ld, to, how=how, decide=allow(to), env_override="test")
                self.assertEqual(code, 1, result)
                self.assertIn("--how go", result["reason"])
                self.assertEqual(ld.updates, [])

    def test_empty_environment_is_no_override(self):
        folder = self.folder(state=self.state_at(10))
        ld = fakes.FakeLd(fakes.flag_json(fallthrough_pct=10, version=7))
        code, result = self.step(folder, ld, 25, version=7, how="auto", decide=allow(25), env_override="")
        self.assertEqual(code, 1)
        self.assertIn("adopt", result["reason"])
        self.assertEqual(ld.updates, [])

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


class OffAndBucketingTests(StepBase):
    def rule_config(self):
        config = fakes.example_config()
        config["flag"]["moving_part"] = {"rule_id": "r-ios"}
        return config

    def test_off_writes_against_the_version_just_read(self):
        folder = self.folder(state=self.state_at(30, version=7))
        ld = fakes.FakeLd(fakes.flag_json(fallthrough_pct=30, version=7))
        code, result = self.step(folder, ld, 0, version=5, how="off", comment="flag-off")
        self.assertEqual(code, 0, result)
        self.assertEqual(self.read_state(folder)["flag_version"], 8)

    def test_off_after_an_outside_edit_keeps_the_next_go_refused(self):
        folder = self.folder(state=self.state_at(10, version=5))
        ld = fakes.FakeLd(fakes.flag_json(fallthrough_pct=10, version=9))
        code, result = self.step(folder, ld, 0, version=9, how="off", comment="flag-off")
        self.assertEqual(code, 0, result)
        self.assertIn("adopt", result["outside_change"])
        self.assertEqual(self.read_state(folder)["flag_version"], 5)
        code, result = self.step(folder, ld, 10, version=10)
        self.assertEqual(code, 1)
        self.assertIn("adopt", result["reason"])

    def test_go_to_the_live_percentage_writes_nothing(self):
        folder = self.folder(state=self.state_at(10))
        ld = fakes.FakeLd(fakes.flag_json(fallthrough_pct=10))
        code, result = self.step(folder, ld, 10)
        self.assertEqual(code, 0, result)
        self.assertEqual(ld.updates, [])
        self.assertEqual(result["version"], 5)
        state = self.read_state(folder)
        self.assertEqual(state["flag_version"], 5)
        self.assertEqual(state["steps"], self.state_at(10)["steps"])

    def test_live_rollout_bucketing_is_kept(self):
        config = fakes.example_config()
        config["flag"]["bucket_by"] = "siteId"
        folder = self.folder(config=config, state=self.state_at(10))
        ld = fakes.FakeLd(fakes.flag_json(fallthrough_pct=10))
        code, result = self.step(folder, ld, 25)
        self.assertEqual(code, 0, result)
        self.assertNotIn("rolloutBucketBy", ld.updates[0]["instructions"][0])

        folder = fakes.make_folder(pathlib.Path(self.tmp.name) / "live", config=config, state=self.state_at(10))
        ld = fakes.FakeLd(fakes.flag_json(fallthrough_pct=10, bucket_by="accountId"))
        code, result = self.step(folder, ld, 25)
        self.assertEqual(code, 0, result)
        self.assertEqual(ld.updates[0]["instructions"][0]["rolloutBucketBy"], "accountId")

    def test_fixed_variation_takes_the_config_bucketing(self):
        config = fakes.example_config()
        config["flag"]["bucket_by"] = "siteId"
        folder = self.folder(config=config, state=self.state_at(0))
        ld = fakes.FakeLd(fakes.flag_json(fixed=1))
        code, result = self.step(folder, ld, 1)
        self.assertEqual(code, 0, result)
        self.assertEqual(ld.updates[0]["instructions"][0]["rolloutBucketBy"], "siteId")

    def test_changed_bucketing_after_the_write_exits_2(self):
        folder = self.folder(state=self.state_at(10))
        ld = fakes.FakeLd(fakes.flag_json(fallthrough_pct=10))
        ld.mutate_other = lambda env: env["fallthrough"]["rollout"].update(bucketBy="siteId")
        code, result = self.step(folder, ld, 25)
        self.assertEqual(code, 2)
        self.assertTrue(any("bucket-by" in line for line in result["problems"]))
        self.assertEqual(self.read_state(folder)["flag_version"], 5)

    def test_range_guard_refuses_out_of_range_steps(self):
        norm = ld_state.normalise(fakes.flag_json(fallthrough_pct=10), ENV)
        for pct in (150, -1):
            with self.subTest(pct=pct):
                with self.assertRaises(rm_common.UsageError):
                    ld_step.build_instruction(norm, fakes.example_config()["flag"], pct)

    def test_non_boolean_flag_is_refused(self):
        flag = fakes.flag_json(fallthrough_pct=10)
        flag["variations"].append({"_id": "v-maybe", "value": "maybe"})
        norm = ld_state.normalise(flag, ENV)
        with self.assertRaises(rm_common.UsageError):
            ld_step.build_instruction(norm, fakes.example_config()["flag"], 25)

    def test_two_variation_string_flag_is_refused_before_any_write(self):
        flag = fakes.flag_json(fallthrough_pct=10)
        for variation, text in zip(flag["variations"], ("on", "off")):
            variation["value"] = text
        config = fakes.example_config()
        config["flag"]["new_path_variation"] = "on"
        with self.assertRaises(rm_common.UsageError):
            ld_step.build_instruction(ld_state.normalise(flag, ENV), config["flag"], 25)
        folder = self.folder(config=config, state=self.state_at(10))
        ld = fakes.FakeLd(flag)
        with self.assertRaises(rm_common.UsageError):
            self.step(folder, ld, 25)
        self.assertEqual(ld.updates, [])

    def test_off_without_grant_needs_a_quote(self):
        config = fakes.example_config()
        config["flag_off_grant"] = False
        folder = self.folder(config=config, state=self.state_at(30))
        for quote in (None, "", "  "):
            with self.subTest(quote=quote):
                ld = fakes.FakeLd(fakes.flag_json(fallthrough_pct=30))
                code, result = self.step(folder, ld, 0, how="off", comment="flag-off", quote=quote)
                self.assertEqual(code, 1, result)
                self.assertIn("quote", result["reason"])
                self.assertEqual(ld.updates, [])
        ld = fakes.FakeLd(fakes.flag_json(fallthrough_pct=30))
        code, result = self.step(folder, ld, 0, how="off", comment="flag-off", quote="turn it off")
        self.assertEqual(code, 0, result)

    def test_off_with_absent_grant_needs_a_quote(self):
        config = fakes.example_config()
        del config["flag_off_grant"]
        folder = self.folder(config=config, state=self.state_at(30))
        ld = fakes.FakeLd(fakes.flag_json(fallthrough_pct=30))
        code, result = self.step(folder, ld, 0, how="off", comment="flag-off", quote=None)
        self.assertEqual(code, 1, result)
        self.assertEqual(ld.updates, [])

    def test_off_under_the_grant_needs_no_quote(self):
        folder = self.folder(state=self.state_at(30))
        ld = fakes.FakeLd(fakes.flag_json(fallthrough_pct=30))
        code, result = self.step(folder, ld, 0, how="off", comment="flag-off", quote=None)
        self.assertEqual(code, 0, result)

    def test_outside_edits_beside_the_moving_rule_exit_2(self):
        def reorder(env):
            env["rules"].reverse()

        def add_rule(env):
            env["rules"].append(fakes.rule("r-new", pct=5))

        def change_fallthrough(env):
            env["fallthrough"] = {"variation": 0}

        for name, mutate, expected in (("reorder", reorder, "rule order changed"),
                                       ("add", add_rule, "rule r-new added"),
                                       ("fallthrough", change_fallthrough, "fallthrough changed")):
            with self.subTest(name):
                folder = fakes.make_folder(pathlib.Path(self.tmp.name) / name, config=self.rule_config(),
                                           state=self.state_at(10))
                ld = fakes.FakeLd(fakes.flag_json(rules=[fakes.rule("r-ios", pct=10), fakes.rule("r-and", pct=50)]))
                ld.mutate_other = mutate
                code, result = self.step(folder, ld, 25)
                self.assertEqual(code, 2, result)
                self.assertIn(expected, result["problems"])


def test_env_config():
    config = fakes.example_config()
    config["flag"]["test_environments"] = ["test"]
    return config


def arg_data(argv):
    return fakes.arg(argv, "--data")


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

    def test_step_needs_the_lease_owner(self):
        folder = self.folder(state=self.state_at(10))
        before = (folder / "state.json").read_bytes()
        ld = fakes.FakeLd(fakes.flag_json(fallthrough_pct=10))
        for how, kw in (("go", {}), ("auto", {"decide": allow(25)})):
            for owner in (None, "other-session"):
                with self.subTest(how=how, owner=owner):
                    code, result = self.step(folder, ld, 25, how=how, owner_id=owner, **kw)
                    self.assertEqual(code, 1)
                    self.assertIn("lease", result["reason"])
        self.assertEqual(ld.updates, [])
        self.assertEqual((folder / "state.json").read_bytes(), before)

    def test_step_refuses_when_no_lease_is_held(self):
        state = self.state_at(10)
        state["lease"] = None
        folder = self.folder(state=state)
        ld = fakes.FakeLd(fakes.flag_json(fallthrough_pct=10))
        code, result = self.step(folder, ld, 25)
        self.assertEqual(code, 1)
        self.assertIn("lease", result["reason"])
        self.assertEqual(ld.updates, [])

    def test_step_refuses_when_the_lease_moves_during_the_read(self):
        folder = self.folder(state=self.state_at(10))
        ld = fakes.FakeLd(fakes.flag_json(fallthrough_pct=10))
        run = transfer_lease_on_first_get(ld, folder / "state.json")
        code, result = ld_step.step(folder, 25, expect_version=5, how="go", quote="go", comment="c",
                                    owner_id=OWNER, run=run, ldcli="ldcli", clock=clock)
        self.assertEqual(code, 1, result)
        self.assertIn("lease", result["reason"])
        self.assertEqual(ld.updates, [])

    def test_snapshot_failure_before_a_step_is_refused(self):
        folder = self.folder(state=self.state_at(10))
        ld = fakes.FakeLd(fakes.flag_json(fallthrough_pct=10))
        real = rm_common.write_json_atomic

        def failing(path, obj, **kw):
            if pathlib.Path(path).parent.name == "ld-snapshots":
                raise OSError("disk full")
            return real(path, obj, **kw)

        with mock.patch.object(rm_common, "write_json_atomic", failing):
            code, result = self.step(folder, ld, 25)
        self.assertEqual(code, 1, result)
        self.assertEqual(ld.updates, [])

    def test_off_needs_no_lease(self):
        state = self.state_at(10)
        state["lease"] = None
        folder = self.folder(state=state)
        ld = fakes.FakeLd(fakes.flag_json(fallthrough_pct=10))
        code, result = self.step(folder, ld, 0, how="off", comment="flag-off", owner_id=None)
        self.assertEqual(code, 0, result)

    def test_state_lock_is_held_from_the_read_to_the_save(self):
        for how, to, pct in (("go", 25, 10), ("off", 0, 10)):
            with self.subTest(how=how):
                folder = self.folder(state=self.state_at(pct))
                ld = fakes.FakeLd(fakes.flag_json(fallthrough_pct=pct))
                state_path = folder / "state.json"

                def lock_is_held():
                    try:
                        with mock.patch.object(rm_common, "LOCK_TIMEOUT", 0), rm_common.state_lock(state_path):
                            return False
                    except rm_common.Locked:
                        return True

                seen = []

                def run(argv, **kwargs):
                    seen.append(lock_is_held())
                    return ld(argv, **kwargs)

                real = rm_common.write_json_atomic

                def write(path, obj, **kw):
                    if pathlib.Path(path).name == "state.json":
                        seen.append(lock_is_held())
                    return real(path, obj, **kw)

                with mock.patch.object(rm_common, "write_json_atomic", write):
                    code, result = ld_step.step(folder, to, expect_version=5, how=how, quote="go",
                                                comment="c", owner_id=OWNER, run=run, ldcli="ldcli", clock=clock)
                self.assertEqual(code, 0, result)
                self.assertTrue(seen and all(seen), seen)
                self.assertFalse(lock_is_held())

    def test_step_refused_while_another_process_holds_the_state_lock(self):
        folder = self.folder(state=self.state_at(10))
        ld = fakes.FakeLd(fakes.flag_json(fallthrough_pct=10))
        with mock.patch.object(rm_common, "LOCK_TIMEOUT", 0.2), rm_common.state_lock(folder / "state.json"):
            code, result = self.step(folder, ld, 25)
        self.assertEqual(code, 1, result)
        self.assertEqual(ld.updates, [])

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


def transfer_lease_on_first_get(ld, state_path):
    """Wrap the fake CLI so the lease moves to another session while the flag is being read."""
    moved = []

    def run(argv, **kwargs):
        result = ld(argv, **kwargs)
        if argv[1:3] == ["flags", "get"] and not moved:
            moved.append(True)
            state = rm_common.read_json(state_path)
            state["lease"]["owner_id"] = "other-session"
            rm_common.write_json_atomic(state_path, state)
        return result
    return run


def second_get_fails(ld, update_fails):
    """Run the update (it lands) and fail the flags get that follows it."""
    gets = []

    def run(argv, **kwargs):
        if argv[1:3] == ["flags", "get"]:
            gets.append(argv)
            if len(gets) == 2:
                return fakes.done('{"message": "rate limited"}', 1)
        if argv[1:3] == ["flags", "update"] and update_fails:
            ld(argv, **kwargs)
            return fakes.done('{"message": "boom"}', 1)
        return ld(argv, **kwargs)
    return run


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
        code, result = ld_step.step(folder, 25, expect_version=5, how="go", quote="go", comment="c", owner_id=OWNER,
                                    run=self.timing_out(ld, lands=False), ldcli="ldcli", clock=clock)
        self.assertEqual(code, 1, result)
        self.assertEqual(self.read_state(folder)["flag_version"], 5)

    def test_update_timeout_after_write_is_verified(self):
        folder = self.folder(state=self.state_at(10))
        ld = fakes.FakeLd(fakes.flag_json(fallthrough_pct=10))
        code, result = ld_step.step(folder, 25, expect_version=5, how="go", quote="go", comment="c", owner_id=OWNER,
                                    run=self.timing_out(ld, lands=True), ldcli="ldcli", clock=clock)
        self.assertEqual(code, 0, result)
        self.assertEqual(self.read_state(folder)["flag_version"], 6)

    def test_reread_failure_after_update_exits_2(self):
        for update_fails in (False, True):
            with self.subTest(update_fails=update_fails):
                folder = fakes.make_folder(pathlib.Path(self.tmp.name) / f"r{update_fails}",
                                           state=self.state_at(10))
                ld = fakes.FakeLd(fakes.flag_json(fallthrough_pct=10))
                code, result = ld_step.step(folder, 25, expect_version=5, how="go", quote="go", comment="c",
                                            owner_id=OWNER, run=second_get_fails(ld, update_fails), ldcli="ldcli", clock=clock)
                self.assertEqual(code, 2, result)
                self.assertEqual(result["result"], "unknown")
                self.assertEqual(len(ld.updates), 1)
                self.assertEqual(self.read_state(folder)["flag_version"], 5)

    def test_moving_rule_gone_after_the_write_exits_2(self):
        config = fakes.example_config()
        config["flag"]["moving_part"] = {"rule_id": "r-ios"}
        folder = self.folder(config=config, state=self.state_at(10))
        ld = fakes.FakeLd(fakes.flag_json(fallthrough_pct=0, rules=[fakes.rule("r-ios", pct=10)]))
        ld.mutate_other = lambda env: env["rules"].clear()
        code, result = self.step(folder, ld, 25)
        self.assertEqual(code, 2, result)
        self.assertEqual(result["result"], "unknown")
        self.assertEqual(self.read_state(folder)["flag_version"], 5)

    def test_off_at_zero_skips_the_write(self):
        folder = self.folder(state=self.state_at(0))
        ld = fakes.FakeLd(fakes.flag_json(fallthrough_pct=0))
        code, result = self.step(folder, ld, 0, how="off", comment="flag-off")
        self.assertEqual(code, 0, result)
        self.assertEqual(result["result"], "verified")
        self.assertEqual(ld.updates, [])
        state = self.read_state(folder)
        self.assertEqual(state["flag_version"], 5)
        self.assertEqual(state["steps"], self.state_at(0)["steps"])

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


def init_folder(root, config=None):
    state = fakes.empty_state()
    state["lease"] = {"owner_name": "session", "owner_id": OWNER, "heartbeat_at": T - 1}
    return fakes.make_folder(root, config=config, state=state)


def init_call(folder, **kw):
    kw.setdefault("owner_id", OWNER)
    return ld_step.init(folder, **kw)


class InitTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.folder = init_folder(pathlib.Path(self.tmp.name) / "r")

    def test_init_order_and_skip(self):
        ld = fakes.FakeLd(fakes.flag_json(on=False, fixed=0))
        code, result = init_call(self.folder, quote="go init", run=ld, ldcli="ldcli", clock=clock)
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
        folder = init_folder(pathlib.Path(self.tmp.name) / "r2")
        code, _ = init_call(folder, quote="go", run=ld, ldcli="ldcli", clock=clock)
        self.assertEqual(code, 0)
        self.assertEqual([u["instructions"][0]["kind"] for u in ld.updates], ["addTargets"])

    def test_init_stops_when_an_op_changes_more_than_itself(self):
        ld = fakes.FakeLd(fakes.flag_json(on=False, fixed=0, rules=[fakes.rule("r-and", pct=0)]))
        ld.mutate_other = lambda env: env["rules"][0].update(rollout=fakes.rollout(60))
        code, result = init_call(self.folder, quote="go", run=ld, ldcli="ldcli", clock=clock)
        self.assertEqual(code, 2)
        self.assertEqual(len(ld.updates), 1)
        self.assertIsNone(rm_common.read_json(self.folder / "state.json")["flag_version"])

    def test_init_refuses_rollout_in_flight(self):
        ld = fakes.FakeLd(fakes.flag_json(on=True, fallthrough_pct=10))
        code, result = init_call(self.folder, quote="go", run=ld, ldcli="ldcli", clock=clock)
        self.assertEqual(code, 1)
        self.assertIn("adopt", result["reason"])
        self.assertEqual(ld.updates, [])

    def test_init_refuses_when_the_fallthrough_serves_the_new_path(self):
        config = fakes.example_config()
        config["flag"]["moving_part"] = {"rule_id": "r-ios"}
        folder = init_folder(pathlib.Path(self.tmp.name) / "rule", config=config)
        ld = fakes.FakeLd(fakes.flag_json(on=False, fallthrough_pct=100, rules=[fakes.rule("r-ios", pct=0)]))
        code, result = init_call(folder, quote="go", run=ld, ldcli="ldcli", clock=clock)
        self.assertEqual(code, 1)
        self.assertIn("fallthrough", result["reason"])
        self.assertEqual(ld.updates, [])

    def test_init_refuses_an_individual_target_on_the_new_path(self):
        target = {"variation": 0, "values": ["i-1", "c-9"], "contextKind": "user"}
        ld = fakes.FakeLd(fakes.flag_json(on=False, fixed=0, targets=[target]))
        code, result = init_call(self.folder, quote="go", run=ld, ldcli="ldcli", clock=clock)
        self.assertEqual(code, 1, result)
        self.assertIn("c-9", result["reason"])
        self.assertEqual(ld.updates, [])

    def test_init_accepts_internal_targets_already_on_the_new_path(self):
        target = {"variation": 0, "values": ["i-1"], "contextKind": "user"}
        ld = fakes.FakeLd(fakes.flag_json(on=False, fallthrough_pct=0, targets=[target]))
        code, result = init_call(self.folder, quote="go", run=ld, ldcli="ldcli", clock=clock)
        self.assertEqual(code, 0, result)
        self.assertEqual([u["instructions"][0]["kind"] for u in ld.updates], ["turnFlagOn"])

    def test_init_moving_rule_gone_after_a_write_exits_2(self):
        config = fakes.example_config()
        config["flag"]["moving_part"] = {"rule_id": "r-ios"}
        folder = init_folder(pathlib.Path(self.tmp.name) / "gone", config=config)
        ld = fakes.FakeLd(fakes.flag_json(on=False, fallthrough_pct=0, rules=[fakes.rule("r-ios", pct=10)]))
        ld.mutate_other = lambda env: env["rules"].clear()
        code, result = init_call(folder, quote="go", run=ld, ldcli="ldcli", clock=clock)
        self.assertEqual(code, 2, result)
        self.assertEqual(result["result"], "unknown")

    def test_init_refusal_after_a_write_exits_2(self):
        ld = fakes.FakeLd(fakes.flag_json(on=False, fixed=0))

        def rejecting(argv, **kwargs):
            if argv[1:3] == ["flags", "update"] and "addTargets" in arg_data(argv):
                return fakes.done('{"message": "rejected"}', 1)
            return ld(argv, **kwargs)

        code, result = init_call(self.folder, quote="go", run=rejecting, ldcli="ldcli", clock=clock)
        self.assertEqual(code, 2, result)
        self.assertEqual(result["done"], ["moving part to 0%"])
        self.assertIsNone(rm_common.read_json(self.folder / "state.json")["flag_version"])

    def test_init_in_test_environment_resets_a_flag_serving_the_new_path(self):
        folder = init_folder(pathlib.Path(self.tmp.name) / "test-env", config=test_env_config())
        before = (folder / "state.json").read_bytes()
        ld = fakes.FakeLd(fakes.flag_json(env="test", on=True, fixed=0))
        code, result = init_call(folder, quote="go", env_override="test", run=ld, ldcli="ldcli", clock=clock)
        self.assertEqual(code, 0, result)
        self.assertEqual([u["instructions"][0]["kind"] for u in ld.updates],
                         ["updateFallthroughVariationOrRollout", "addTargets"])
        self.assertEqual((folder / "state.json").read_bytes(), before)

    def test_init_requires_quote(self):
        ld = fakes.FakeLd(fakes.flag_json(on=False, fixed=0))
        code, _ = init_call(self.folder, quote="", run=ld, ldcli="ldcli", clock=clock)
        self.assertEqual(code, 1)
        self.assertEqual(ld.calls, [])

    def test_init_refuses_without_the_lease_owner(self):
        before = (self.folder / "state.json").read_bytes()
        for owner in (None, "other-session"):
            with self.subTest(owner=owner):
                ld = fakes.FakeLd(fakes.flag_json(on=False, fixed=0))
                code, result = init_call(self.folder, quote="go", owner_id=owner, run=ld, ldcli="ldcli", clock=clock)
                self.assertEqual(code, 1, result)
                self.assertIn("lease", result["reason"])
                self.assertEqual(ld.updates, [])
        self.assertEqual((self.folder / "state.json").read_bytes(), before)

    def test_init_refuses_when_the_lease_moves_during_the_read(self):
        ld = fakes.FakeLd(fakes.flag_json(on=False, fixed=0))
        run = transfer_lease_on_first_get(ld, self.folder / "state.json")
        code, result = init_call(self.folder, quote="go", run=run, ldcli="ldcli", clock=clock)
        self.assertEqual(code, 1, result)
        self.assertEqual(ld.updates, [])

    def test_init_snapshot_failure_after_a_write_exits_2(self):
        ld = fakes.FakeLd(fakes.flag_json(on=False, fixed=0))
        real = rm_common.write_json_atomic
        snapshots = []

        def failing(path, obj, **kw):
            if pathlib.Path(path).parent.name == "ld-snapshots":
                snapshots.append(path)
                if len(snapshots) == 2:
                    raise OSError("disk full")
            return real(path, obj, **kw)

        with mock.patch.object(rm_common, "write_json_atomic", failing):
            code, result = init_call(self.folder, quote="go", run=ld, ldcli="ldcli", clock=clock)
        self.assertEqual(code, 2, result)
        self.assertEqual(result["done"], ["moving part to 0%"])
        self.assertEqual(len(ld.updates), 1)


class MainTests(unittest.TestCase):
    def test_main_init_runs_the_init_steps(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = init_folder(pathlib.Path(tmp) / "r")
            ld = fakes.FakeLd(fakes.flag_json(on=False, fixed=0))
            out = io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                code = ld_step.main(["init", "--folder", str(folder), "--quote", "go init", "--owner-id", OWNER],
                                    run=ld, which=lambda n: "ldcli", clock=clock)
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(out.getvalue())["result"], "verified")
            self.assertEqual(len(ld.updates), 3)

    def test_main_step_exit_codes(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = fakes.empty_state()
            state["lease"] = {"owner_name": "session", "owner_id": OWNER, "heartbeat_at": T - 1}
            folder = fakes.make_folder(pathlib.Path(tmp) / "r", state=state)
            ld = fakes.FakeLd(fakes.flag_json(fallthrough_pct=10))
            out = io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                code = ld_step.main(["step", "--folder", str(folder), "--to", "25", "--expect-version", "5",
                                     "--comment", "c", "--how", "go", "--quote", "go to 25"],
                                    run=ld, which=lambda n: "ldcli", clock=clock)
                self.assertEqual(code, 1)
                out.seek(0)
                out.truncate()
                code = ld_step.main(["step", "--folder", str(folder), "--to", "25", "--expect-version", "5",
                                     "--comment", "c", "--how", "go", "--quote", "go to 25",
                                     "--owner-id", OWNER],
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
