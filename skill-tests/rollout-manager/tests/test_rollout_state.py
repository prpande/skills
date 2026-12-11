import contextlib
import io
import json
import os
import pathlib
import tempfile
import unittest
from unittest import mock

import fakes
import nr_gate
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

    def test_short_window_is_recorded_and_never_clean(self):
        args = ["--start", str(T), "--end", str(T + H), "--report", "r.md"]
        self.assertEqual(self.run_cmd("record-check", *args, "--verdict", "short", "--session-verdict", "clean",
                                      "--reason", "looks fine", now=T + H)[0], 1)
        self.assertEqual(self.run_cmd("record-check", *args, "--verdict", "short", now=T + H)[0], 0)
        self.assertEqual(self.state()["checks"][0]["verdict"], "short")
        self.assertEqual(rollout_state.open_trips(self.state()), [])

    def test_session_short_over_script_thin_is_refused_but_other_downgrades_stand(self):
        args = ["--start", str(T), "--end", str(T + H), "--report", "r.md"]
        self.assertEqual(self.run_cmd("record-check", *args, "--verdict", "thin", "--session-verdict", "short",
                                      "--reason", "no rows", now=T + H)[0], 1)
        self.assertEqual(self.state()["checks"], [])
        self.assertEqual(self.run_cmd("record-check", *args, "--verdict", "short", "--session-verdict", "thin",
                                      "--reason", "too few sites", now=T + H)[0], 0)
        self.assertEqual(self.run_cmd("record-check", *args, "--verdict", "thin", "--session-verdict", "trip",
                                      "--reason", "saw errors", now=T + H)[0], 0)
        self.assertEqual([t["kind"] for t in rollout_state.open_trips(self.state())], ["trip"])

    def test_empty_window_is_recorded_and_never_clean_or_short(self):
        args = ["--start", str(T), "--end", str(T + H), "--report", "r.md", "--verdict", "empty"]
        for session in ("clean", "short"):
            self.assertEqual(self.run_cmd("record-check", *args, "--session-verdict", session,
                                          "--reason", "quiet hour", now=T + H)[0], 1)
        self.assertEqual(self.state()["checks"], [])
        self.assertEqual(self.run_cmd("record-check", *args, now=T + H)[0], 0)
        self.assertEqual(self.state()["checks"][0]["verdict"], "empty")

    def test_thin_window_is_never_overridden_to_empty(self):
        args = ["--start", str(T), "--end", str(T + H), "--report", "r.md", "--verdict", "thin",
                "--session-verdict", "empty", "--reason", "no rows"]
        self.assertEqual(self.run_cmd("record-check", *args, now=T + H)[0], 1)
        self.assertEqual(self.state()["checks"], [])

    def pooled(self, start, end, verdict="clean", now=None):
        return self.run_cmd("record-pooled", "--start", str(start), "--end", str(end), "--verdict", verdict,
                            "--report", "pooled.md", now=now or end)

    def test_record_pooled_spans_the_step_without_touching_checks(self):
        flip = T - DAY
        self.put_state(steps=[{"from": None, "to": 1, "version": 5, "at": flip, "how": "go", "quote": "q"}])
        code, out = self.pooled(flip, T)
        self.assertEqual(code, 0, self.err)
        state = self.state()
        self.assertEqual(state["pooled"], [{"start": flip, "end": T, "verdict": "clean", "report": "pooled.md",
                                            "recorded_at": T}])
        self.assertEqual(state["checks"], [])
        self.assertIsNone(state["last_end"])
        self.assertEqual(out["recorded"]["verdict"], "clean")

    def test_record_pooled_refusals(self):
        flip = T - DAY
        self.put_state(steps=[{"from": None, "to": 1, "version": 5, "at": flip, "how": "go", "quote": "q"}])
        before = self.state()
        for start, end, verdict in ((flip - H, T, "clean"), (flip, flip, "clean"), (flip, T, "fine")):
            with self.subTest(start=start, end=end, verdict=verdict):
                self.assertNotEqual(self.pooled(start, end, verdict)[0], 0)
        self.assertNotEqual(self.pooled(flip, T + H, now=T)[0], 0)
        self.assertEqual(self.state(), before)

    def test_record_pooled_refused_before_any_step(self):
        self.assertEqual(self.pooled(T - H, T)[0], 1)

    def test_pooled_trip_or_hard_opens_a_trip(self):
        flip = T - DAY
        self.put_state(steps=[{"from": None, "to": 1, "version": 5, "at": flip, "how": "go", "quote": "q"}])
        self.assertEqual(self.pooled(flip, T - H, "trip")[0], 0)
        trips = rollout_state.open_trips(self.state())
        self.assertEqual([t["kind"] for t in trips], ["trip"])
        self.assertIn("pooled check", trips[0]["summary"])
        self.assertEqual(trips[0]["source"], "pooled")
        self.run_cmd("resolve-trip", "--id", trips[0]["id"], "--resolution", "looked", now=T - H)
        self.assertEqual(self.pooled(flip, T, "hard")[0], 0)
        self.assertEqual([t["kind"] for t in rollout_state.open_trips(self.state())], ["hard"])

    def test_pooled_check_opens_a_trip_only_when_it_is_worse_than_any_pooled_trip_this_step(self):
        flip = T - DAY
        self.put_state(steps=[{"from": None, "to": 1, "version": 5, "at": flip, "how": "go", "quote": "q"}])
        self.assertEqual(self.pooled(flip, T - 4 * H, "trip")[0], 0)
        self.assertEqual(self.pooled(flip, T - 3 * H, "trip")[0], 0)
        first = rollout_state.open_trips(self.state())[0]["id"]
        self.run_cmd("resolve-trip", "--id", first, "--resolution", "looked", now=T - 3 * H)
        self.assertEqual(self.pooled(flip, T - 2 * H, "trip")[0], 0)
        self.assertEqual(self.pooled(flip, T - H, "hard")[0], 0)
        self.assertEqual(self.pooled(flip, T, "hard")[0], 0)
        state = self.state()
        self.assertEqual([t["kind"] for t in state["trips"]], ["trip", "hard"])
        self.assertEqual(len(state["pooled"]), 5)

    def test_other_open_trip_does_not_suppress_a_pooled_trip(self):
        flip = T - DAY
        self.put_state(steps=[{"from": None, "to": 1, "version": 5, "at": flip, "how": "go", "quote": "q"}])
        self.run_cmd("open-trip", "--kind", "outside-change", "--summary", "someone else wrote it")
        self.assertEqual(self.pooled(flip, T, "trip")[0], 0)
        self.assertEqual([t.get("source") for t in self.state()["trips"]], [None, "pooled"])

    def test_pooled_check_must_end_after_the_newest_for_this_step(self):
        flip = T - DAY
        self.put_state(steps=[{"from": None, "to": 1, "version": 5, "at": flip, "how": "go", "quote": "q"}])
        self.assertEqual(self.pooled(flip, T - H)[0], 0)
        before = self.state()
        for end in (T - H, T - 2 * H):
            self.assertEqual(self.pooled(flip, end, "trip")[0], 1, end)
        self.assertEqual(self.state(), before)
        self.assertEqual(self.pooled(flip, T)[0], 0)

    def test_pooled_check_from_an_earlier_step_does_not_block_this_step(self):
        flip = T - DAY
        self.put_state(steps=[{"from": None, "to": 1, "version": 5, "at": flip - 2 * DAY, "how": "go", "quote": "q"}])
        self.assertEqual(self.pooled(flip - 2 * DAY, T - H)[0], 0)
        self.put_state(steps=[{"from": None, "to": 1, "version": 5, "at": flip - 2 * DAY, "how": "go", "quote": "q"},
                              {"from": 1, "to": 10, "version": 6, "at": flip, "how": "go", "quote": "q"}])
        self.assertEqual(self.pooled(flip, T - 2 * H)[0], 0)

    def test_pooled_start_on_a_non_adopted_step_must_be_the_flip(self):
        flip = T - DAY
        self.put_state(steps=[{"from": None, "to": 1, "version": 5, "at": flip, "how": "go", "quote": "q"}])
        before = self.state()
        self.assertEqual(self.pooled(flip + 1, T)[0], 1)
        self.assertEqual(self.state(), before)
        self.assertEqual(self.pooled(flip, T)[0], 0)

    def test_pooled_start_on_an_adopted_step_may_be_up_to_plan_approval(self):
        flip, approved = T - 20 * DAY, T - DAY
        self.put_state(steps=[{"from": None, "to": 10, "version": 5, "at": flip, "how": "adopted", "quote": "q"}],
                       plan={"approved_at": approved, "quote": "go", "plan_sha": "x", "config_sha": "y"})
        before = self.state()
        self.assertEqual(self.pooled(approved + 1, T)[0], 1)
        self.assertEqual(self.state(), before)
        self.assertEqual(self.pooled(approved, T)[0], 0, self.err)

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

EXAMPLE = pathlib.Path(__file__).resolve().parents[3] / (
    "skills/release-tooling/rollout-manager/references/config.example.json")


class ValidateConfigTests(Base):
    def setUp(self):
        super().setUp()
        self.config = rm_common.read_json(EXAMPLE)

    def validate(self, *flags, mutate=None):
        if mutate:
            mutate(self.config)
        rm_common.write_json_atomic(self.folder / "config.json", self.config)
        return self.run_cmd("validate-config", *flags)

    def paths(self, *flags, mutate=None):
        code, problems = self.validate(*flags, mutate=mutate)
        self.assertEqual(code, 0 if not problems else 64, problems)
        return [p["path"] for p in problems]

    FILLS = {"<app-name>": "orders-api", "<new-path-host-a>": "host-a.internal", "<new-path-host-b>": "host-b.internal",
             "<internal-site-key>": "site-1", "<excluded-site-key>": "site-2", "<flag-key>": "orders-flag",
             "<downstream-api>": "ledger", "<our-caller-name>": "orders-api", "<downstream-app-name>": "ledger-api"}

    def fill_placeholders(self, config):
        config["flag"]["project"] = "orders"
        config["newrelic"]["accounts"] = {"main": "1234567"}

        def fill(node):
            if isinstance(node, dict):
                return {k: fill(v) for k, v in node.items()}
            if isinstance(node, list):
                return [fill(v) for v in node]
            if isinstance(node, str):
                for marker, value in self.FILLS.items():
                    node = node.replace(marker, value)
            return node
        config.update(fill(dict(config)))

    def test_example_passes_when_placeholders_are_allowed(self):
        code, problems = self.validate("--allow-placeholders")
        self.assertEqual((code, problems), (0, []))

    def test_example_placeholders_are_reported_by_default(self):
        paths = self.paths()
        for path in ("flag.project", "flag.key", "newrelic.accounts.main", "contexts.internal[0].key",
                     "contexts.internal_targets[0]", "contexts.excluded[0].key", "contexts.sample.nrql",
                     "gates[0].source.query", "gates[1].source.query", "gates[2].baseline.query"):
            self.assertIn(path, paths)

    def test_nrql_comparisons_are_not_placeholders(self):
        def mutate(config):
            self.fill_placeholders(config)
            config["gates"][0]["source"]["query"] = config["gates"][0]["source"]["query"].replace(
                "newPath IS TRUE", "duration <= 5 AND httpResponseCode >= 500 AND a<5 AND b>3 AND c<d AND e>f")
        self.assertEqual(self.paths(mutate=mutate), [])

    def test_filled_example_passes_without_the_flag(self):
        self.assertEqual(self.paths(mutate=self.fill_placeholders), [])

    def test_angle_bracket_and_replace_markers_are_placeholders(self):
        def mutate(config):
            self.fill_placeholders(config)
            config["flag"]["key"] = "<flag-key>"
            config["contexts"]["internal"][0]["key"] = "REPLACE_ME"
        self.assertEqual(sorted(self.paths(mutate=mutate)), ["contexts.internal[0].key", "flag.key"])

    def test_needs_no_state_file(self):
        self.assertFalse((self.folder / "state.json").exists())
        self.assertEqual(self.validate("--allow-placeholders")[0], 0)
        self.assertFalse((self.folder / "state.json").exists())

    def test_missing_or_broken_file_is_a_problem(self):
        (self.folder / "config.json").unlink()
        code, problems = self.run_cmd("validate-config")
        self.assertEqual((code, [p["path"] for p in problems]), (64, ["config.json"]))
        (self.folder / "config.json").write_text("{nope", encoding="utf-8")
        code, problems = self.run_cmd("validate-config")
        self.assertEqual((code, [p["path"] for p in problems]), (64, ["config.json"]))

    def test_schema_version_is_checked(self):
        for value in (None, 2, "1"):
            self.config["schema_version"] = value
            self.assertEqual(self.paths("--allow-placeholders"), ["schema_version"], value)
        del self.config["schema_version"]
        self.assertEqual(self.paths("--allow-placeholders"), ["schema_version"])

    def test_each_missing_section_is_reported(self):
        for key in ("flag", "ladder", "cadence", "contexts", "newrelic", "gates", "hard"):
            config = rm_common.read_json(EXAMPLE)
            del config[key]
            rm_common.write_json_atomic(self.folder / "config.json", config)
            code, problems = self.run_cmd("validate-config", "--allow-placeholders")
            self.assertEqual(code, 64, key)
            self.assertIn(key, [p["path"] for p in problems], key)

    def test_section_problems(self):
        cases = {
            "flag.key": lambda c: c["flag"].pop("key"),
            "flag.kind": lambda c: c["flag"].update(kind="web"),
            "flag.moving_part": lambda c: c["flag"].update(moving_part="rule"),
            "flag.context_kind": lambda c: c["flag"].update(context_kind=""),
            "flag.version_ceiling": lambda c: c["flag"].update(version_ceiling=1.5),
            "flag.test_environments": lambda c: c["flag"].update(test_environments="test"),
            "ladder.steps": lambda c: c["ladder"].update(steps=[10, 1, 100]),
            "ladder.dwell_hours.10": lambda c: c["ladder"]["dwell_hours"].update({"10": 0}),
            "ladder.dwell_hours.abc": lambda c: c["ladder"]["dwell_hours"].update({"abc": 24}),
            "ladder.dwell_hours.37.0": lambda c: c["ladder"]["dwell_hours"].update({"37.0": 24}),
            "cadence[1].max_pct": lambda c: c["cadence"][1].update(max_pct=1),
            "contexts.sample_size": lambda c: c["contexts"].update(sample_size=True),
            "contexts.min_call_interval_seconds": lambda c: c["contexts"].update(min_call_interval_seconds=-1),
            "contexts.segment_attributes": lambda c: c["contexts"].update(segment_attributes="plan"),
            "ladder.auto_ceiling": lambda c: c["ladder"].update(auto_ceiling="50"),
            "ladder.step_window_utc": lambda c: c["ladder"].update(step_window_utc="5-6"),
            "ladder.step_days": lambda c: c["ladder"].update(step_days=["Monday"]),
            "cadence": lambda c: c.update(cadence=[{"max_pct": 25, "hours": 2}]),
            "cadence[0].hours": lambda c: c["cadence"][0].update(hours=0),
            "contexts.internal[0].key": lambda c: c["contexts"]["internal"][0].pop("key"),
            "contexts.internal_targets": lambda c: c["contexts"].update(internal_targets="a"),
            "contexts.sample": lambda c: c["contexts"].update(sample={}),
            "contexts.sample.key_field": lambda c: c["contexts"]["sample"].pop("key_field"),
            "contexts.sample.account": lambda c: c["contexts"]["sample"].update(account="nope"),
            "contexts.sample.nrql": lambda c: c["contexts"]["sample"].update(nrql="SELECT 1 FROM Transaction"),
            "newrelic.accounts": lambda c: c["newrelic"].update(accounts={}),
            "newrelic.accounts.main": lambda c: c["newrelic"]["accounts"].update(main="acct"),
            "newrelic.retention_days": lambda c: c["newrelic"].update(retention_days=0),
            "hard.wrong_host_share": lambda c: c["hard"].pop("wrong_host_share"),
            "hard.min_sites": lambda c: c["hard"].update(min_sites=0),
            "hard.max_rate_pct": lambda c: c["hard"].update(max_rate_pct="0.1"),
            "hard.min_rows_for_rate": lambda c: c["hard"].update(min_rows_for_rate=-5),
            "exclusions[0].where": lambda c: c.update(exclusions=[{"reason": "r"}]),
            "flag_off_grant": lambda c: c.update(flag_off_grant="yes"),
            "hold_at_100_days": lambda c: c.update(hold_at_100_days=-1),
        }
        for path, mutate in cases.items():
            with self.subTest(path):
                self.config = rm_common.read_json(EXAMPLE)
                self.assertIn(path, self.paths("--allow-placeholders", mutate=mutate))

    def test_hard_min_rows_for_rate_is_required(self):
        self.config = rm_common.read_json(EXAMPLE)
        mutate = lambda c: c["hard"].pop("min_rows_for_rate")  # noqa: E731
        self.assertIn("hard.min_rows_for_rate", self.paths("--allow-placeholders", mutate=mutate))

    def gate(self, name):
        return next(g for g in self.config["gates"] if g["name"] == name)

    def test_gate_problems(self):
        cases = {
            "gates[0].name": lambda c: c["gates"][0].pop("name"),
            "gates[0].role": lambda c: c["gates"][0].update(role="oops"),
            "gates[0].account": lambda c: c["gates"][0].update(account="nope"),
            "gates[0].min_n": lambda c: c["gates"][0].update(min_n=-1),
            "gates[0].source": lambda c: c["gates"][0].pop("source"),
            "gates[0].n_source": lambda c: c["gates"][0].pop("n_source"),
            "gates[0].source.kind": lambda c: c["gates"][0]["source"].update(kind="stream"),
            "gates[0].source.query": lambda c: c["gates"][0]["source"].update(
                query="SELECT count(*) AS value FROM Transaction FACET siteId"),
            "gates[0].source.query.placeholder": lambda c: c["gates"][0]["source"].update(
                query="SELECT count(*) FROM Transaction {since_ms} SINCE {since} UNTIL {until}"),
            "gates[0].source.query.exclusions": lambda c: (c.update(exclusions=[{"where": "a = 1", "reason": "r",
                                                                                "evidence": "e"}]),
                c["gates"][0]["source"].update(
                    query="SELECT count(*) AS value FROM Transaction FACET siteId LIMIT MAX SINCE {since} UNTIL {until}")),
            "gates[1].source.query.sites": lambda c: c["gates"][1]["source"].update(
                query="SELECT count(*) AS value, count(*) AS n FROM Span WHERE a IN ({sites}) FACET h "
                      "SINCE {since} UNTIL {until}"),
            "gates[2].rule": lambda c: c["gates"][2].pop("rule"),
            "gates[2].threshold": lambda c: c["gates"][2].pop("threshold"),
            "gates[2].baseline": lambda c: c["gates"][2].pop("baseline"),
            "gates[2].source.value_field": lambda c: c["gates"][2]["source"].pop("value_field"),
            "gates[2].source.stat": lambda c: c["gates"][2]["source"].update(stat="p9x"),
            "gates[2].source.sites_field": lambda c: c["gates"][2]["source"].pop("sites_field"),
            "gates[2].source.query.limit": lambda c: c["gates"][2]["source"].update(
                query="SELECT duration, siteId FROM Transaction SINCE {since} UNTIL {until}"),
            "gates[3].threshold_factor": lambda c: c["gates"][3].pop("threshold_factor"),
            "gates[3].threshold": lambda c: c["gates"][3].update(threshold=1.5),
            "gates[0].source.query.facet": lambda c: c["gates"][0]["source"].update(
                query="SELECT count(*) AS value FROM Transaction SINCE {since} UNTIL {until}"),
            "gates[0].source.kind": lambda c: c["gates"][0]["source"].update(kind="aggregate"),
        }
        for path, mutate in cases.items():
            with self.subTest(path):
                self.config = rm_common.read_json(EXAMPLE)
                self.assertIn(path, self.paths("--allow-placeholders", mutate=mutate))

    def test_wrong_host_gate_needs_a_facet_source_with_a_facet_clause(self):
        index = next(i for i, g in enumerate(rm_common.read_json(EXAMPLE)["gates"]) if g["role"] == "wrong_host")
        cases = {
            f"gates[{index}].source.kind": lambda c: c["gates"][index]["source"].update(kind="raw"),
            f"gates[{index}].source.query.facet": lambda c: c["gates"][index]["source"].update(
                query="SELECT count(*) AS value, count(*) AS n FROM Span SINCE {since} UNTIL {until}"),
        }
        for path, mutate in cases.items():
            with self.subTest(path):
                self.config = rm_common.read_json(EXAMPLE)
                self.assertIn(path, self.paths("--allow-placeholders", mutate=mutate))

    def with_old_path(self, config):
        gate = config["gates"][0]
        gate["old_path"] = {"source": dict(gate["source"], query=gate["source"]["query"].replace("IS TRUE", "IS FALSE")),
                            "n_source": dict(gate["n_source"], query=gate["n_source"]["query"].replace("IS TRUE", "IS FALSE"))}

    def test_old_path_on_an_errors_gate_validates(self):
        self.assertEqual(self.paths("--allow-placeholders", mutate=self.with_old_path), [])

    def test_old_path_problems(self):
        def mutate_with(change):
            def mutate(config):
                self.with_old_path(config)
                change(config["gates"][0]["old_path"], config)
            return mutate
        cases = {
            "gates[0].old_path.source.kind": lambda o, c: o["source"].update(kind="aggregate"),
            "gates[0].old_path.source.query.facet": lambda o, c: o["source"].update(
                query="SELECT count(*) AS value FROM Transaction {exclusions} SINCE {since} UNTIL {until}"),
            "gates[0].old_path.source.query.exclusions": lambda o, c: (
                c.update(exclusions=[{"where": "a = 1", "reason": "r", "evidence": "e"}]),
                o["source"].update(query=o["source"]["query"].replace("{exclusions} ", ""))),
            "gates[0].old_path.source": lambda o, c: o.pop("source"),
            "gates[0].old_path.n_source": lambda o, c: o.pop("n_source"),
            "gates[0].old_path.n_source.kind": lambda o, c: o["n_source"].update(kind="stream"),
            "gates[0].old_path.source.query.limit": lambda o, c: o["source"].update(
                kind="raw", value_field="v", query="SELECT v, siteId FROM Transaction SINCE {since} UNTIL {until}"),
        }
        for path, change in cases.items():
            with self.subTest(path):
                self.config = rm_common.read_json(EXAMPLE)
                self.assertIn(path, self.paths("--allow-placeholders", mutate=mutate_with(change)))

    def test_old_path_must_be_an_object(self):
        def mutate(config):
            config["gates"][0]["old_path"] = "yes"
        self.assertIn("gates[0].old_path", self.paths("--allow-placeholders", mutate=mutate))

    def test_old_path_on_a_latency_gate_is_reported(self):
        def mutate(config):
            self.with_old_path(config)
            config["gates"][2]["old_path"] = config["gates"][0]["old_path"]
        self.assertIn("gates[2].old_path", self.paths("--allow-placeholders", mutate=mutate))

    DOWNSTREAM = {"name": "ledger", "self": ["orders-api"], "min_n": 50, "source": {
        "kind": "facet",
        "query": "SELECT filter(count(*), WHERE error IS TRUE) AS value, count(*) AS n FROM Span "
                 "WHERE appName = 'ledger' FACET caller LIMIT 50 SINCE {since} UNTIL {until}"}}

    def with_downstream(self, config):
        config["gates"][0]["downstream"] = [json.loads(json.dumps(self.DOWNSTREAM))]

    def test_downstream_on_an_errors_gate_validates(self):
        self.assertEqual(self.paths("--allow-placeholders", mutate=self.with_downstream), [])

    def test_downstream_problems(self):
        def first(config):
            return config["gates"][0]["downstream"][0]
        cases = {
            "gates[0].downstream": lambda c: c["gates"][0].update(downstream=[]),
            "gates[0].downstream[0]": lambda c: c["gates"][0].update(downstream=["x"]),
            "gates[0].downstream[0].name": lambda c: first(c).pop("name"),
            "gates[0].downstream[1].name": lambda c: c["gates"][0]["downstream"].append(dict(first(c))),
            "gates[0].downstream[0].self": lambda c: first(c).update({"self": []}),
            "gates[0].downstream[0].min_n": lambda c: first(c).pop("min_n"),
            "gates[0].downstream[0].source": lambda c: first(c).pop("source"),
            "gates[0].downstream[0].source.kind": lambda c: first(c)["source"].update(kind="aggregate"),
            "gates[0].downstream[0].source.query.facet": lambda c: first(c)["source"].update(
                query="SELECT count(*) AS value, count(*) AS n FROM Span SINCE {since} UNTIL {until}"),
            "gates[0].downstream[0].source.query.alias": lambda c: first(c)["source"].update(
                query="SELECT count(*) AS value FROM Span FACET caller SINCE {since} UNTIL {until}"),
        }
        for path, change in cases.items():
            with self.subTest(path):
                def mutate(config, change=change):
                    self.with_downstream(config)
                    change(config)
                self.config = rm_common.read_json(EXAMPLE)
                self.assertIn(path, self.paths("--allow-placeholders", mutate=mutate))

    def test_downstream_min_n_must_be_positive(self):
        for value in (0, -1, "5"):
            with self.subTest(value):
                def mutate(config, value=value):
                    self.with_downstream(config)
                    config["gates"][0]["downstream"][0]["min_n"] = value
                self.config = rm_common.read_json(EXAMPLE)
                self.assertIn("gates[0].downstream[0].min_n", self.paths("--allow-placeholders", mutate=mutate))

    def test_downstream_on_a_latency_gate_is_reported(self):
        def mutate(config):
            config["gates"][2]["downstream"] = [json.loads(json.dumps(self.DOWNSTREAM))]
        self.assertIn("gates[2].downstream", self.paths("--allow-placeholders", mutate=mutate))

    def test_outage_check_sources_refuse_ranking(self):
        def first_downstream(gate):
            return gate["downstream"][0]["source"]
        sources = {
            "gates[0].source.ranking": lambda g: g["source"],
            "gates[0].n_source.ranking": lambda g: g["n_source"],
            "gates[0].old_path.source.ranking": lambda g: g["old_path"]["source"],
            "gates[0].old_path.n_source.ranking": lambda g: g["old_path"]["n_source"],
            "gates[0].downstream[0].source.ranking": first_downstream,
        }
        for path, pick in sources.items():
            with self.subTest(path):
                def mutate(config, pick=pick):
                    self.with_old_path(config)
                    self.with_downstream(config)
                    pick(config["gates"][0])["ranking"] = True
                self.config = rm_common.read_json(EXAMPLE)
                self.assertIn(path, self.paths("--allow-placeholders", mutate=mutate))

    def test_ranking_false_on_outage_check_sources_validates(self):
        def mutate(config):
            self.with_old_path(config)
            self.with_downstream(config)
            gate = config["gates"][0]
            for source in (gate["source"], gate["n_source"], gate["old_path"]["source"],
                           gate["old_path"]["n_source"], gate["downstream"][0]["source"]):
                source["ranking"] = False
        self.assertEqual(self.paths("--allow-placeholders", mutate=mutate), [])

    def test_malformed_gate_numbers_and_source_flags_are_reported(self):
        cases = {
            "gates[0].per": [0, -1, "2", True],
            "gates[3].threshold_factor": [-0.5, "0.7", True],
            "gates[0].source.ranking": ["false", 1, None],
        }
        for path, values in cases.items():
            for value in values:
                with self.subTest(path=path, value=value):
                    def mutate(config, path=path, value=value):
                        index = int(path[len("gates["):path.index("]")])
                        node = config["gates"][index]
                        keys = path.split(".")[1:]
                        for key in keys[:-1]:
                            node = node[key]
                        node[keys[-1]] = value
                    self.config = rm_common.read_json(EXAMPLE)
                    self.assertIn(path, self.paths("--allow-placeholders", mutate=mutate))
        for good in (True, False):
            self.config = rm_common.read_json(EXAMPLE)
            self.config["gates"][0].pop("old_path")
            self.config["gates"][0].pop("downstream")
            self.config["gates"][0]["source"]["ranking"] = good
            self.config["gates"][0]["per"] = 2
            self.assertEqual(self.paths("--allow-placeholders"), [])

    def test_attribute_fields_must_map_to_non_empty_strings(self):
        for value in (["platform"], "", "  ", 3, None):
            with self.subTest(value=value):
                self.config = rm_common.read_json(EXAMPLE)
                self.config["contexts"]["sample"]["attribute_fields"] = {"platform": value}
                self.assertIn("contexts.sample.attribute_fields.platform", self.paths("--allow-placeholders"))
        self.config = rm_common.read_json(EXAMPLE)
        self.config["contexts"]["sample"]["attribute_fields"] = {"platform": "platform"}
        self.assertEqual(self.paths("--allow-placeholders"), [])

    def test_sites_field_is_only_read_from_a_raw_source(self):
        def mutate(config):
            config["gates"][2]["source"]["kind"] = "aggregate"
        self.assertIn("gates[2].source.sites_field", self.paths("--allow-placeholders", mutate=mutate))

    def test_min_n_needs_an_n_column_on_a_max_count_source(self):
        def max_count(config):
            gate = config["gates"][3]
            gate.update(rule="max_count", threshold=0, min_n=10)
            gate.pop("threshold_factor")
            gate["source"]["query"] = "SELECT count(*) AS value FROM Transaction SINCE {since} UNTIL {until}"
        self.assertIn("gates[3].source.query.alias", self.paths("--allow-placeholders", mutate=max_count))
        self.config["gates"][3]["min_n"] = 0
        self.assertEqual(self.paths("--allow-placeholders"), [])

    def test_ratio_gate_with_min_n_needs_n_on_the_comparison_source(self):
        def mutate(config):
            gate = config["gates"][2]
            gate["rule"] = "max_ratio_vs_control"
            gate.pop("baseline")
            gate["source"] = {"kind": "aggregate", "query": "SELECT average(duration) AS value, count(*) AS n "
                                                              "FROM Transaction SINCE {since} UNTIL {until}"}
            gate["control"] = {"kind": "aggregate", "query": "SELECT average(duration) AS value "
                                                               "FROM Transaction SINCE {since} UNTIL {until}"}
        self.assertEqual(self.paths("--allow-placeholders", mutate=mutate), ["gates[2].control.query.alias"])

    def test_alias_keyword_is_case_insensitive_but_the_key_is_exact(self):
        template = "SELECT count(*) {alias} FROM Transaction FACET siteId LIMIT MAX SINCE {{since}} UNTIL {{until}}"
        for alias, ok in (("as value", True), ("AS value", True), ("AS 'value'", False), ("AS `value`", False),
                          ("AS Value", False), ("AS VALUE", False), ("AS values", False)):
            with self.subTest(alias):
                self.config = rm_common.read_json(EXAMPLE)
                self.config["gates"][0]["source"]["query"] = template.format(alias=alias)
                paths = self.paths("--allow-placeholders")
                self.assertEqual("gates[0].source.query.alias" not in paths, ok)

    def test_braces_inside_string_literals_are_not_placeholders(self):
        def mutate(config):
            config["gates"][0]["source"]["query"] = (
                "SELECT count(*) AS value FROM Transaction WHERE name = 'WebTransaction/MVC/Orders/GET/{id}' "
                "AND siteId RLIKE 'a{2}' FACET siteId LIMIT MAX SINCE {since} UNTIL {until}")
        self.assertEqual(self.paths("--allow-placeholders", mutate=mutate), [])

    def test_dwell_for_an_off_ladder_rung_is_accepted(self):
        def mutate(config):
            config["ladder"]["dwell_hours"].update({"37": 48, "12.5": 24})
        self.assertEqual(self.paths("--allow-placeholders", mutate=mutate), [])

    def test_unused_raw_baseline_still_needs_limit_max(self):
        def mutate(config):
            config["gates"][3]["baseline"] = {"kind": "raw", "value_field": "duration",
                                              "query": "SELECT duration FROM Transaction SINCE {since} UNTIL {until}"}
        code, problems = self.validate("--allow-placeholders", mutate=mutate)
        self.assertEqual(code, 64)
        self.assertTrue(any(p["path"] == "gates[3].baseline.query.limit" and "LIMIT MAX" in p["problem"] for p in problems), problems)

    def test_malformed_types_become_problems_not_crashes(self):
        cases = {
            "ladder list": lambda c: c.update(ladder=[1, 2]),
            "step_window_utc": lambda c: c["ladder"].update(step_window_utc=5),
            "step_days": lambda c: c["ladder"].update(step_days=[["Mon"]]),
            "stat": lambda c: c["gates"][2]["source"].update(stat=["p95"]),
            "account": lambda c: c["gates"][0].update(account=["main"]),
            "rule": lambda c: c["gates"][3].update(rule=["min_share"]),
            "sample account": lambda c: c["contexts"]["sample"].update(account=["main"]),
        }
        for name, mutate in cases.items():
            with self.subTest(name):
                self.config = rm_common.read_json(EXAMPLE)
                code, problems = self.validate("--allow-placeholders", mutate=mutate)
                self.assertEqual(code, 64)
                self.assertTrue(problems and all(p["path"] for p in problems), problems)

    def test_unexpected_exception_becomes_one_problem(self):
        with mock.patch.object(rollout_state, "_check_flag", side_effect=RuntimeError("boom")):
            code, problems = self.validate("--allow-placeholders")
        self.assertEqual((code, problems), (64, [{"path": "", "problem": "RuntimeError: boom"}]))

    def test_non_utf8_config_is_a_problem(self):
        (self.folder / "config.json").write_text(json.dumps(self.config), encoding="utf-16")
        code, problems = self.run_cmd("validate-config")
        self.assertEqual((code, [p["path"] for p in problems]), (64, ["config.json"]))

    def test_only_strips_names_and_rejects_unknown_keys(self):
        self.config = {"schema_version": 1, "flag": self.config["flag"]}
        self.config["flag"]["project"] = "orders"
        self.config["flag"]["key"] = "orders-flag"
        self.assertEqual(self.validate("--only", " schema_version , flag ")[0], 0)
        for bad in ("flag,nope", "flag,", "flags"):
            with self.subTest(bad):
                self.assertEqual(self.run_cmd("validate-config", "--only", bad)[0], 64)
                self.assertIn("unknown top-level keys", self.err)

    def test_wrong_host_query_must_alias_value_and_n(self):
        def mutate(config):
            config["gates"][1]["source"]["query"] = (
                "SELECT count(*) AS value FROM Span FACET server.address SINCE {since} UNTIL {until}")
        self.assertIn("gates[1].source.query.alias", self.paths("--allow-placeholders", mutate=mutate))

    def test_control_rule_needs_a_control_source(self):
        def mutate(config):
            config["gates"][2]["rule"] = "max_ratio_vs_control"
        self.assertIn("gates[2].control", self.paths("--allow-placeholders", mutate=mutate))

    def test_example_cohort_gate_runs_through_nr_gate(self):
        gate = next(g for g in self.config["gates"] if g["role"] == "cohort")
        outcomes = {}
        for label, value in (("under", 1), ("over", 8)):
            result = nr_gate.evaluate(gate, T, T + H, step_pct=10, config=self.config,
                                      query_fn=lambda query, value=value: [{"value": value, "n": 20}])
            outcomes[label] = result["result"]
        self.assertEqual(outcomes, {"under": "pass", "over": "fail"})

    def test_only_limits_the_report_to_named_sections(self):
        self.config = {"schema_version": 1, "flag": self.config["flag"]}
        self.config["flag"]["project"] = "orders"
        self.config["flag"]["key"] = "orders-flag"
        self.assertEqual(self.validate("--only", "schema_version,flag")[0], 0)
        code, problems = self.validate()
        self.assertEqual(code, 64)
        self.assertIn("ladder", [p["path"] for p in problems])
        self.config["flag"].pop("key")
        code, problems = self.validate("--only", "schema_version,flag")
        self.assertEqual((code, [p["path"] for p in problems]), (64, ["flag.key"]))

    def test_problems_are_json_objects_with_path_and_problem(self):
        _, problems = self.validate(mutate=lambda c: c["flag"].pop("key"))
        self.assertTrue(all(set(p) == {"path", "problem"} and p["problem"] for p in problems))


if __name__ == "__main__":
    unittest.main()
