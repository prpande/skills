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


def lock_is_held(path):
    try:
        with mock.patch.object(rm_common, "LOCK_TIMEOUT", 0), rm_common.state_lock(path):
            return False
    except rm_common.Locked:
        return True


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

    def test_approve_refuses_retention_shorter_than_cadence_plus_baseline_reach(self):
        config = rm_common.read_json(self.folder / "config.json")
        config["gates"] = [{"name": "g", "rule": "max_ratio_vs_baseline",
                            "baseline": {"offset_hours": 168, "query": "q"}}]
        for days, expected in ((8, 1), (9, 0)):
            config["newrelic"]["retention_days"] = days
            rm_common.write_json_atomic(self.folder / "config.json", config)
            if not (self.folder / "state.json").exists():
                self.run_cmd("init")
            self.assertEqual(self.run_cmd("approve", "--quote", "go")[0], expected, days)

    def test_example_config_passes_the_retention_check(self):
        example = pathlib.Path(__file__).resolve().parents[3] / (
            "skills/release-tooling/rollout-manager/references/config.example.json")
        config = rm_common.read_json(example)
        self.assertEqual(rollout_state.retention_shortfall_ms(config), 0)

    def test_calibrate_requires_post_approval_check_and_rebinds(self):
        self.run_cmd("init")
        self.assertEqual(self.run_cmd("calibrate", "--quote", "ok", "--check-end", str(T + H))[0], 1)
        self.run_cmd("approve", "--quote", "go")
        self.run_cmd("record-check", "--start", str(T - H), "--end", str(T), "--verdict", "clean",
                     "--report", "checks/a.md", now=T + H)
        self.assertEqual(self.run_cmd("calibrate", "--quote", "ok", "--check-end", str(T))[0], 1)
        self.run_cmd("record-check", "--start", str(T + H), "--end", str(T + 2 * H), "--verdict", "clean",
                     "--report", "checks/b.md", now=T + 2 * H)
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

    def windows(self, now):
        return self.run_cmd("windows", "--now", str(now), now=now)

    def test_windows_split_and_catch_up(self):
        self.at_step(10, T - DAY, last_end=T)
        _, out = self.windows(T + 5 * H)
        self.assertEqual(out["due"], [[T, T + 2 * H, 10], [T + 2 * H, T + 4 * H, 10]])
        _, out = self.windows(T + 4 * H + rollout_state.SETTLE_MS)
        self.assertEqual(len(out["due"]), 2)
        for start, end, _ in out["due"]:
            self.run_cmd("record-check", "--start", str(start), "--end", str(end), "--verdict", "clean",
                         "--report", "r.md", now=T + 5 * H)
        _, out = self.windows(T + 5 * H)
        self.assertEqual(out["due"], [])

    def test_windows_start_from_flip_when_never_checked(self):
        self.at_step(1, T)
        _, out = self.windows(T + 2 * H + rollout_state.SETTLE_MS)
        self.assertEqual(out["due"], [[T, T + H, 1], [T + H, T + 2 * H, 1]])

    def test_window_waits_for_settle_margin(self):
        self.at_step(10, T - DAY, last_end=T)
        _, out = self.windows(T + 2 * H + rollout_state.SETTLE_MS - 1)
        self.assertEqual(out["due"], [])
        _, out = self.windows(T + 2 * H + rollout_state.SETTLE_MS)
        self.assertEqual(out["due"], [[T, T + 2 * H, 10]])

    def test_next_step_window_skips_to_next_allowed_day_in_local_cron_fields(self):
        config = rm_common.read_json(self.folder / "config.json")
        zone = rollout_state.dt.timezone(rollout_state.dt.timedelta(hours=5, minutes=30))
        nxt = rollout_state.next_step_window(config, T, tz=zone)
        self.assertEqual(nxt, {"start": T + 3 * DAY - 4 * H, "cron": "30 9 18 1 *"})

    def test_next_step_window_is_strictly_after_now(self):
        config = rm_common.read_json(self.folder / "config.json")
        monday_window = T + 3 * DAY - 4 * H
        nxt = rollout_state.next_step_window(config, monday_window, tz=rollout_state.dt.timezone.utc)
        self.assertEqual(nxt["start"], monday_window + DAY)

    def test_windows_prints_next_step_window(self):
        self.at_step(10, T - DAY, last_end=T)
        _, out = self.windows(T)
        self.assertEqual(out["next_step_window"]["start"], T + 3 * DAY - 4 * H)
        self.assertEqual(len(out["next_step_window"]["cron"].split()), 5)

    def test_windows_refuses_now_ahead_of_clock(self):
        self.at_step(10, T - DAY, last_end=T)
        before = self.state()
        code, _ = self.run_cmd("windows", "--now", str(T * 1000), now=T)
        self.assertEqual(code, 1)
        self.assertEqual(self.state(), before)

    def test_baseline_reach_counts_toward_retention(self):
        config = rm_common.read_json(self.folder / "config.json")
        config["gates"] = [{"name": "g", "rule": "max_ratio_vs_baseline",
                            "baseline": {"offset_hours": 168, "query": "q"}}]
        rm_common.write_json_atomic(self.folder / "config.json", config)
        self.at_step(10, T - 20 * DAY, last_end=T - 2 * DAY)
        _, out = self.windows(T)
        self.assertTrue(out["due"])
        self.assertTrue(all(start >= T - DAY for start, *_ in out["due"]))
        uncovered = self.state()["uncovered"]
        self.assertEqual(uncovered[0]["start"], T - 2 * DAY)
        self.assertEqual(uncovered[0]["why"], "past retention")

    def test_window_closes_at_flip_and_names_its_step(self):
        flip = T + 90 * 60_000
        self.put_state(steps=[{"from": None, "to": 1, "version": 5, "at": T - DAY, "how": "go", "quote": "q"},
                              {"from": 1, "to": 10, "version": 6, "at": flip, "how": "go", "quote": "q"}],
                       last_end=T)
        _, out = self.windows(T + 6 * H)
        self.assertEqual(out["due"], [[T, T + H, 1], [T + H, flip, 1],
                                      [flip, flip + 2 * H, 10], [flip + 2 * H, flip + 4 * H, 10]])

    def test_windows_past_retention_recorded_uncovered(self):
        self.at_step(50, T - 20 * DAY, last_end=T - 9 * DAY)
        now = T
        _, out = self.windows(now)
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
        self.run_cmd("record-check", "--start", str(T), "--end", str(T + 2 * H), "--verdict", "clean", "--report", "a",
                     now=T + 6 * H)
        self.run_cmd("record-check", "--start", str(T + 4 * H), "--end", str(T + 6 * H), "--verdict", "clean",
                     "--report", "b", now=T + 6 * H)
        self.assertEqual(rollout_state.gaps(self.state(), T, T + 6 * H), [[T + 2 * H, T + 4 * H]])
        self.assertEqual(rollout_state.gaps(self.state(), T, T + 2 * H), [])


class RecordCheckTests(Base):
    def setUp(self):
        super().setUp()
        self.run_cmd("init")

    def test_record_check_rules(self):
        args = ["--start", str(T), "--end", str(T + H), "--report", "r.md"]
        now = T + H
        self.assertEqual(self.run_cmd("record-check", *args, "--verdict", "trip", "--session-verdict", "clean",
                                      now=now)[0], 1)
        self.assertEqual(self.run_cmd("record-check", *args, "--verdict", "thin", "--session-verdict", "clean",
                                      "--reason", "looks fine", now=now)[0], 1)
        self.assertEqual(self.run_cmd("record-check", *args, "--verdict", "trip", now=now)[0], 0)
        trips = rollout_state.open_trips(self.state())
        self.assertEqual(len(trips), 1)
        self.assertEqual(trips[0]["kind"], "trip")
        self.assertEqual(trips[0]["opened_at"], now)
        self.run_cmd("record-check", "--start", str(T - 5 * H), "--end", str(T - 4 * H), "--verdict", "clean",
                     "--report", "old.md", now=now)
        self.assertEqual(self.state()["last_end"], T + H)

    def test_record_refuses_inverted_or_future_span(self):
        before = self.state()
        for start, end in ((T + H, T), (T, T), (T, T + H + 1), (T, T * 1000)):
            check = self.run_cmd("record-check", "--start", str(start), "--end", str(end), "--verdict", "clean",
                                 "--report", "r.md", now=T + H)
            uncovered = self.run_cmd("record-uncovered", "--start", str(start), "--end", str(end),
                                     "--why", "gap", now=T + H)
            self.assertEqual((check[0], uncovered[0]), (1, 1))
        self.assertEqual(self.state(), before)

    def test_record_refuses_merged_or_cross_flip_span_and_allows_exact_recheck(self):
        flip = T + H
        self.put_state(steps=[{"from": None, "to": 10, "version": 5, "at": T - DAY, "how": "go", "quote": "q"},
                              {"from": 10, "to": 50, "version": 6, "at": flip, "how": "go", "quote": "q"}])
        before = self.state()
        for start, end in ((T - 4 * H, T - H), (T - 2 * H, T + 2 * H), (T + H, T + 8 * H)):
            code, _ = self.run_cmd("record-check", "--start", str(start), "--end", str(end), "--verdict", "clean",
                                   "--report", "r.md", now=T + 12 * H)
            self.assertEqual(code, 1, (start, end))
        self.assertEqual(self.state()["checks"], before["checks"])
        for start, end in ((T - H, flip), (flip, flip + 6 * H)):
            code, _ = self.run_cmd("record-check", "--start", str(start), "--end", str(end), "--verdict", "clean",
                                   "--report", "r.md", now=T + 12 * H)
            self.assertEqual(code, 0, (start, end))
        code, _ = self.run_cmd("record-check", "--start", str(T - H), "--end", str(flip), "--verdict", "clean",
                               "--report", "again.md", now=T + 12 * H)
        self.assertEqual(code, 0)

    def test_session_downgrade_recorded_with_reason(self):
        code, _ = self.run_cmd("record-check", "--start", str(T), "--end", str(T + H), "--report", "r.md",
                               "--verdict", "trip", "--session-verdict", "clean",
                               "--reason", "500s from excluded downstream outage", now=T + H)
        self.assertEqual(code, 0)
        check = self.state()["checks"][0]
        self.assertEqual(check["session_verdict"], "clean")
        trips = rollout_state.open_trips(self.state())
        self.assertEqual([t["kind"] for t in trips], ["trip"])
        self.assertIn("session verdict clean", trips[0]["summary"])

    def test_session_only_trip_or_hard_opens_a_trip(self):
        for i, verdict in enumerate(("trip", "hard")):
            start = T + i * H
            code, _ = self.run_cmd("record-check", "--start", str(start), "--end", str(start + H),
                                   "--report", "r.md", "--verdict", "clean", "--session-verdict", verdict,
                                   "--reason", "saw it", now=T + 2 * H)
            self.assertEqual(code, 0)
        self.assertEqual([t["kind"] for t in rollout_state.open_trips(self.state())], ["trip", "hard"])

    def test_trip_lifecycle(self):
        self.run_cmd("open-trip", "--kind", "outside-change", "--summary", "v9 written by someone else")
        trip = rollout_state.open_trips(self.state())[0]
        self.assertEqual(self.run_cmd("resolve-trip", "--id", trip["id"], "--resolution", "adopted")[0], 0)
        self.assertEqual(rollout_state.open_trips(self.state()), [])
        self.assertEqual(self.run_cmd("resolve-trip", "--id", trip["id"], "--resolution", "again")[0], 1)
        self.assertEqual(self.run_cmd("resolve-trip", "--id", "nope", "--resolution", "x")[0], 1)

    def test_record_uncovered_advances_last_end(self):
        self.run_cmd("record-uncovered", "--start", str(T), "--end", str(T + H), "--why", "newrelic unavailable",
                     now=T + H)
        state = self.state()
        self.assertEqual(state["uncovered"], [{"start": T, "end": T + H, "why": "newrelic unavailable"}])
        self.assertEqual(state["last_end"], T + H)

    def test_adopt_baseline_clears_calibration(self):
        self.put_state(calibrated={"at": T, "quote": "ok", "check_end": T})
        self.run_cmd("adopt-baseline", "--version", "12", "--new", "37000", "--at", str(T - DAY))
        self.assertIsNone(self.state()["calibrated"])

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
        before = (self.folder / "state.json").read_bytes()
        with mock.patch.object(rm_common, "LOCK_TIMEOUT", 0.05), \
                rm_common.state_lock(self.folder / "state.json"):
            code, _ = self.run_cmd("open-trip", "--kind", "x", "--summary", "y")
        self.assertEqual(code, 1)
        self.assertIn("locked", self.err)
        self.assertEqual((self.folder / "state.json").read_bytes(), before)

    def test_leftover_lock_file_from_a_dead_holder_does_not_block(self):
        self.lock.write_text("crashed", encoding="utf-8")
        old = self.lock.stat().st_mtime - 86400
        os.utime(self.lock, (old, old))
        code, _ = self.run_cmd("open-trip", "--kind", "x", "--summary", "y")
        self.assertEqual(code, 0)
        self.assertFalse(lock_is_held(self.folder / "state.json"))


class LeaseTests(Base):
    def setUp(self):
        super().setUp()
        self.run_cmd("init")
        self.put_state(steps=[{"from": None, "to": 10, "version": 5, "at": T, "how": "go", "quote": "q"}])

    def claim(self, owner, now, *extra):
        return self.run_cmd("lease", "claim", "--owner-name", f"[S]{owner}", "--owner-id", owner,
                            "--now", str(now), *extra, now=now)[0]

    def test_lease_claim_fresh_stale_same_owner(self):
        self.assertEqual(self.claim("a", T), 0)
        self.assertEqual(self.claim("a", T + H), 0)
        self.assertEqual(self.state()["lease"]["heartbeat_at"], T + H)
        self.assertEqual(self.claim("b", T + 2 * H), 1)
        self.assertEqual(self.claim("b", T + 6 * H), 1)
        self.assertEqual(self.claim("b", T + 6 * H, "--go-quote", "take it"), 0)
        self.assertEqual(self.state()["lease"]["owner_id"], "b")
        self.assertEqual(rollout_state.lease_age_ms(self.state(), T + 7 * H), H)

    def test_lease_refuses_now_ahead_of_clock(self):
        self.claim("a", T)
        before = self.state()
        for action in ("claim", "refresh", "release"):
            code, _ = self.run_cmd("lease", action, "--owner-name", "x", "--owner-id", "a",
                                   "--now", str(T + DAY), now=T + H)
            self.assertEqual(code, 1, action)
        self.assertEqual(self.state(), before)

    def test_refresh_and_release_need_owner(self):
        self.claim("a", T)
        self.assertEqual(self.run_cmd("lease", "refresh", "--owner-name", "x", "--owner-id", "b",
                                      "--now", str(T + H), now=T + H)[0], 1)
        self.assertEqual(self.run_cmd("lease", "refresh", "--owner-name", "x", "--owner-id", "a",
                                      "--now", str(T + H), now=T + H)[0], 0)
        self.assertEqual(self.run_cmd("lease", "release", "--owner-name", "x", "--owner-id", "a",
                                      "--now", str(T + H), now=T + H)[0], 0)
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
        self.assertEqual(sorted(p.name for p in self.folder.iterdir() if p.name != "state.json.lock"),
                         ["config.json", "plan.md", "state.json"])

    def test_registry_dir_env_override_wins_and_fallback_is_under_claude(self):
        self.assertEqual(rollout_state.registry_dir({"ROLLOUT_MANAGER_HOME": str(self.home)}), self.home)
        self.assertEqual(rollout_state.registry_dir({}).parts[-2:], (".claude", "rollout-manager"))

    def test_registry_written_after_state_save_and_under_lock(self):
        self.run_cmd("init")
        real = rm_common.write_json_atomic
        seen = {}

        def spy(path, obj, **kwargs):
            if pathlib.Path(path).name == "active.json":
                seen["plan"] = self.state()["plan"]
                seen["locked"] = lock_is_held(self.home / "active.json")
            return real(path, obj, **kwargs)

        with mock.patch.object(rm_common, "write_json_atomic", side_effect=spy):
            self.assertEqual(self.run_cmd("approve", "--quote", "go")[0], 0)
        self.assertIsNotNone(seen["plan"])
        self.assertTrue(seen["locked"])
        self.assertFalse(lock_is_held(self.home / "active.json"))

    def test_held_registry_lock_refuses_registration(self):
        self.run_cmd("init")
        self.home.mkdir(parents=True)
        with mock.patch.object(rm_common, "LOCK_TIMEOUT", 0.05), \
                rm_common.state_lock(self.home / "active.json"):
            code, _ = self.run_cmd("approve", "--quote", "go")
        self.assertEqual(code, 1)
        self.assertFalse((self.home / "active.json").exists())


if __name__ == "__main__":
    unittest.main()
