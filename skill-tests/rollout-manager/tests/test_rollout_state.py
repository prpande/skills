import contextlib
import io
import json
import os
import pathlib
import tempfile
import unittest
from unittest import mock

import fakes
import rm_common
import rollout_state

H = 3_600_000
DAY = 24 * H
T = 1_800_000_000_000


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = pathlib.Path(self.tmp.name)
        self.home = self.root / "home"
        self.env = {"ROLLOUT_MANAGER_HOME": str(self.home)}
        self.folder = fakes.make_folder(self.root / "r", state=False)

    def run_cmd(self, *argv, now=T):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = rollout_state.main([argv[0], "--folder", str(self.folder), *argv[1:]],
                                      now=lambda: now, env=self.env)
        self.err = err.getvalue()
        return code, (json.loads(out.getvalue()) if out.getvalue().strip() else None)

    def state(self):
        return rm_common.read_json(self.folder / "state.json")

    def put_state(self, **changes):
        state = self.state()
        state.update(changes)
        rm_common.write_json_atomic(self.folder / "state.json", state)

    def registry(self):
        return rm_common.read_json(self.home / "active.json")


class InitApproveCalibrateTests(Base):
    def test_init_refuses_existing(self):
        self.assertEqual(self.run_cmd("init")[0], 0)
        self.assertEqual(self.state(), fakes.empty_state())
        self.assertEqual(self.run_cmd("init")[0], 1)

    def test_approve_binds_hashes_and_registers(self):
        self.run_cmd("init")
        code, _ = self.run_cmd("approve", "--quote", "approve the plan")
        self.assertEqual(code, 0)
        plan = self.state()["plan"]
        self.assertEqual(plan["approved_at"], T)
        self.assertEqual(plan["quote"], "approve the plan")
        self.assertEqual(plan["plan_sha"], rm_common.file_sha(self.folder / "plan.md"))
        self.assertEqual(plan["config_sha"], rm_common.file_sha(self.folder / "config.json"))
        self.assertEqual(self.registry()["rollouts"],
                         [{"path": str(self.folder.resolve()), "flag": "enable-x"}])
        self.run_cmd("approve", "--quote", "again")
        self.assertEqual(len(self.registry()["rollouts"]), 1)
        self.assertEqual(self.run_cmd("approve", "--quote", " ")[0], 1)

    def test_calibrate_requires_post_approval_check_and_rebinds(self):
        self.run_cmd("init")
        self.assertEqual(self.run_cmd("calibrate", "--quote", "ok", "--check-end", str(T + H))[0], 1)
        self.run_cmd("approve", "--quote", "go")
        self.run_cmd("record-check", "--start", str(T - H), "--end", str(T + H), "--verdict", "clean",
                     "--report", "checks/a.md")
        self.assertEqual(self.run_cmd("calibrate", "--quote", "ok", "--check-end", str(T + H))[0], 1)
        self.run_cmd("record-check", "--start", str(T + H), "--end", str(T + 2 * H), "--verdict", "clean",
                     "--report", "checks/b.md")
        config = rm_common.read_json(self.folder / "config.json")
        config["gates"] = [{"name": "tuned"}]
        rm_common.write_json_atomic(self.folder / "config.json", config)
        code, _ = self.run_cmd("calibrate", "--quote", "accept", "--check-end", str(T + 2 * H), now=T + 3 * H)
        self.assertEqual(code, 0)
        state = self.state()
        self.assertEqual(state["calibrated"], {"at": T + 3 * H, "quote": "accept", "check_end": T + 2 * H})
        self.assertEqual(state["plan"]["config_sha"], rm_common.file_sha(self.folder / "config.json"))


class WindowTests(Base):
    def setUp(self):
        super().setUp()
        self.run_cmd("init")

    def at_step(self, pct, flip, last_end=None):
        self.put_state(steps=[{"from": None, "to": pct, "version": 5, "at": flip, "how": "go", "quote": "q"}],
                       last_end=last_end)

    def test_windows_split_and_catch_up(self):
        self.at_step(10, T - DAY, last_end=T)
        _, out = self.run_cmd("windows", "--now", str(T + 5 * H))
        self.assertEqual(out["due"], [[T, T + 2 * H, 10], [T + 2 * H, T + 4 * H, 10]])
        _, out = self.run_cmd("windows", "--now", str(T + 4 * H))
        self.assertEqual(len(out["due"]), 2)
        for start, end, _ in out["due"]:
            self.run_cmd("record-check", "--start", str(start), "--end", str(end), "--verdict", "clean",
                         "--report", "r.md")
        _, out = self.run_cmd("windows", "--now", str(T + 5 * H))
        self.assertEqual(out["due"], [])

    def test_windows_start_from_flip_when_never_checked(self):
        self.at_step(1, T)
        _, out = self.run_cmd("windows", "--now", str(T + 2 * H + 1))
        self.assertEqual(out["due"], [[T, T + H, 1], [T + H, T + 2 * H, 1]])

    def test_window_closes_at_flip_and_names_its_step(self):
        flip = T + 90 * 60_000
        self.put_state(steps=[{"from": None, "to": 1, "version": 5, "at": T - DAY, "how": "go", "quote": "q"},
                              {"from": 1, "to": 10, "version": 6, "at": flip, "how": "go", "quote": "q"}],
                       last_end=T)
        _, out = self.run_cmd("windows", "--now", str(T + 6 * H))
        self.assertEqual(out["due"], [[T, T + H, 1], [T + H, flip, 1],
                                      [flip, flip + 2 * H, 10], [flip + 2 * H, flip + 4 * H, 10]])

    def test_windows_past_retention_recorded_uncovered(self):
        self.at_step(50, T - 20 * DAY, last_end=T - 9 * DAY)
        now = T
        _, out = self.run_cmd("windows", "--now", str(now))
        retention_start = now - 8 * DAY
        self.assertTrue(out["due"])
        self.assertTrue(all(start >= retention_start for start, *_ in out["due"]))
        uncovered = self.state()["uncovered"]
        self.assertTrue(uncovered)
        self.assertEqual(uncovered[0]["start"], T - 9 * DAY)
        self.assertEqual(uncovered[0]["why"], "past retention")
        self.assertEqual(self.state()["last_end"], out["due"][0][0])

    def test_gaps_reports_unchecked_interval(self):
        self.at_step(10, T)
        self.run_cmd("record-check", "--start", str(T), "--end", str(T + 2 * H), "--verdict", "clean", "--report", "a")
        self.run_cmd("record-check", "--start", str(T + 4 * H), "--end", str(T + 6 * H), "--verdict", "clean",
                     "--report", "b")
        self.assertEqual(rollout_state.gaps(self.state(), T, T + 6 * H), [[T + 2 * H, T + 4 * H]])
        self.assertEqual(rollout_state.gaps(self.state(), T, T + 2 * H), [])


class RecordCheckTests(Base):
    def setUp(self):
        super().setUp()
        self.run_cmd("init")

    def test_record_check_rules(self):
        args = ["--start", str(T), "--end", str(T + H), "--report", "r.md"]
        self.assertEqual(self.run_cmd("record-check", *args, "--verdict", "trip", "--session-verdict", "clean")[0], 1)
        self.assertEqual(self.run_cmd("record-check", *args, "--verdict", "thin", "--session-verdict", "clean",
                                      "--reason", "looks fine")[0], 1)
        self.assertEqual(self.run_cmd("record-check", *args, "--verdict", "trip")[0], 0)
        trips = rollout_state.open_trips(self.state())
        self.assertEqual(len(trips), 1)
        self.assertEqual(trips[0]["kind"], "trip")
        self.assertEqual(trips[0]["opened_at"], T)
        self.run_cmd("record-check", "--start", str(T - 5 * H), "--end", str(T - 4 * H), "--verdict", "clean",
                     "--report", "old.md")
        self.assertEqual(self.state()["last_end"], T + H)

    def test_session_downgrade_recorded_with_reason(self):
        code, _ = self.run_cmd("record-check", "--start", str(T), "--end", str(T + H), "--report", "r.md",
                               "--verdict", "trip", "--session-verdict", "clean",
                               "--reason", "500s from excluded downstream outage")
        self.assertEqual(code, 0)
        check = self.state()["checks"][0]
        self.assertEqual(check["session_verdict"], "clean")
        trips = rollout_state.open_trips(self.state())
        self.assertEqual([t["kind"] for t in trips], ["trip"])
        self.assertIn("session verdict clean", trips[0]["summary"])

    def test_trip_lifecycle(self):
        self.run_cmd("open-trip", "--kind", "outside-change", "--summary", "v9 written by someone else")
        trip = rollout_state.open_trips(self.state())[0]
        self.assertEqual(self.run_cmd("resolve-trip", "--id", trip["id"], "--resolution", "adopted")[0], 0)
        self.assertEqual(rollout_state.open_trips(self.state()), [])
        self.assertEqual(self.run_cmd("resolve-trip", "--id", trip["id"], "--resolution", "again")[0], 1)
        self.assertEqual(self.run_cmd("resolve-trip", "--id", "nope", "--resolution", "x")[0], 1)

    def test_record_uncovered_advances_last_end(self):
        self.run_cmd("record-uncovered", "--start", str(T), "--end", str(T + H), "--why", "newrelic unavailable")
        state = self.state()
        self.assertEqual(state["uncovered"], [{"start": T, "end": T + H, "why": "newrelic unavailable"}])
        self.assertEqual(state["last_end"], T + H)

    def test_adopt_baseline(self):
        code, _ = self.run_cmd("adopt-baseline", "--version", "12", "--new", "37000", "--at", str(T - DAY),
                               "--quote", "take over")
        self.assertEqual(code, 0)
        state = self.state()
        self.assertEqual(state["flag_version"], 12)
        self.assertEqual(state["flag_weights"], {"new": 37000, "old": 63000})
        self.assertEqual(state["steps"][-1], {"from": None, "to": 37.0, "version": 12, "at": T - DAY,
                                              "how": "adopted", "quote": "take over"})


class LockTests(Base):
    def setUp(self):
        super().setUp()
        self.run_cmd("init")
        self.lock = self.folder / "state.json.lock"

    def test_held_lock_refuses_and_leaves_state(self):
        self.lock.write_text("other", encoding="utf-8")
        before = (self.folder / "state.json").read_bytes()
        with mock.patch.object(rm_common, "LOCK_TIMEOUT", 0.05):
            code, _ = self.run_cmd("open-trip", "--kind", "x", "--summary", "y")
        self.assertEqual(code, 1)
        self.assertIn("locked", self.err)
        self.assertEqual((self.folder / "state.json").read_bytes(), before)
        self.assertTrue(self.lock.exists())

    def test_stale_lock_is_broken(self):
        self.lock.write_text("crashed", encoding="utf-8")
        old = self.lock.stat().st_mtime - rm_common.LOCK_STALE_S - 5
        os.utime(self.lock, (old, old))
        code, _ = self.run_cmd("open-trip", "--kind", "x", "--summary", "y")
        self.assertEqual(code, 0)
        self.assertFalse(self.lock.exists())


class LeaseTests(Base):
    def setUp(self):
        super().setUp()
        self.run_cmd("init")
        self.put_state(steps=[{"from": None, "to": 10, "version": 5, "at": T, "how": "go", "quote": "q"}])

    def claim(self, owner, now, *extra):
        return self.run_cmd("lease", "claim", "--owner-name", f"[S]{owner}", "--owner-id", owner,
                            "--now", str(now), *extra)[0]

    def test_lease_claim_fresh_stale_same_owner(self):
        self.assertEqual(self.claim("a", T), 0)
        self.assertEqual(self.claim("a", T + H), 0)
        self.assertEqual(self.state()["lease"]["heartbeat_at"], T + H)
        self.assertEqual(self.claim("b", T + 2 * H), 1)
        self.assertEqual(self.claim("b", T + 6 * H), 1)
        self.assertEqual(self.claim("b", T + 6 * H, "--go-quote", "take it"), 0)
        self.assertEqual(self.state()["lease"]["owner_id"], "b")
        self.assertEqual(rollout_state.lease_age_ms(self.state(), T + 7 * H), H)

    def test_refresh_and_release_need_owner(self):
        self.claim("a", T)
        self.assertEqual(self.run_cmd("lease", "refresh", "--owner-name", "x", "--owner-id", "b",
                                      "--now", str(T + H))[0], 1)
        self.assertEqual(self.run_cmd("lease", "refresh", "--owner-name", "x", "--owner-id", "a",
                                      "--now", str(T + H))[0], 0)
        self.assertEqual(self.run_cmd("lease", "release", "--owner-name", "x", "--owner-id", "a",
                                      "--now", str(T + H))[0], 0)
        self.assertIsNone(self.state()["lease"])
        self.assertIsNone(rollout_state.lease_age_ms(self.state(), T))


class FinishAndAtomicTests(Base):
    def test_finish_unregisters(self):
        self.run_cmd("init")
        self.run_cmd("approve", "--quote", "go")
        self.run_cmd("lease", "claim", "--owner-name", "x", "--owner-id", "a", "--now", str(T))
        self.assertEqual(self.run_cmd("finish", "--quote", "done")[0], 0)
        state = self.state()
        self.assertTrue(state["done"])
        self.assertIsNone(state["lease"])
        self.assertEqual(self.registry()["rollouts"], [])

    def test_atomic_write_survives_replace_failure(self):
        self.run_cmd("init")
        before = (self.folder / "state.json").read_bytes()
        with mock.patch.object(rm_common.os, "replace", side_effect=PermissionError("locked")), \
                mock.patch.object(rm_common, "REPLACE_SLEEP", 0):
            code, _ = self.run_cmd("open-trip", "--kind", "trip", "--summary", "s")
        self.assertNotEqual(code, 0)
        self.assertEqual((self.folder / "state.json").read_bytes(), before)
        json.loads(before)
        self.assertEqual(sorted(p.name for p in self.folder.iterdir()),
                         ["config.json", "plan.md", "state.json"])

    def test_registry_dir_default(self):
        self.assertEqual(rollout_state.registry_dir({}),
                         pathlib.Path.home() / ".claude" / "rollout-manager")


if __name__ == "__main__":
    unittest.main()
