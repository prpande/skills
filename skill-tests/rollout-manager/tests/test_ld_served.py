import contextlib
import io
import json
import pathlib
import subprocess
import tempfile
import unittest

import fakes
import ld_served
import ld_state
import rm_common

T = 1_800_000_000_000


def sample(n):
    return {"fixed": [{"key": f"s-{i}", "attributes": {"platform": "iOS"}} for i in range(n)]}


def evaluator(hits, bad_excluded=False, rule_id=""):
    def evaluate(context):
        key = context["key"]
        if key == "i-1":
            return True, "TARGET_MATCH", ""
        if key == "x-1":
            return bad_excluded, "TARGET_MATCH", ""
        index = int(key.split("-")[1])
        kind = "RULE_MATCH" if rule_id else "FALLTHROUGH"
        return index < hits, kind, rule_id
    return evaluate


class ContextTests(unittest.TestCase):
    def test_build_context_requires_bucket_and_clause_attrs(self):
        cfg = fakes.example_config()
        cfg["flag"]["bucket_by"] = "siteId"
        entry = {"key": "k", "attributes": {"siteId": "1", "platform": "iOS"}}
        self.assertEqual(ld_served.build_context(entry, cfg, {"platform"}),
                         {"kind": "user", "key": "k", "siteId": "1", "platform": "iOS"})
        with self.assertRaises(rm_common.UsageError):
            ld_served.build_context({"key": "k", "attributes": {"platform": "iOS"}}, cfg, {"platform"})
        with self.assertRaises(rm_common.UsageError):
            ld_served.build_context({"key": "k", "attributes": {"siteId": "1"}}, cfg, {"platform"})

    def test_clause_attributes_skip_segments_and_key(self):
        flag = fakes.flag_json(rules=[
            fakes.rule("r1", pct=5, clauses=[{"attribute": "platform", "op": "in", "values": ["iOS"]},
                                             {"attribute": "key", "op": "in", "values": ["a"]}]),
            fakes.rule("r2", variation=0, clauses=[{"attribute": "segmentMatch", "op": "segmentMatch",
                                                    "values": ["seg"]}])])
        self.assertEqual(ld_served.clause_attributes(ld_state.normalise(flag, "production")), {"platform"})


class SegmentTests(unittest.TestCase):
    def norm(self):
        return ld_state.normalise(fakes.flag_json(rules=[
            fakes.rule("r2", variation=0, clauses=[{"attribute": "segmentMatch", "op": "segmentMatch",
                                                    "values": ["seg"]}])]), "production")

    def test_segment_rule_requires_listed_segment_attributes(self):
        cfg = fakes.example_config()
        with self.assertRaises(rm_common.UsageError):
            ld_served.segment_attributes(self.norm(), cfg)
        cfg["contexts"]["segment_attributes"] = ["plan", "key"]
        self.assertEqual(ld_served.segment_attributes(self.norm(), cfg), {"plan"})

    def test_no_segment_rule_needs_no_listing(self):
        norm = ld_state.normalise(fakes.flag_json(), "production")
        self.assertEqual(ld_served.segment_attributes(norm, fakes.example_config()), set())


class ShareTests(unittest.TestCase):
    def test_share_ok_edges(self):
        self.assertTrue(ld_served.share_ok(0, 200, 0))
        self.assertFalse(ld_served.share_ok(1, 200, 0))
        self.assertTrue(ld_served.share_ok(200, 200, 100))
        self.assertFalse(ld_served.share_ok(199, 200, 100))
        self.assertTrue(ld_served.share_ok(20, 200, 10))
        self.assertFalse(ld_served.share_ok(45, 200, 10))
        self.assertFalse(ld_served.share_ok(0, 0, 10))

    def test_zero_hits_fail_when_a_correct_step_would_show_some(self):
        self.assertFalse(ld_served.share_ok(0, 500, 1))
        self.assertFalse(ld_served.share_ok(0, 200, 5))
        self.assertTrue(ld_served.share_ok(0, 200, 1))
        self.assertTrue(ld_served.sees_zero_hits(500, 1))
        self.assertFalse(ld_served.sees_zero_hits(200, 1))


class UnconfirmedTests(unittest.TestCase):
    def test_zero_hits_unconfirmed_needs_zero_hits_small_sample_and_nonzero_pct(self):
        self.assertTrue(ld_served.zero_hits_unconfirmed(0, 200, 1))
        self.assertFalse(ld_served.zero_hits_unconfirmed(0, 200, 0))
        self.assertFalse(ld_served.zero_hits_unconfirmed(2, 200, 1))
        self.assertFalse(ld_served.zero_hits_unconfirmed(0, 500, 1))


class EvaluateTests(unittest.TestCase):
    def test_evaluate_reads_reason_and_rule(self):
        ld = fakes.FakeLd(fakes.flag_json(), evaluator=lambda c: (True, "RULE_MATCH", "r-ios"))
        result = ld_served.evaluate(fakes.example_config(), {"kind": "user", "key": "k"}, run=ld, ldcli="ldcli")
        self.assertEqual(result, {"value": True, "reason_kind": "RULE_MATCH", "rule_id": "r-ios"})
        argv = ld.calls[0]
        self.assertEqual(argv[1:3], ["contexts", "evaluate-instance"])
        self.assertEqual(argv[argv.index("--environment") + 1], "production")

    def test_flag_missing_from_results_is_usage_error(self):
        ld = fakes.FakeLd(fakes.flag_json(key="another"), evaluator=lambda c: (True, "FALLTHROUGH", ""))
        with self.assertRaises(rm_common.UsageError):
            ld_served.evaluate(fakes.example_config(), {"kind": "user", "key": "k"}, run=ld, ldcli="ldcli")


class MainTests(unittest.TestCase):
    def run_main(self, cfg, ld, nr=None, extra=(), sleeps=None, run=None):
        sleeps = [] if sleeps is None else sleeps
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "config.json"
            path.write_text(json.dumps(cfg), encoding="utf-8")
            out = io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                code = ld_served.main(["--config", str(path), *extra], run=run or fakes.routed(ld=ld, nr=nr),
                                      which=lambda n: n, now=lambda: T, sleep=sleeps.append,
                                      clock=lambda: sum(sleeps))
        return code, json.loads(out.getvalue()) if out.getvalue() else None

    def config(self, n=200):
        cfg = fakes.example_config()
        cfg["contexts"]["sample"] = sample(n)
        cfg["contexts"]["internal"] = [{"key": "i-1", "attributes": {"platform": "iOS"}}]
        cfg["contexts"]["excluded"] = [{"key": "x-1", "attributes": {"platform": "iOS"}}]
        return cfg

    def flag(self):
        return fakes.flag_json(fallthrough_pct=10, rules=[fakes.rule("r-and", variation=1)])

    def test_internal_and_excluded_expectations(self):
        code, out = self.run_main(self.config(), fakes.FakeLd(self.flag(), evaluator=evaluator(20)))
        self.assertEqual(code, 0, out)
        self.assertEqual(out["sample"]["hits"], 20)
        self.assertEqual(out["sample"]["considered"], 200)
        code, out = self.run_main(self.config(), fakes.FakeLd(self.flag(), evaluator=evaluator(20, bad_excluded=True)))
        self.assertEqual(code, 1)
        self.assertFalse(out["excluded"][0]["ok"])

    def test_main_exit_1_when_share_off(self):
        code, out = self.run_main(self.config(), fakes.FakeLd(self.flag(), evaluator=evaluator(45)))
        self.assertEqual(code, 1)
        self.assertFalse(out["sample"]["ok"])

    def test_rule_moving_part_counts_only_rule_matches(self):
        cfg = self.config()
        cfg["flag"]["moving_part"] = {"rule_id": "r-ios"}
        flag = fakes.flag_json(fixed=1, rules=[fakes.rule("r-ios", pct=10)])

        def evaluate(context):
            index = int(context["key"].split("-")[1]) if context["key"].startswith("s-") else -1
            if context["key"] in ("i-1", "x-1"):
                return context["key"] == "i-1", "TARGET_MATCH", ""
            if index >= 100:
                return False, "FALLTHROUGH", ""
            return index < 10, "RULE_MATCH", "r-ios"

        code, out = self.run_main(cfg, fakes.FakeLd(flag, evaluator=evaluate))
        self.assertEqual(code, 0, out)
        self.assertEqual(out["sample"]["considered"], 100)

    def test_off_fails_when_a_sampled_context_is_targeted_to_the_new_path(self):
        cfg = self.config()
        flag = fakes.flag_json(fallthrough_pct=0, rules=[fakes.rule("r-and", variation=1)])

        def evaluate(context):
            if context["key"] == "i-1":
                return True, "TARGET_MATCH", ""
            if context["key"] == "s-3":
                return True, "TARGET_MATCH", ""
            return False, "FALLTHROUGH", ""

        code, out = self.run_main(cfg, fakes.FakeLd(flag, evaluator=evaluate))
        self.assertEqual(code, 1, out)
        self.assertEqual(out["strays_on_new_path"], ["s-3"])

    def test_off_ignores_sampled_contexts_served_by_another_rule(self):
        cfg = self.config()
        flag = fakes.flag_json(fallthrough_pct=0, rules=[fakes.rule("r-and", variation=1)])

        def evaluate(context):
            if context["key"] == "i-1":
                return True, "TARGET_MATCH", ""
            if context["key"] == "s-3":
                return True, "RULE_MATCH", "r-android"
            return False, "FALLTHROUGH", ""

        code, out = self.run_main(cfg, fakes.FakeLd(flag, evaluator=evaluate))
        self.assertEqual(code, 0, out)
        self.assertEqual(out["strays_on_new_path"], [])

    def test_evaluation_error_is_unchecked_not_served(self):
        for bad in ((None, "FALLTHROUGH"), (False, "ERROR")):
            cfg = self.config()
            flag = self.flag()

            def evaluate(context, bad=bad):
                if context["key"] == "x-1":
                    return bad[0], bad[1], ""
                return True if context["key"] == "i-1" else False, "FALLTHROUGH", ""

            code, out = self.run_main(cfg, fakes.FakeLd(flag, evaluator=evaluate))
            self.assertEqual(code, 64, bad)

    def test_evaluate_rejects_non_boolean_value(self):
        ld = fakes.FakeLd(fakes.flag_json(), evaluator=lambda c: (None, "FALLTHROUGH", ""))
        with self.assertRaises(rm_common.UsageError):
            ld_served.evaluate(fakes.example_config(), {"kind": "user", "key": "k"}, run=ld, ldcli="ldcli")

    def test_one_percent_step_with_200_contexts_and_zero_hits_passes_but_says_it_cannot_tell(self):
        flag = fakes.flag_json(fallthrough_pct=1, rules=[fakes.rule("r-and", variation=1)])
        code, out = self.run_main(self.config(200), fakes.FakeLd(flag, evaluator=evaluator(0)))
        self.assertEqual(code, 0, out)
        self.assertEqual(out["sample"]["hits"], 0)
        self.assertTrue(out["sample"]["ok"])
        self.assertFalse(out["sample"]["detects_zero"])

    def test_calls_are_paced_by_the_configured_interval(self):
        cfg = self.config(3)
        cfg["contexts"]["min_call_interval_seconds"] = 0.5
        sleeps = []
        code, out = self.run_main(cfg, fakes.FakeLd(self.flag(), evaluator=evaluator(0)), sleeps=sleeps)
        self.assertEqual(sleeps, [0.5] * 4)
        self.assertTrue(out["complete"])

    def test_default_pacing_is_one_call_per_second(self):
        sleeps = []
        self.run_main(self.config(2), fakes.FakeLd(self.flag(), evaluator=evaluator(0)), sleeps=sleeps)
        self.assertEqual(sleeps, [1.0] * 3)

    def test_rate_limited_call_is_retried_with_backoff(self):
        ld = fakes.FakeLd(self.flag(), evaluator=evaluator(0))
        ld.rate_limited_evaluations = {2, 3}
        sleeps = []
        cfg = self.config(2)
        cfg["contexts"]["min_call_interval_seconds"] = 0
        code, out = self.run_main(cfg, ld, sleeps=sleeps)
        self.assertEqual(code, 0, out)
        self.assertTrue(out["complete"])
        self.assertEqual([s for s in sleeps if s], [2, 4])
        self.assertEqual(len(out["excluded"]), 1)

    def test_retry_after_in_the_output_is_honoured(self):
        ld = fakes.FakeLd(self.flag(), evaluator=evaluator(0))
        ld.rate_limited_evaluations = {1}
        ld.rate_limit_body = '{"code":"rate_limited","message":"too many requests; Retry-After: 7"}'
        sleeps = []
        cfg = self.config(1)
        cfg["contexts"]["min_call_interval_seconds"] = 0
        code, out = self.run_main(cfg, ld, sleeps=sleeps)
        self.assertEqual(code, 0, out)
        self.assertEqual([s for s in sleeps if s], [7])

    def test_exhausted_retries_print_partial_result_and_exit_66(self):
        ld = fakes.FakeLd(self.flag(), evaluator=evaluator(0))
        ld.rate_limited_evaluations = set(range(4, 100))
        sleeps = []
        cfg = self.config(20)
        cfg["contexts"]["min_call_interval_seconds"] = 0
        code, out = self.run_main(cfg, ld, sleeps=sleeps)
        self.assertEqual(code, 66)
        self.assertFalse(out["complete"])
        self.assertIn("rate", out["incomplete_reason"])
        self.assertEqual(len(out["internal"]), 1)
        self.assertEqual(len(out["excluded"]), 1)
        self.assertEqual(out["sample"]["n"], 1)
        self.assertFalse(out["ok"])
        self.assertIsNone(out["sample"]["ok"])
        self.assertLessEqual(sum(sleeps), ld_served.MAX_TOTAL_BACKOFF_SECONDS)

    def test_exhausted_retries_name_the_cli_error(self):
        ld = fakes.FakeLd(self.flag(), evaluator=evaluator(0))
        ld.rate_limited_evaluations = set(range(1, 100))
        ld.rate_limit_body = "rate_limited: quota for this token"
        cfg = self.config(2)
        cfg["contexts"]["min_call_interval_seconds"] = 0
        code, out = self.run_main(cfg, ld)
        self.assertEqual(code, 66)
        self.assertIn("quota for this token", out["incomplete_reason"])

    def test_partial_run_that_already_found_a_wrong_context_exits_1(self):
        ld = fakes.FakeLd(self.flag(), evaluator=evaluator(0, bad_excluded=True))
        ld.rate_limited_evaluations = set(range(4, 100))
        cfg = self.config(20)
        cfg["contexts"]["min_call_interval_seconds"] = 0
        code, out = self.run_main(cfg, ld)
        self.assertEqual(code, 1)
        self.assertFalse(out["complete"])
        self.assertFalse(out["ok"])
        self.assertFalse(out["excluded"][0]["ok"])
        self.assertEqual(out["evaluated"], 3)
        self.assertIn("rate", out["incomplete_reason"])

    def test_partial_run_at_zero_with_a_stray_already_seen_exits_1(self):
        flag = fakes.flag_json(fallthrough_pct=0, rules=[fakes.rule("r-and", variation=1)])

        def evaluate(context):
            return context["key"] in ("i-1", "s-0"), "TARGET_MATCH" if context["key"] in ("i-1", "s-0") \
                else "FALLTHROUGH", ""

        ld = fakes.FakeLd(flag, evaluator=evaluate)
        ld.rate_limited_evaluations = set(range(4, 100))
        cfg = self.config(20)
        cfg["contexts"]["min_call_interval_seconds"] = 0
        code, out = self.run_main(cfg, ld)
        self.assertEqual(code, 1)
        self.assertFalse(out["complete"])
        self.assertEqual(out["strays_on_new_path"], ["s-0"])

    def interrupted_after_one_sampled_context(self, pct, sampled_value):
        flag = fakes.flag_json(fallthrough_pct=pct, rules=[fakes.rule("r-and", variation=1)])

        def evaluate(context):
            key = context["key"]
            if key == "i-1":
                return True, "TARGET_MATCH", ""
            return (sampled_value if key == "s-0" else False), "TARGET_MATCH" if key == "x-1" else "FALLTHROUGH", ""

        ld = fakes.FakeLd(flag, evaluator=evaluate)
        ld.rate_limited_evaluations = set(range(4, 100))
        cfg = self.config(20)
        cfg["contexts"]["min_call_interval_seconds"] = 0
        return self.run_main(cfg, ld)

    def test_partial_run_at_full_rollout_with_a_context_on_the_old_path_exits_1(self):
        code, out = self.interrupted_after_one_sampled_context(100, False)
        self.assertEqual(code, 1)
        self.assertFalse(out["complete"])
        self.assertEqual(out["sample"]["considered"], 1)
        self.assertEqual(out["sample"]["hits"], 0)

    def test_partial_run_at_zero_with_a_context_on_the_new_path_exits_1(self):
        code, out = self.interrupted_after_one_sampled_context(0, True)
        self.assertEqual(code, 1)
        self.assertFalse(out["complete"])
        self.assertEqual(out["sample"]["hits"], 1)
        self.assertEqual(out["strays_on_new_path"], [])

    def test_partial_run_matching_the_endpoint_still_exits_66(self):
        code, out = self.interrupted_after_one_sampled_context(100, True)
        self.assertEqual(code, 66)
        code, out = self.interrupted_after_one_sampled_context(0, False)
        self.assertEqual(code, 66)

    def timed_nrql_run(self, ld, timeouts, raise_timeout):
        routed = fakes.routed(ld=ld)

        def run(argv, **kwargs):
            if argv[1] == "nrql":
                timeouts.append(kwargs["timeout"])
                if raise_timeout:
                    raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
            return routed(argv, **kwargs)
        return run

    def test_sample_query_is_bounded_by_the_remaining_time(self):
        cfg = self.nrql_config()
        cfg["contexts"]["internal"] = [{"key": "i-1", "attributes": {"platform": "iOS"}}]
        cfg["contexts"]["excluded"] = [{"key": "x-1", "attributes": {"platform": "iOS"}}]
        cfg["contexts"]["min_call_interval_seconds"] = 10
        ld = fakes.FakeLd(self.flag(), evaluator=evaluator(0))
        timeouts = []
        code, out = self.run_main(cfg, ld, extra=("--max-seconds", "50"), sleeps=[],
                                  run=self.timed_nrql_run(ld, timeouts, True))
        self.assertEqual(timeouts, [40])
        self.assertEqual(code, 66)
        self.assertFalse(out["complete"])
        self.assertIn("time limit", out["incomplete_reason"])
        self.assertEqual(len(out["internal"]), 1)
        self.assertEqual(len(out["excluded"]), 1)

    def test_initial_flag_read_is_bounded_by_the_time_limit(self):
        ld = fakes.FakeLd(self.flag(), evaluator=evaluator(0))
        timeouts = []
        routed = fakes.routed(ld=ld)

        def run(argv, **kwargs):
            if argv[1] != "contexts":
                timeouts.append(kwargs["timeout"])
                raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
            return routed(argv, **kwargs)

        code, out = self.run_main(self.config(2), ld, extra=("--max-seconds", "7"), run=run)
        self.assertEqual(timeouts, [7])
        self.assertEqual(code, 66)
        self.assertIsNone(out)

    def test_cli_failure_partway_keeps_the_partial_result(self):
        ld = fakes.FakeLd(self.flag(), evaluator=evaluator(0))
        ld.rate_limited_evaluations = {3}
        ld.rate_limit_body = "internal server error from upstream"
        cfg = self.config(20)
        cfg["contexts"]["min_call_interval_seconds"] = 0
        code, out = self.run_main(cfg, ld)
        self.assertEqual(code, 66)
        self.assertFalse(out["complete"])
        self.assertIn("internal server error from upstream", out["incomplete_reason"])
        self.assertEqual(len(out["internal"]), 1)
        self.assertEqual(len(out["excluded"]), 1)
        self.assertEqual(out["evaluated"], 2)

    def test_run_stops_at_its_time_limit_and_prints_partial_result(self):
        sleeps = []
        code, out = self.run_main(self.config(20), fakes.FakeLd(self.flag(), evaluator=evaluator(0)),
                                  extra=("--max-seconds", "5"), sleeps=sleeps)
        self.assertEqual(code, 66)
        self.assertFalse(out["complete"])
        self.assertIn("time limit", out["incomplete_reason"])
        self.assertEqual(len(out["internal"]), 1)
        self.assertEqual(len(out["excluded"]), 1)
        self.assertLess(out["sample"]["n"], 20)
        self.assertLessEqual(sum(sleeps), 5)

    def test_backoff_that_would_pass_the_time_limit_stops_instead(self):
        ld = fakes.FakeLd(self.flag(), evaluator=evaluator(0))
        ld.rate_limited_evaluations = {1, 2}
        cfg = self.config(2)
        cfg["contexts"]["min_call_interval_seconds"] = 0
        sleeps = []
        code, out = self.run_main(cfg, ld, extra=("--max-seconds", "3"), sleeps=sleeps)
        self.assertEqual(code, 66)
        self.assertIn("time limit", out["incomplete_reason"])
        self.assertEqual(sleeps, [2])

    def test_a_call_cannot_run_past_the_time_limit(self):
        ld = fakes.FakeLd(self.flag(), evaluator=evaluator(0))
        timeouts = []
        routed = fakes.routed(ld=ld)

        def run(argv, **kwargs):
            if argv[1:3] == ["contexts", "evaluate-instance"]:
                timeouts.append(kwargs["timeout"])
                if len(timeouts) == 3:
                    raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
            return routed(argv, **kwargs)

        cfg = self.config(5)
        cfg["contexts"]["min_call_interval_seconds"] = 10
        code, out = self.run_main(cfg, ld, extra=("--max-seconds", "50"), run=run)
        self.assertEqual(timeouts, [50, 40, 30])
        self.assertEqual(code, 66)
        self.assertFalse(out["complete"])
        self.assertIn("time limit", out["incomplete_reason"])
        self.assertEqual(out["sample"]["n"], 0)

    def test_internal_and_excluded_are_evaluated_before_the_sample(self):
        ld = fakes.FakeLd(self.flag(), evaluator=evaluator(0))
        self.run_main(self.config(3), ld)
        keys = [json.loads(c[c.index("--data") + 1])["key"] for c in ld.calls if c[1] == "contexts"]
        self.assertEqual(keys[:2], ["i-1", "x-1"])

    def test_other_cli_errors_are_not_retried(self):
        ld = fakes.FakeLd(self.flag(), evaluator=evaluator(0))
        ld.fail_evaluate = (1, "boom")
        sleeps = []
        code, out = self.run_main(self.config(2), ld, sleeps=sleeps)
        self.assertEqual(code, 66)
        self.assertEqual(ld.evaluations, 1)
        self.assertEqual(sleeps, [])

    def test_rate_limit_reported_only_by_status_number_or_phrase_is_retried(self):
        for body in ("HTTP status 429", "Too Many Requests"):
            ld = fakes.FakeLd(self.flag(), evaluator=evaluator(0))
            ld.rate_limited_evaluations = {1}
            ld.rate_limit_body = body
            sleeps = []
            cfg = self.config(1)
            cfg["contexts"]["min_call_interval_seconds"] = 0
            code, out = self.run_main(cfg, ld, sleeps=sleeps)
            self.assertEqual(code, 0, body)
            self.assertEqual(sleeps, [2], body)

    def test_retry_after_hint_is_capped(self):
        ld = fakes.FakeLd(self.flag(), evaluator=evaluator(0))
        ld.rate_limited_evaluations = {1}
        ld.rate_limit_body = "rate_limited Retry-After: 500"
        sleeps = []
        cfg = self.config(1)
        cfg["contexts"]["min_call_interval_seconds"] = 0
        code, out = self.run_main(cfg, ld, sleeps=sleeps)
        self.assertEqual(code, 0, out)
        self.assertEqual(sleeps, [ld_served.MAX_RETRY_AFTER_SECONDS])

    def test_retry_after_hints_exhaust_the_total_backoff_budget(self):
        ld = fakes.FakeLd(self.flag(), evaluator=evaluator(0))
        ld.rate_limited_evaluations = set(range(1, 100))
        ld.rate_limit_body = "rate_limited Retry-After: 500"
        sleeps = []
        cfg = self.config(2)
        cfg["contexts"]["min_call_interval_seconds"] = 0
        code, out = self.run_main(cfg, ld, sleeps=sleeps)
        self.assertEqual(code, 66)
        self.assertFalse(out["complete"])
        self.assertEqual(sleeps, [30, 30])
        self.assertLessEqual(sum(sleeps), ld_served.MAX_TOTAL_BACKOFF_SECONDS)
        self.assertEqual(out["internal"], [])

    def test_sample_override_limits_contexts(self):
        ld = fakes.FakeLd(self.flag(), evaluator=evaluator(2))
        code, out = self.run_main(self.config(), ld, extra=["--sample", "20"])
        self.assertEqual(out["sample"]["considered"], 20)
        self.assertEqual(len([c for c in ld.calls if c[1] == "contexts"]), 22)

    def test_sample_from_nrql_dedupes(self):
        cfg = fakes.example_config()
        cfg["contexts"]["sample"] = {"nrql": "SELECT site, plat FROM T SINCE {since} UNTIL {until} LIMIT MAX",
                                     "account": "main", "key_field": "site",
                                     "attribute_fields": {"platform": "plat"}}
        cfg["contexts"]["sample_size"] = 3
        nr = fakes.FakeNr(lambda q, s, u: [{"site": 1, "plat": "iOS"}, {"site": 1, "plat": "iOS"},
                                           {"site": 2, "plat": "iOS"}, {"site": 3}, {"site": 4}])
        entries = ld_served.sample_entries(cfg, run=fakes.routed(nr=nr), which=lambda n: n, now_ms=T)
        self.assertEqual(entries, [{"key": "1", "attributes": {"platform": "iOS"}},
                                   {"key": "2", "attributes": {"platform": "iOS"}},
                                   {"key": "3", "attributes": {}}])
        self.assertIn(f"SINCE {T - 24 * 3_600_000} UNTIL {T}", nr.queries[0])

    def nrql_config(self):
        cfg = fakes.example_config()
        cfg["contexts"]["sample"] = {"nrql": "SELECT site, plat FROM T SINCE {since} UNTIL {until} LIMIT MAX",
                                     "account": "main", "key_field": "site",
                                     "attribute_fields": {"platform": "plat"}}
        return cfg

    def test_sample_issues_one_query_even_when_the_row_cap_is_hit(self):
        nr = fakes.FakeNr(lambda q, s, u: [{"site": i, "plat": "iOS"} for i in range(5000)])
        entries = ld_served.sample_entries(self.nrql_config(), run=fakes.routed(nr=nr), which=lambda n: n,
                                           now_ms=T, size=50)
        self.assertEqual(len(entries), 50)
        self.assertEqual(len(nr.queries), 1)

    def test_sample_skips_rows_missing_a_required_attribute(self):
        nr = fakes.FakeNr(lambda q, s, u: [{"site": 1}, {"site": 1, "plat": "iOS"}, {"site": 2, "plat": "iOS"}])
        entries = ld_served.sample_entries(self.nrql_config(), run=fakes.routed(nr=nr), which=lambda n: n,
                                           now_ms=T, required={"platform"})
        self.assertEqual([e["key"] for e in entries], ["1", "2"])

    def test_sample_with_no_complete_row_is_usage_error(self):
        nr = fakes.FakeNr(lambda q, s, u: [{"site": 1}, {"site": 2}])
        with self.assertRaises(rm_common.UsageError):
            ld_served.sample_entries(self.nrql_config(), run=fakes.routed(nr=nr), which=lambda n: n,
                                     now_ms=T, required={"platform"})

    def test_main_ignores_a_sampled_row_without_the_rule_attribute(self):
        cfg = self.config()
        cfg["contexts"]["sample"] = self.nrql_config()["contexts"]["sample"]
        cfg["contexts"]["sample_size"] = 5
        flag = fakes.flag_json(fallthrough_pct=100, rules=[fakes.rule(
            "r-ios", variation=1, clauses=[{"attribute": "platform", "op": "in", "values": ["iOS"]}])])
        nr = fakes.FakeNr(lambda q, s, u: [{"site": 0}] + [{"site": i, "plat": "iOS"} for i in range(1, 6)])
        code, out = self.run_main(cfg, fakes.FakeLd(flag, evaluator=lambda c: (c["key"] != "x-1", "FALLTHROUGH", "")),
                                  nr=nr)
        self.assertNotEqual(code, 64)
        self.assertEqual(out["sample"]["n"], 5)


if __name__ == "__main__":
    unittest.main()
