import contextlib
import datetime as dt
import io
import json
import pathlib
import tempfile
import unittest

import fakes
import policy
import rm_common
import rollout_state

H = 3_600_000
TUESDAY = int(dt.datetime(2026, 12, 8, tzinfo=dt.timezone.utc).timestamp() * 1000)
NOW = TUESDAY + 4 * H + 30 * 60_000
FLIP = NOW - 73 * H


class PolicyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.count = 0

    def make(self, step=10, config_change=None, state_change=None):
        self.count += 1
        config = fakes.example_config()
        config["ladder"]["dwell_hours"]["25"] = 100
        if config_change:
            config_change(config)
        folder = fakes.make_folder(pathlib.Path(self.tmp.name) / f"r{self.count}", config=config)
        state = fakes.empty_state()
        state["plan"] = {"approved_at": FLIP - H, "quote": "go",
                         "plan_sha": rm_common.file_sha(folder / "plan.md"),
                         "config_sha": rm_common.file_sha(folder / "config.json")}
        state["calibrated"] = {"at": FLIP - H, "quote": "ok", "check_end": FLIP - H}
        state["flag_version"] = 7
        state["flag_weights"] = {"new": round(step * 1000), "old": 100000 - round(step * 1000)}
        state["steps"] = [{"from": 1, "to": step, "version": 7, "at": FLIP, "how": "auto", "quote": None}]
        state["checks"] = [{"start": FLIP + i * 6 * H, "end": FLIP + (i + 1) * 6 * H, "verdict": "clean",
                            "session_verdict": None, "reason": None, "report": f"c{i}.md"} for i in range(12)]
        state["last_end"] = state["checks"][-1]["end"]
        if state_change:
            state_change(state)
        rm_common.write_json_atomic(folder / "state.json", state)
        return folder

    def failing(self, decision):
        return [c["name"] for c in decision["conditions"] if not c["ok"]]

    def test_all_conditions_true_allows(self):
        decision = policy.decide(self.make(), now_ms=NOW, live_version=7)
        self.assertTrue(decision["allowed"], decision)
        self.assertEqual(decision["next"], 25)
        self.assertEqual([c["name"] for c in decision["conditions"]], policy.CONDITIONS)

    def test_each_condition_failing_alone(self):
        def edit_plan(folder):
            (folder / "plan.md").write_text("# edited\n", encoding="utf-8")
            return folder

        def drop_middle(state):
            del state["checks"][5]

        def stale(state):
            state["checks"].pop()
            state["last_end"] = state["checks"][-1]["end"]

        def checked_through_now_plus_2h(state):
            state["checks"].append({"start": state["last_end"], "end": NOW + 2 * H, "verdict": "clean",
                                    "session_verdict": None, "reason": None, "report": "late.md"})
            state["last_end"] = NOW + 2 * H

        cases = {
            "approved_and_unchanged": (lambda: edit_plan(self.make()), NOW, 7),
            "calibrated": (lambda: self.make(state_change=lambda s: s.update(calibrated=None)), NOW, 7),
            "version_matches": (lambda: self.make(), NOW, 8),
            "within_auto_ceiling": (lambda: self.make(step=50), NOW, 7),
            "not_after_trip": (lambda: self.make(state_change=lambda s: s["trips"].append(
                {"id": "t1", "opened_at": FLIP + H, "kind": "trip", "summary": "s",
                 "resolved_at": FLIP + 2 * H, "resolution": "fixed"})), NOW, 7),
            "no_open_trip": (lambda: self.make(state_change=lambda s: s["trips"].append(
                {"id": "t1", "opened_at": FLIP - H, "kind": "trip", "summary": "s",
                 "resolved_at": None, "resolution": None})), NOW, 7),
            "dwell_passed": (lambda: self.make(step=25), NOW, 7),
            "coverage_complete": (lambda: self.make(state_change=drop_middle), NOW, 7),
            "not_after_off": (lambda: self.make(state_change=lambda s: s["steps"][-1].update(how="off")), NOW, 7),
            "last_check_clean": (lambda: self.make(state_change=lambda s: s["checks"][-1].update(verdict="trip")),
                                 NOW, 7),
            "last_check_fresh": (lambda: self.make(state_change=stale), NOW, 7),
            "in_step_window": (lambda: self.make(state_change=checked_through_now_plus_2h), NOW + 2 * H, 7),
            "pooled_evidence": (lambda: self.make(state_change=lambda s: s["checks"][3].update(verdict="short")),
                                NOW, 7),
        }
        self.assertEqual(sorted(cases), sorted(policy.CONDITIONS))
        for name, (build, now, version) in cases.items():
            with self.subTest(condition=name):
                decision = policy.decide(build(), now_ms=now, live_version=version)
                self.assertFalse(decision["allowed"])
                expected = ["coverage_complete", name] if name == "last_check_fresh" else [name]
                self.assertEqual(self.failing(decision), expected)

    def test_unchecked_settled_window_after_last_check_breaks_coverage(self):
        def last_window_unchecked(state):
            state["checks"].pop()
            state["last_end"] = state["checks"][-1]["end"]

        decision = policy.decide(self.make(state_change=last_window_unchecked), now_ms=NOW, live_version=7)
        self.assertIn("coverage_complete", self.failing(decision))

    def test_details_read_as_sentences_before_any_check(self):
        def fresh(state):
            state.update(calibrated=None, checks=[], last_end=None)

        decision = policy.decide(self.make(state_change=fresh), now_ms=NOW, live_version=7)
        details = {c["name"]: c["detail"] for c in decision["conditions"]}
        self.assertEqual(details["calibrated"], "not calibrated")
        self.assertEqual(details["coverage_complete"], "no checks since the flip")
        self.assertEqual(details["last_check_clean"], "no full-interval check since the flip")
        for name, detail in details.items():
            self.assertNotIn("None", str(detail), name)

    def test_adopted_rung_coverage_counts_from_approval(self):
        def adopted_long_ago(state):
            state["steps"] = [{"from": None, "to": 10, "version": 7, "at": FLIP - 20 * 24 * H,
                               "how": "adopted", "quote": "take over"}]
            state["uncovered"] = [{"start": FLIP - 20 * 24 * H, "end": FLIP, "why": "past retention"}]
            state["plan"]["approved_at"] = FLIP

        decision = policy.decide(self.make(state_change=adopted_long_ago), now_ms=NOW, live_version=7)
        self.assertNotIn("coverage_complete", self.failing(decision))

    def test_adopted_rung_dwell_counts_from_approval(self):
        def adopted_unwatched(state):
            state["steps"] = [{"from": None, "to": 10, "version": 7, "at": FLIP - 20 * 24 * H,
                               "how": "adopted", "quote": "take over"}]
            state["plan"]["approved_at"] = NOW - H

        decision = policy.decide(self.make(state_change=adopted_unwatched), now_ms=NOW, live_version=7)
        self.assertIn("dwell_passed", self.failing(decision))

    def test_thin_windows_are_not_coverage(self):
        def mostly_thin(state):
            for check in state["checks"][:-1]:
                check["verdict"] = "thin"

        decision = policy.decide(self.make(state_change=mostly_thin), now_ms=NOW, live_version=7)
        self.assertFalse(decision["allowed"])
        self.assertEqual(self.failing(decision), ["coverage_complete"])

    def all_short(self, pooled=None):
        def change(state):
            for check in state["checks"]:
                check["verdict"] = "short"
            if pooled is not None:
                state["pooled"] = pooled(state)
        return change

    def pooled_record(self, verdict="clean", start=FLIP, end=None):
        return lambda state: [{"start": start, "end": end or state["last_end"], "verdict": verdict,
                               "report": "pooled.md", "recorded_at": NOW}]

    def test_short_windows_count_as_coverage_but_need_a_clean_pooled_check(self):
        decision = policy.decide(self.make(state_change=self.all_short()), now_ms=NOW, live_version=7)
        self.assertEqual(self.failing(decision), ["pooled_evidence"])
        detail = {c["name"]: c["detail"] for c in decision["conditions"]}["pooled_evidence"]
        self.assertIn("no pooled check", detail)

    def test_newest_window_without_flag_path_traffic_blocks_despite_a_clean_pooled_check(self):
        def change(state):
            self.all_short(self.pooled_record())(state)
            max(state["checks"], key=lambda c: c["end"])["verdict"] = "empty"
        decision = policy.decide(self.make(state_change=change), now_ms=NOW, live_version=7)
        self.assertEqual(self.failing(decision), ["last_check_clean"])
        detail = {c["name"]: c["detail"] for c in decision["conditions"]}["last_check_clean"]
        self.assertIn("empty", detail)

    def add_partial_check(self, verdict):
        def change(state):
            end = state["last_end"]
            state["checks"].append({"start": end, "end": end + H, "verdict": verdict, "session_verdict": None,
                                    "reason": None, "report": "partial.md"})
            state["last_end"] = end + H
        return change

    def test_newer_partial_empty_check_blocks_despite_an_older_clean_full_check(self):
        decision = policy.decide(self.make(state_change=self.add_partial_check("empty")), now_ms=NOW,
                                 live_version=7)
        self.assertFalse(decision["allowed"])
        self.assertIn("last_check_clean", self.failing(decision))
        detail = {c["name"]: c["detail"] for c in decision["conditions"]}["last_check_clean"]
        self.assertIn("latest check", detail)
        self.assertIn("empty", detail)

    def test_pooled_check_older_than_a_newer_partial_check_does_not_count(self):
        def change(state):
            self.all_short(self.pooled_record())(state)
            self.add_partial_check("short")(state)
        decision = policy.decide(self.make(state_change=change), now_ms=NOW, live_version=7)
        self.assertEqual(self.failing(decision), ["pooled_evidence"])

    def test_recheck_ending_with_the_last_full_window_is_the_latest(self):
        def change(state):
            end = state["last_end"]
            state["checks"].append({"start": end - H, "end": end, "verdict": "empty", "session_verdict": None,
                                    "reason": None, "report": "recheck.md"})
        decision = policy.decide(self.make(state_change=change), now_ms=NOW, live_version=7)
        self.assertFalse(decision["allowed"])
        self.assertIn("last_check_clean", self.failing(decision))

    def test_newer_partial_clean_check_does_not_block(self):
        decision = policy.decide(self.make(state_change=self.add_partial_check("clean")), now_ms=NOW,
                                 live_version=7)
        self.assertTrue(decision["allowed"], decision)

    def test_an_earlier_empty_window_needs_pooled_evidence_like_a_short_one(self):
        def change(state):
            min(state["checks"], key=lambda c: c["end"])["verdict"] = "empty"
        decision = policy.decide(self.make(state_change=change), now_ms=NOW, live_version=7)
        self.assertEqual(self.failing(decision), ["pooled_evidence"])

    def test_clean_pooled_check_over_the_step_allows(self):
        decision = policy.decide(self.make(state_change=self.all_short(self.pooled_record())),
                                 now_ms=NOW, live_version=7)
        self.assertTrue(decision["allowed"], decision)

    def test_pooled_check_starting_at_approval_counts_on_an_adopted_step(self):
        def adopted(state):
            state["steps"] = [{"from": None, "to": 10, "version": 7, "at": FLIP - 20 * 24 * H,
                               "how": "adopted", "quote": "take over"}]
            state["uncovered"] = [{"start": FLIP - 20 * 24 * H, "end": FLIP, "why": "past retention"}]
            state["plan"]["approved_at"] = FLIP
            self.all_short(self.pooled_record(start=FLIP))(state)

        decision = policy.decide(self.make(state_change=adopted), now_ms=NOW, live_version=7)
        self.assertNotIn("pooled_evidence", self.failing(decision))

    def test_pooled_check_that_is_short_stale_or_from_another_step_does_not_count(self):
        cases = {"short": self.pooled_record(verdict="short"),
                 "trip": self.pooled_record(verdict="trip"),
                 "stale": self.pooled_record(end=FLIP + 66 * H),
                 "before the flip": self.pooled_record(start=FLIP - H),
                 "starts late": self.pooled_record(start=FLIP + H)}
        for name, pooled in cases.items():
            with self.subTest(case=name):
                decision = policy.decide(self.make(state_change=self.all_short(pooled)), now_ms=NOW,
                                         live_version=7)
                self.assertEqual(self.failing(decision), ["pooled_evidence"])

    def test_newest_pooled_check_decides(self):
        def two(state):
            return [{"start": FLIP, "end": state["last_end"], "verdict": "clean", "report": "a.md",
                     "recorded_at": NOW - H},
                    {"start": FLIP, "end": state["last_end"], "verdict": "trip", "report": "b.md",
                     "recorded_at": NOW}]
        decision = policy.decide(self.make(state_change=self.all_short(two)), now_ms=NOW, live_version=7)
        self.assertEqual(self.failing(decision), ["pooled_evidence"])

    def test_pooled_check_not_needed_when_every_window_had_min_n(self):
        decision = policy.decide(self.make(), now_ms=NOW, live_version=7)
        detail = {c["name"]: c["detail"] for c in decision["conditions"]}["pooled_evidence"]
        self.assertEqual(detail, "every check since the flip had min_n")

    def test_recheck_of_a_window_supersedes_the_earlier_record(self):
        def recheck_thin(state):
            last = state["checks"][-1]
            state["checks"].append({**last, "verdict": "thin", "report": "recheck.md"})

        decision = policy.decide(self.make(state_change=recheck_thin), now_ms=NOW, live_version=7)
        self.assertFalse(decision["allowed"])
        self.assertIn("coverage_complete", self.failing(decision))

    def test_recheck_of_a_window_is_the_last_check(self):
        def recheck_trip(state):
            last = state["checks"][-1]
            state["checks"].append({**last, "verdict": "trip", "report": "recheck.md"})

        decision = policy.decide(self.make(state_change=recheck_trip), now_ms=NOW, live_version=7)
        self.assertIn("last_check_clean", self.failing(decision))

    def test_no_automatic_step_right_after_off(self):
        def after_off(state):
            state["steps"][-1]["how"] = "off"

        decision = policy.decide(self.make(state_change=after_off), now_ms=NOW, live_version=7)
        self.assertEqual(self.failing(decision), ["not_after_off"])

    def test_session_verdict_counts_for_last_check(self):
        def downgrade(state):
            state["checks"][-1].update(verdict="trip", session_verdict="clean", reason="excluded outage")

        self.assertTrue(policy.decide(self.make(state_change=downgrade), now_ms=NOW, live_version=7)["allowed"])

    def test_config_edit_blocks_until_reapproved(self):
        folder = self.make()
        config = rm_common.read_json(folder / "config.json")
        config["gates"] = [{"name": "new extra"}]
        rm_common.write_json_atomic(folder / "config.json", config)
        self.assertEqual(self.failing(policy.decide(folder, now_ms=NOW, live_version=7)), ["approved_and_unchanged"])
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            rollout_state.main(["approve", "--folder", str(folder), "--quote", "re-approve"],
                               now=lambda: NOW, env={"ROLLOUT_MANAGER_HOME": self.tmp.name})
        self.assertTrue(policy.decide(folder, now_ms=NOW, live_version=7)["allowed"])

    def test_next_step_off_ladder(self):
        config = fakes.example_config()
        state = fakes.empty_state()
        state["steps"] = [{"to": 37}]
        self.assertEqual(policy.next_step(config, state), 50)
        state["steps"] = [{"to": 100}]
        self.assertIsNone(policy.next_step(config, state))
        state["steps"] = [{"to": 0}]
        self.assertEqual(policy.next_step(config, state), 1)

    def test_auto_ceiling_cannot_exceed_50(self):
        folder = self.make(step=50, config_change=lambda c: c["ladder"].update(auto_ceiling=75))
        decision = policy.decide(folder, now_ms=NOW, live_version=7)
        self.assertEqual(self.failing(decision), ["within_auto_ceiling"])

    def test_step_window_edges(self):
        config = fakes.example_config()
        self.assertTrue(policy.in_step_window(config, TUESDAY + 4 * H))
        self.assertFalse(policy.in_step_window(config, TUESDAY + 6 * H))
        self.assertFalse(policy.in_step_window(config, TUESDAY - 2 * 24 * H + 4 * H + 30 * 60_000))
        self.assertFalse(policy.in_step_window(config, TUESDAY + 2 * 24 * H + 23 * H + 59 * 60_000))

    def test_main_exit_codes(self):
        folder = self.make()
        missing = str(pathlib.Path(self.tmp.name) / "none")

        def run(folder_arg, version):
            out = io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                code = policy.main(["--folder", folder_arg, "--now", str(NOW), "--live-version", str(version)])
            return code, out.getvalue()

        code, out = run(str(folder), 7)
        self.assertEqual(code, 0)
        self.assertTrue(json.loads(out)["allowed"])
        code, out = run(str(folder), 8)
        self.assertEqual(code, 1)
        self.assertFalse(json.loads(out)["allowed"])
        self.assertEqual(run(missing, 8)[0], 64)


if __name__ == "__main__":
    unittest.main()
