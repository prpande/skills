import contextlib
import io
import json
import pathlib
import tempfile
import unittest
from unittest import mock

import fakes
import nr_gate
import rm_common

H = 3_600_000
T = 1_800_000_000_000
RAW = "SELECT duration, site FROM T WHERE flag = 'on' SINCE {since} UNTIL {until} LIMIT MAX"
AGG = "SELECT count(*) AS value, uniqueCount(x) AS n FROM T WHERE q SINCE {since} UNTIL {until}"


def config(**overrides):
    return fakes.example_config(**overrides)


def query_fn_from(nr):
    def query_fn(query):
        return nr_gate.nrql("0", query, run=nr, cli="newrelic")
    return query_fn


def evaluate(gate, rows, step=10, cfg=None):
    nr = fakes.FakeNr(rows)
    result = nr_gate.evaluate(gate, T, T + H, step_pct=step, config=cfg or config(),
                              query_fn=query_fn_from(nr))
    return result, nr


class RenderTests(unittest.TestCase):
    def test_render_requires_epoch_bounds_and_rejects_facet_timeseries(self):
        self.assertIn(f"SINCE {T} UNTIL {T + H}", nr_gate.render(RAW, T, T + H))
        with self.assertRaises(rm_common.UsageError):
            nr_gate.render("SELECT count(*) FROM T SINCE 1 hour ago", T, T + H)
        with self.assertRaises(rm_common.UsageError):
            nr_gate.render("SELECT count(*) FROM T FACET a TIMESERIES SINCE {since} UNTIL {until}", T, T + H)
        with self.assertRaises(rm_common.UsageError):
            nr_gate.render("SELECT x FROM T WHERE s IN ({sites}) SINCE {since} UNTIL {until}", T, T + H)

    def test_date_or_hour_facet_needs_utc_timezone(self):
        for template in ("SELECT count(*) FROM T FACET hourOf(timestamp) SINCE {since} UNTIL {until} LIMIT 48",
                         "SELECT count(*) FROM T FACET dateOf(timestamp) SINCE {since} UNTIL {until} LIMIT 9"):
            with self.assertRaises(rm_common.UsageError):
                nr_gate.render(template, T, T + H)
            self.assertIn("WITH TIMEZONE 'UTC'",
                          nr_gate.render(template + " WITH TIMEZONE 'UTC'", T, T + H))

    def test_render_fills_sites_and_exclusions(self):
        text = nr_gate.render("SELECT x FROM T WHERE s IN ({sites}) {exclusions} SINCE {since} UNTIL {until}",
                              T, T + H, sites=["1", "o'k"], exclusions="AND NOT (a = 1)")
        self.assertIn("IN ('1', 'o\\'k') AND NOT (a = 1)", text)


class PullTests(unittest.TestCase):
    def test_raw_query_without_limit_max_is_usage_error(self):
        for template in ("SELECT duration FROM T SINCE {since} UNTIL {until}",
                         "SELECT duration FROM T SINCE {since} UNTIL {until} LIMIT 2000"):
            with self.assertRaises(rm_common.UsageError):
                nr_gate.pull_raw(lambda q: [], template, T, T + H)

    def test_pull_raw_splits_at_cap(self):
        def rows(query, since, until):
            return [{"duration": 1}] * (5000 if until - since == H else 3000)

        nr = fakes.FakeNr(rows)
        got, capped = nr_gate.pull_raw(lambda q: nr_gate.nrql("0", q, run=nr, cli="nr"), RAW, T, T + H)
        self.assertEqual(len(got), 6000)
        self.assertFalse(capped)
        self.assertEqual(len(nr.calls), 3)

    def test_pull_raw_capped_at_min_span(self):
        nr = fakes.FakeNr(lambda q, s, u: [{"duration": 1}] * 5000)
        got, capped = nr_gate.pull_raw(lambda q: nr_gate.nrql("0", q, run=nr, cli="nr"), RAW, T, T + H)
        self.assertTrue(capped)
        gate = {"name": "p", "role": "extra", "rule": "max_count", "threshold": 10 ** 9, "account": "main",
                "source": {"kind": "raw", "query": RAW, "value_field": "duration", "stat": "count"}}
        result, _ = evaluate(gate, lambda q, s, u: [{"duration": 1}] * 5000)
        self.assertEqual(result["result"], "thin")

    def test_facet_at_limit_is_thin_unless_ranking(self):
        query = "SELECT count(*) AS value FROM T FACET site LIMIT 3 SINCE {since} UNTIL {until}"
        self.assertTrue(nr_gate.facet_capped([{}] * 3, query))
        self.assertFalse(nr_gate.facet_capped([{}] * 2, query))
        self.assertTrue(nr_gate.facet_capped([{}] * 10, "SELECT count(*) FROM T FACET a SINCE {since} UNTIL {until}"))
        self.assertTrue(nr_gate.facet_capped([{}] * 5000, "SELECT x FROM T FACET a LIMIT MAX SINCE {since} UNTIL {until}"))
        rows = lambda q, s, u: [{"facet": f"s{i}", "value": 1, "n": 100} for i in range(3)]  # noqa: E731
        gate = {"name": "f", "role": "extra", "rule": "max_count", "threshold": 100, "account": "main",
                "source": {"kind": "facet", "query": query}}
        self.assertEqual(evaluate(gate, rows)[0]["result"], "thin")
        gate["source"]["ranking"] = True
        self.assertEqual(evaluate(gate, rows)[0]["result"], "pass")


class RuleTests(unittest.TestCase):
    def agg_gate(self, rule, threshold, min_n=10, **extra):
        return {"name": rule, "role": "extra", "rule": rule, "threshold": threshold, "min_n": min_n,
                "account": "main", "source": {"kind": "aggregate", "query": AGG}, **extra}

    def agg(self, value, n):
        return lambda q, s, u: [{"value": value, "n": n}]

    def test_rules_at_below_above_threshold(self):
        cases = {"max_count": (5, [(5, "pass"), (6, "fail")]),
                 "max_rate": (5, [(5, "pass"), (6, "fail")]),
                 "max_share": (0.5, [(500, "pass"), (600, "fail")]),
                 "min_share": (0.5, [(500, "pass"), (400, "fail")])}
        for rule, (threshold, points) in cases.items():
            for value, expected in points:
                with self.subTest(rule=rule, value=value):
                    result, _ = evaluate(self.agg_gate(rule, threshold), self.agg(value, 1000))
                    self.assertEqual(result["result"], expected, result)
            with self.subTest(rule=rule, short=True):
                result, _ = evaluate(self.agg_gate(rule, threshold), self.agg(1, 9))
                self.assertEqual(result["result"], "short")

    def test_max_count_above_threshold_fails_below_min_n(self):
        result, _ = evaluate(self.agg_gate("max_count", 0, min_n=50), self.agg(1, 4))
        self.assertEqual(result["result"], "fail")
        result, _ = evaluate(self.agg_gate("max_count", 0, min_n=50), self.agg(0, 4))
        self.assertEqual(result["result"], "short")

    def test_min_n_without_source_n_is_usage_error(self):
        with self.assertRaises(rm_common.UsageError):
            evaluate(self.agg_gate("max_rate", 5, min_n=10), lambda q, s, u: [{"value": 1}])
        other = {"kind": "aggregate", "query": AGG.replace("WHERE q", "WHERE c")}
        gate = self.agg_gate("max_ratio_vs_control", 1.5, min_n=10, control=other)
        with self.assertRaises(rm_common.UsageError):
            evaluate(gate, lambda q, s, u: [{"value": 1, "n": 100}] if "WHERE q" in q else [{"value": 1}])

    def test_min_n_source_with_no_rows_is_short_not_a_usage_error(self):
        result, _ = evaluate(self.agg_gate("max_rate", 5, min_n=10), lambda q, s, u: [])
        self.assertEqual(result["result"], "short")

    def test_capped_count_above_threshold_fails_and_otherwise_is_thin(self):
        query = "SELECT count(*) AS value FROM T FACET site LIMIT 3 SINCE {since} UNTIL {until}"
        gate = {"name": "f", "role": "extra", "rule": "max_count", "threshold": 2, "account": "main",
                "source": {"kind": "facet", "query": query}}
        rows = lambda v: (lambda q, s, u: [{"facet": f"s{i}", "value": v} for i in range(3)])  # noqa: E731
        self.assertEqual(evaluate(gate, rows(1))[0]["result"], "fail")
        gate["threshold"] = 3
        self.assertEqual(evaluate(gate, rows(1))[0]["result"], "thin")

    def test_ratio_rules(self):
        for rule, key in (("max_ratio_vs_control", "control"), ("max_ratio_vs_baseline", "baseline")):
            other = {"kind": "aggregate", "query": AGG.replace("WHERE q", "WHERE c"), "offset_hours": 168}

            def rows(q, s, u, flag_value=150):
                return [{"value": flag_value if "WHERE q" in q else 100, "n": 100}]

            gate = self.agg_gate(rule, 1.5, min_n=50, **{key: other})
            with self.subTest(rule=rule):
                self.assertEqual(evaluate(gate, rows)[0]["result"], "pass")
                self.assertEqual(evaluate(gate, lambda q, s, u: rows(q, s, u, 151))[0]["result"], "fail")
                self.assertEqual(evaluate(gate, lambda q, s, u: [{"value": 1, "n": 49}])[0]["result"], "short")

    def test_max_rate_per(self):
        gate = self.agg_gate("max_rate", 5, per=1000)
        result, _ = evaluate(gate, self.agg(6, 1000))
        self.assertEqual(result["value"], 6.0)
        gate = self.agg_gate("max_rate", 5, per=100)
        self.assertEqual(evaluate(gate, self.agg(6, 1000))[0]["value"], 0.6)

    def test_share_threshold_factor_uses_step_and_ceiling(self):
        cfg = config()
        cfg["flag"]["version_ceiling"] = 0.8
        gate = {"name": "vol", "role": "volume", "rule": "min_share", "threshold_factor": 0.8, "min_n": 10,
                "account": "main", "source": {"kind": "aggregate", "query": AGG}}
        self.assertEqual(evaluate(gate, self.agg(150, 1000), step=25, cfg=cfg)[0]["result"], "fail")
        self.assertEqual(evaluate(gate, self.agg(170, 1000), step=25, cfg=cfg)[0]["result"], "pass")

    def test_derived_max_share_allows_for_chance_and_at_least_one_bucket(self):
        gate = {"name": "sites", "role": "cohort", "rule": "max_share", "threshold_factor": 1.5, "min_n": 20,
                "account": "main", "source": {"kind": "aggregate", "query": AGG}}
        for value, n, step, outcome in ((1, 40, 1, "pass"), (2, 40, 1, "pass"), (3, 40, 1, "fail"),
                                        (30, 100, 1, "fail"), (1, 20, 0.1, "pass"), (140, 1000, 10, "pass"),
                                        (200, 1000, 10, "fail")):
            with self.subTest(value=value, n=n, step=step):
                self.assertEqual(evaluate(gate, self.agg(value, n), step=step)[0]["result"], outcome)

    def test_derived_min_share_allows_for_chance(self):
        gate = {"name": "vol", "role": "volume", "rule": "min_share", "threshold_factor": 0.7, "min_n": 200,
                "account": "main", "source": {"kind": "aggregate", "query": AGG}}
        for value, n, step, outcome in ((0, 200, 1, "pass"), (3000, 10000, 50, "fail"),
                                        (4900, 10000, 50, "pass")):
            with self.subTest(value=value, n=n, step=step):
                self.assertEqual(evaluate(gate, self.agg(value, n), step=step)[0]["result"], outcome)

    def test_absolute_share_threshold_has_no_chance_margin(self):
        gate = {"name": "leak", "role": "cohort", "rule": "max_share", "threshold": 0.03, "min_n": 20,
                "account": "main", "source": {"kind": "aggregate", "query": AGG}}
        self.assertEqual(evaluate(gate, self.agg(2, 40), step=1)[0]["result"], "fail")

    def test_baseline_offset_and_site_chunks(self):
        sites = [str(i) for i in range(600)]

        def rows(q, s, u):
            if "IN (" in q:
                return [{"duration": 100}] * 60
            return [{"duration": 120, "site": site} for site in sites]

        gate = {"name": "p95", "role": "latency", "rule": "max_ratio_vs_baseline", "threshold": 1.5,
                "min_n": 50, "account": "main",
                "source": {"kind": "raw", "query": RAW, "value_field": "duration", "stat": "p95",
                           "sites_field": "site"},
                "baseline": {"kind": "raw", "query": "SELECT duration FROM T WHERE site IN ({sites}) "
                                                     "SINCE {since} UNTIL {until} LIMIT MAX",
                             "value_field": "duration", "stat": "p95", "offset_hours": 168}}
        result, nr = evaluate(gate, rows)
        baseline_queries = [q for q in nr.queries if "IN (" in q]
        self.assertEqual(len(baseline_queries), 3)
        self.assertTrue(all(f"SINCE {T - 168 * H} UNTIL {T + H - 168 * H}" in q for q in baseline_queries))
        self.assertEqual(result["result"], "pass")
        self.assertAlmostEqual(result["value"], 1.2)

    def test_stat(self):
        values = list(range(1, 101))
        self.assertEqual(nr_gate.stat(values, "p95"), 95)
        self.assertEqual(nr_gate.stat(values, "p50"), 50)
        self.assertEqual(nr_gate.stat(values, "count"), 100)
        self.assertEqual(nr_gate.stat([1, 3], "mean"), 2)
        self.assertIsNone(nr_gate.stat([], "p95"))


class HardTests(unittest.TestCase):
    FACET = "SELECT count(*) AS value FROM T WHERE status = 500 {exclusions} FACET site LIMIT MAX SINCE {since} UNTIL {until}"
    TOTAL = "SELECT count(*) AS value FROM T WHERE flag SINCE {since} UNTIL {until}"

    def gate(self):
        return {"name": "500s", "role": "errors", "rule": "max_count", "threshold": 0, "min_n": 0,
                "account": "main", "source": {"kind": "facet", "query": self.FACET},
                "n_source": {"kind": "aggregate", "query": self.TOTAL}}

    def rows(self, per_site, total=100000, excluded=0):
        def rows(q, s, u):
            if "status = 500" not in q:
                return [{"value": total}]
            if "AND (" in q:
                return [{"facet": "x", "value": excluded}]
            return [{"facet": site, "value": v} for site, v in per_site.items()]
        return rows

    def test_errors_one_site_trip_two_sites_hard(self):
        result, _ = evaluate(self.gate(), self.rows({"s1": 1}))
        self.assertEqual(result["result"], "fail")
        self.assertFalse(result["hard"])
        result, _ = evaluate(self.gate(), self.rows({"s1": 1, "s2": 1}))
        self.assertTrue(result["hard"])
        result, _ = evaluate(self.gate(), self.rows({"s1": 200}))
        self.assertTrue(result["hard"])
        result, _ = evaluate(self.gate(), self.rows({}))
        self.assertEqual(result["result"], "pass")

    def test_exclusions_listed_with_counts(self):
        cfg = config(exclusions=[{"where": "error.message LIKE '%down%'", "reason": "downstream outage",
                                  "evidence": "same error on routes without the flag"}])
        result, nr = evaluate(self.gate(), self.rows({"s1": 1}, excluded=7), cfg=cfg)
        main_query = next(q for q in nr.queries if "status = 500" in q and "AND NOT" in q)
        self.assertIn("AND NOT (error.message LIKE '%down%')", main_query)
        self.assertEqual(result["excluded"], [{"reason": "downstream outage", "count": 7}])

    def test_exclusions_without_placeholder_is_usage_error(self):
        cfg = config(exclusions=[{"where": "a = 1", "reason": "r", "evidence": "e"}])
        gate = self.gate()
        gate["source"]["query"] = self.FACET.replace("{exclusions} ", "")
        with self.assertRaises(rm_common.UsageError):
            evaluate(gate, self.rows({"s1": 1}), cfg=cfg)

    def test_errors_rows_missing_value_alias_is_usage_error(self):
        def rows(q, s, u):
            return [{"facet": "s1", "count": 3}] if "status = 500" in q else [{"value": 100000}]
        with self.assertRaises(rm_common.UsageError):
            evaluate(self.gate(), rows)

    def test_facet_extra_missing_value_alias_is_usage_error(self):
        gate = {"name": "share", "role": "extra", "rule": "max_share", "threshold": 0.5, "account": "main",
                "source": {"kind": "facet",
                           "query": "SELECT filter(count(*), WHERE bad) AS mismatches, count(*) AS n FROM T "
                                    "FACET site LIMIT 50 SINCE {since} UNTIL {until}"}}
        with self.assertRaises(rm_common.UsageError):
            evaluate(gate, lambda q, s, u: [{"facet": "s1", "mismatches": 80, "n": 100}])

    def test_denominator_unavailable_keeps_site_based_hard(self):
        nr = fakes.FakeNr(self.rows({"s1": 1, "s2": 1}))
        nr.fail_on = "WHERE flag"
        result = nr_gate.evaluate(self.gate(), T, T + H, step_pct=10, config=config(), query_fn=query_fn_from(nr))
        self.assertTrue(result["hard"])
        self.assertEqual(result["result"], "fail")
        self.assertIsNone(result["n"])
        self.assertIn("unknown", result["detail"])

    def test_denominator_rejected_keeps_site_based_hard(self):
        rows = self.rows({"s1": 1, "s2": 1})

        def query_fn(query):
            if "WHERE flag" in query:
                raise rm_common.UsageError("newrelic rejected the query")
            return rows(query, T, T + H)
        result = nr_gate.evaluate(self.gate(), T, T + H, step_pct=10, config=config(), query_fn=query_fn)
        self.assertTrue(result["hard"])
        self.assertEqual(result["result"], "fail")
        self.assertIsNone(result["n"])
        self.assertIn("unknown", result["detail"])

    def test_denominator_rejected_without_hard_is_usage_error(self):
        rows = self.rows({})

        def query_fn(query):
            if "WHERE flag" in query:
                raise rm_common.UsageError("newrelic rejected the query")
            return rows(query, T, T + H)
        with self.assertRaises(rm_common.UsageError):
            nr_gate.evaluate(self.gate(), T, T + H, step_pct=10, config=config(), query_fn=query_fn)

    def test_denominator_unavailable_without_hard_is_unavailable(self):
        nr = fakes.FakeNr(self.rows({}))
        nr.fail_on = "WHERE flag"
        with self.assertRaises(rm_common.Unavailable):
            nr_gate.evaluate(self.gate(), T, T + H, step_pct=10, config=config(), query_fn=query_fn_from(nr))

    def test_denominator_rejected_with_countable_errors_over_threshold_still_fails(self):
        rows = self.rows({"s1": 1})

        def query_fn(query):
            if "WHERE flag" in query:
                raise rm_common.UsageError("newrelic rejected the query")
            return rows(query, T, T + H)
        result = nr_gate.evaluate(self.gate(), T, T + H, step_pct=10, config=config(), query_fn=query_fn)
        self.assertEqual(result["result"], "fail")
        self.assertFalse(result["hard"])
        self.assertIsNone(result["n"])
        self.assertIn("rejected", result["detail"])

    def test_denominator_unavailable_with_countable_errors_over_threshold_still_fails(self):
        nr = fakes.FakeNr(self.rows({"s1": 1}))
        nr.fail_on = "WHERE flag"
        result = nr_gate.evaluate(self.gate(), T, T + H, step_pct=10, config=config(), query_fn=query_fn_from(nr))
        self.assertEqual(result["result"], "fail")
        self.assertFalse(result["hard"])
        self.assertIsNone(result["n"])
        self.assertIn("unavailable", result["detail"])

    def test_errors_source_without_facet_is_usage_error(self):
        def rows(q, s, u):
            return [{"value": 3}] if "status = 500" in q else [{"value": 100000}]
        with self.assertRaises(rm_common.UsageError):
            evaluate(self.gate(), rows)

    def pooled_evaluate(self, gate, rows, cfg=None):
        nr = fakes.FakeNr(rows)
        return nr_gate.evaluate(gate, T, T + H, step_pct=10, config=cfg or config(),
                                query_fn=query_fn_from(nr), pooled=True, now_ms=T + H)

    def test_pooled_errors_ignore_summed_count_and_sites(self):
        gate = dict(self.gate(), min_n=50)
        result = self.pooled_evaluate(gate, self.rows({"site-a": 1, "site-b": 1}, total=60))
        self.assertEqual(result["result"], "pass")
        self.assertFalse(result["hard"])

    def test_pooled_errors_rate_above_max_with_enough_rows_is_hard(self):
        result = self.pooled_evaluate(self.gate(), self.rows({"s1": 2}, total=1000))
        self.assertTrue(result["hard"])
        self.assertEqual(result["result"], "fail")
        result = self.pooled_evaluate(self.gate(), self.rows({"s1": 2}, total=999))
        self.assertFalse(result["hard"])

    def test_pooled_max_count_gate_is_not_judged(self):
        gate = {"name": "c", "role": "extra", "rule": "max_count", "threshold": 0, "min_n": 0, "account": "main",
                "source": {"kind": "aggregate", "query": AGG}}
        result = self.pooled_evaluate(gate, lambda q, s, u: [{"value": 9, "n": 100}])
        self.assertEqual(result["result"], "pass")
        self.assertIn("per window", result["detail"])

    def test_pooled_main_reports_pooled(self):
        nr = fakes.FakeNr(lambda q, s, u: [{"value": 1, "n": 10}])
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "config.json"
            path.write_text(json.dumps(VerdictAndMainTests().two_gates()), encoding="utf-8")
            out = io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()), \
                    mock.patch.object(nr_gate.time, "time", return_value=(T + H) / 1000):
                code = nr_gate.main(["--config", str(path), "--since", str(T), "--until", str(T + H),
                                     "--step", "10", "--pooled"], run=fakes.routed(nr=nr),
                                    which=lambda n: "newrelic")
        self.assertEqual(code, 0)
        self.assertTrue(json.loads(out.getvalue())["pooled"])

    def test_pooled_baseline_before_retention_is_short_without_querying(self):
        other = {"kind": "aggregate", "query": AGG.replace("WHERE q", "WHERE c"), "offset_hours": 240}
        gate = {"name": "r", "role": "extra", "rule": "max_ratio_vs_baseline", "threshold": 1.5, "min_n": 10,
                "account": "main", "source": {"kind": "aggregate", "query": AGG}, "baseline": other}
        nr = fakes.FakeNr(lambda q, s, u: [{"value": 1, "n": 100}])
        result = nr_gate.evaluate(gate, T, T + H, step_pct=10, config=config(), query_fn=query_fn_from(nr),
                                  pooled=True, now_ms=T + H)
        self.assertEqual(result["result"], "short")
        self.assertIn("retention", result["detail"])
        self.assertEqual(nr.calls, [])
        wide = config()
        wide["newrelic"]["retention_days"] = 30
        result = nr_gate.evaluate(gate, T, T + H, step_pct=10, config=wide, query_fn=query_fn_from(nr),
                                  pooled=True, now_ms=T + H)
        self.assertEqual(result["result"], "pass")

    def test_pooled_errors_span_before_retention_is_short_not_empty_or_clean(self):
        nr = fakes.FakeNr(self.rows({}))
        result = nr_gate.evaluate(self.gate(), T, T + H, step_pct=10, config=config(), query_fn=query_fn_from(nr),
                                  pooled=True, now_ms=T + 9 * rm_common.DAY)
        self.assertEqual(result["result"], "short")
        self.assertIn("pooled span starts before newrelic retention (8 days)", result["detail"])
        self.assertEqual(nr.calls, [])
        self.assertEqual(nr_gate.verdict([result]), "short")

    def test_pooled_wrong_host_span_before_retention_is_short(self):
        gate = {"name": "host", "role": "wrong_host", "min_n": 0, "account": "main",
                "source": {"kind": "facet", "query": "SELECT filter(count(*), WHERE bad) AS value, count(*) AS n "
                                                     "FROM T FACET host LIMIT MAX SINCE {since} UNTIL {until}"}}
        nr = fakes.FakeNr(lambda q, s, u: [])
        result = nr_gate.evaluate(gate, T, T + H, step_pct=10, config=config(), query_fn=query_fn_from(nr),
                                  pooled=True, now_ms=T + 9 * rm_common.DAY)
        self.assertEqual(result["result"], "short")
        self.assertEqual(nr.calls, [])
        self.assertEqual(nr_gate.verdict([result]), "short")

    def test_non_pooled_errors_with_old_since_still_queries(self):
        nr = fakes.FakeNr(self.rows({}))
        result = nr_gate.evaluate(self.gate(), T, T + H, step_pct=10, config=config(), query_fn=query_fn_from(nr),
                                  now_ms=T + 9 * rm_common.DAY)
        self.assertEqual(result["result"], "pass")
        self.assertTrue(nr.calls)

    def exclusion_cfg(self):
        return config(exclusions=[{"where": "a = 1", "reason": "r", "evidence": "e"}])

    def test_exclusion_count_unavailable_keeps_hard_verdict(self):
        nr = fakes.FakeNr(self.rows({"s1": 1, "s2": 1}))
        nr.fail_on = "AND (a = 1)"
        result = nr_gate.evaluate(self.gate(), T, T + H, step_pct=10, config=self.exclusion_cfg(),
                                  query_fn=query_fn_from(nr))
        self.assertTrue(result["hard"])
        self.assertEqual(result["result"], "fail")
        self.assertIsNone(result["excluded"][0]["count"])
        self.assertIn("unavailable", result["excluded"][0]["error"])

    def test_exclusion_count_rejected_keeps_hard_verdict(self):
        rows = self.rows({"s1": 1, "s2": 1})

        def query_fn(query):
            if "AND (a = 1)" in query:
                raise rm_common.UsageError("newrelic rejected the query")
            return rows(query, T, T + H)
        result = nr_gate.evaluate(self.gate(), T, T + H, step_pct=10, config=self.exclusion_cfg(),
                                  query_fn=query_fn)
        self.assertTrue(result["hard"])
        self.assertEqual(result["result"], "fail")
        self.assertIsNone(result["excluded"][0]["count"])
        self.assertIn("rejected", result["excluded"][0]["error"])

    def test_failed_exclusion_query_on_a_count_trip_that_is_not_hard_is_still_a_trip(self):
        for problem in ("unavailable", "rejected"):
            with self.subTest(problem):
                rows = self.rows({"s1": 1}, total=500)

                def query_fn(query):
                    if "AND (a = 1)" in query:
                        raise (rm_common.Unavailable if problem == "unavailable" else rm_common.UsageError)("boom")
                    return rows(query, T, T + H)
                result = nr_gate.evaluate(self.gate(), T, T + H, step_pct=10, config=self.exclusion_cfg(),
                                          query_fn=query_fn)
                self.assertEqual(result["result"], "fail")
                self.assertFalse(result["hard"])
                self.assertEqual(nr_gate.verdict([result]), "trip")
                self.assertIsNone(result["excluded"][0]["count"])
                self.assertIn(problem, result["excluded"][0]["error"])

    def test_exclusion_count_rejected_without_hard_is_usage_error(self):
        rows = self.rows({})

        def query_fn(query):
            if "AND (a = 1)" in query:
                raise rm_common.UsageError("newrelic rejected the query")
            return rows(query, T, T + H)
        with self.assertRaises(rm_common.UsageError):
            nr_gate.evaluate(self.gate(), T, T + H, step_pct=10, config=self.exclusion_cfg(),
                             query_fn=query_fn)

    def test_exclusion_count_unavailable_without_hard_is_unavailable(self):
        nr = fakes.FakeNr(self.rows({}))
        nr.fail_on = "AND (a = 1)"
        with self.assertRaises(rm_common.Unavailable):
            nr_gate.evaluate(self.gate(), T, T + H, step_pct=10, config=self.exclusion_cfg(),
                             query_fn=query_fn_from(nr))

    OLD_FACET = "SELECT count(*) AS value FROM T WHERE status = 500 AND oldpath {exclusions} FACET site LIMIT MAX SINCE {since} UNTIL {until}"
    OLD_TOTAL = "SELECT count(*) AS value FROM T WHERE oldtotal SINCE {since} UNTIL {until}"

    def old_gate(self):
        gate = self.gate()
        gate["old_path"] = {"source": {"kind": "facet", "query": self.OLD_FACET},
                            "n_source": {"kind": "aggregate", "query": self.OLD_TOTAL}}
        return gate

    def old_rows(self, flag_sites, old_sites, old_total=100000, total=100000):
        flag = self.rows(flag_sites, total=total)

        def rows(q, s, u):
            if "oldtotal" in q:
                return [{"value": old_total}]
            if "oldpath" in q:
                return [{"facet": site, "value": v} for site, v in old_sites.items()]
            return flag(q, s, u)
        return rows

    def old_queries(self, nr):
        return [q for q in nr.queries if "oldpath" in q or "oldtotal" in q]

    def test_old_path_with_same_errors_downgrades_hard_to_trip(self):
        result, _ = evaluate(self.old_gate(), self.old_rows({"s1": 1, "s2": 1}, {"o1": 3, "o2": 2}))
        self.assertEqual(result["result"], "fail")
        self.assertFalse(result["hard"])
        self.assertEqual(nr_gate.verdict([result]), "trip")
        self.assertEqual(result["outage"], {"old_count": 5, "old_sites": ["o1", "o2"], "old_total": 100000,
                                            "old_rate_pct": 0.005, "flag_rate_pct": 0.002, "downgraded": True})
        self.assertIn("old path shows the same errors: 5 at 2 sites, 0.005% of 100000 rows, "
                      "so this looks like a wider outage, not the flag", result["detail"])

    def test_old_path_total_at_its_limit_stays_hard(self):
        gate = self.old_gate()
        gate["old_path"]["n_source"] = {"kind": "facet", "query": self.OLD_TOTAL.replace(
            "SINCE", "FACET site LIMIT 2 SINCE")}
        old = self.old_rows({"s1": 1, "s2": 1}, {"o1": 3, "o2": 2})

        def rows(q, s, u):
            return [{"facet": "a", "value": 50000}, {"facet": "b", "value": 50000}] if "oldtotal" in q else old(q, s, u)
        result, _ = evaluate(gate, rows)
        self.assertTrue(result["hard"])
        self.assertFalse(result["outage"]["downgraded"])
        self.assertIn("LIMIT", result["outage"]["error"])
        self.assertIn("hard stands", result["detail"])

    def test_old_path_errors_at_their_limit_stay_hard(self):
        gate = self.old_gate()
        gate["old_path"]["source"]["query"] = self.OLD_FACET.replace("LIMIT MAX", "LIMIT 2")
        result, _ = evaluate(gate, self.old_rows({"s1": 1, "s2": 1}, {"o1": 3, "o2": 2}))
        self.assertTrue(result["hard"])
        self.assertIn("LIMIT", result["outage"]["error"])

    def test_capped_flag_path_count_is_not_compared_with_the_old_path(self):
        gate = self.old_gate()
        gate["source"]["query"] = self.FACET.replace("LIMIT MAX", "LIMIT 2")
        result, nr = evaluate(gate, self.old_rows({"s1": 1, "s2": 1}, {"o1": 3, "o2": 2}))
        self.assertTrue(result["hard"])
        self.assertFalse(result["outage"]["downgraded"])
        self.assertIn("LIMIT", result["outage"]["error"])
        self.assertEqual(self.old_queries(nr), [])

    def test_downgraded_window_at_or_under_the_threshold_is_still_a_trip(self):
        gate = self.old_gate()
        gate["threshold"] = 10
        result, _ = evaluate(gate, self.old_rows({"s1": 1, "s2": 1}, {"o1": 3, "o2": 2}))
        self.assertEqual(result["result"], "fail")
        self.assertEqual(nr_gate.verdict([result]), "trip")

    def test_old_path_below_half_the_flag_rate_stays_hard(self):
        result, _ = evaluate(self.old_gate(), self.old_rows({"s1": 1, "s2": 1}, {"o1": 1, "o2": 1}, old_total=1_000_000))
        self.assertTrue(result["hard"])
        self.assertEqual(nr_gate.verdict([result]), "hard")
        self.assertFalse(result["outage"]["downgraded"])
        self.assertIn("old path checked: not a wider outage", result["detail"])

    def test_old_path_errors_at_one_site_stays_hard(self):
        result, _ = evaluate(self.old_gate(), self.old_rows({"s1": 1, "s2": 1}, {"o1": 50}))
        self.assertTrue(result["hard"])
        self.assertFalse(result["outage"]["downgraded"])

    def test_old_path_query_unavailable_stays_hard(self):
        nr = fakes.FakeNr(self.old_rows({"s1": 1, "s2": 1}, {"o1": 3, "o2": 2}))
        nr.fail_on = "oldpath"
        result = nr_gate.evaluate(self.old_gate(), T, T + H, step_pct=10, config=config(), query_fn=query_fn_from(nr))
        self.assertTrue(result["hard"])
        self.assertFalse(result["outage"]["downgraded"])
        self.assertIn("unavailable", result["outage"]["error"])
        self.assertIn("old path query unavailable", result["detail"])
        self.assertIn("hard stands", result["detail"])

    def test_old_path_query_rejected_stays_hard(self):
        rows = self.old_rows({"s1": 1, "s2": 1}, {"o1": 3, "o2": 2})

        def query_fn(query):
            if "oldtotal" in query:
                raise rm_common.UsageError("newrelic rejected the query")
            return rows(query, T, T + H)
        result = nr_gate.evaluate(self.old_gate(), T, T + H, step_pct=10, config=config(), query_fn=query_fn)
        self.assertTrue(result["hard"])
        self.assertIn("rejected", result["outage"]["error"])
        self.assertIn("old path query rejected", result["detail"])

    def test_old_path_with_unknown_flag_path_total_stays_hard(self):
        nr = fakes.FakeNr(self.old_rows({"s1": 1, "s2": 1}, {"o1": 3, "o2": 2}))
        nr.fail_on = "WHERE flag"
        result = nr_gate.evaluate(self.old_gate(), T, T + H, step_pct=10, config=config(), query_fn=query_fn_from(nr))
        self.assertTrue(result["hard"])
        self.assertFalse(result["outage"]["downgraded"])

    def test_old_path_is_not_queried_when_pooled(self):
        nr = fakes.FakeNr(self.old_rows({"s1": 1, "s2": 1}, {"o1": 3, "o2": 2}, total=1_000_000))
        result = nr_gate.evaluate(self.old_gate(), T, T + H, step_pct=10, config=config(), query_fn=query_fn_from(nr),
                                  pooled=True, now_ms=T + H)
        self.assertEqual(self.old_queries(nr), [])
        self.assertNotIn("outage", result)

    def test_old_path_is_not_queried_when_window_is_not_hard(self):
        result, nr = evaluate(self.old_gate(), self.old_rows({"s1": 1}, {"o1": 3, "o2": 2}))
        self.assertFalse(result["hard"])
        self.assertEqual(self.old_queries(nr), [])
        self.assertNotIn("outage", result)

    def test_gate_without_old_path_runs_no_old_path_query(self):
        result, nr = evaluate(self.gate(), self.old_rows({"s1": 1, "s2": 1}, {"o1": 3, "o2": 2}))
        self.assertTrue(result["hard"])
        self.assertEqual(self.old_queries(nr), [])
        self.assertNotIn("outage", result)

    def test_old_path_source_gets_the_exclusions_clause(self):
        cfg = self.exclusion_cfg()
        _, nr = evaluate(self.old_gate(), self.old_rows({"s1": 1, "s2": 1}, {"o1": 3, "o2": 2}), cfg=cfg)
        self.assertIn("AND NOT (a = 1)", next(q for q in nr.queries if "oldpath" in q))

    def test_downgraded_window_with_failing_exclusion_query_is_still_a_trip(self):
        nr = fakes.FakeNr(self.old_rows({"s1": 1, "s2": 1}, {"o1": 3, "o2": 2}))
        nr.fail_on = "AND (a = 1)"
        result = nr_gate.evaluate(self.old_gate(), T, T + H, step_pct=10, config=self.exclusion_cfg(),
                                  query_fn=query_fn_from(nr))
        self.assertTrue(result["outage"]["downgraded"])
        self.assertFalse(result["hard"])
        self.assertEqual(nr_gate.verdict([result]), "trip")
        self.assertIsNone(result["excluded"][0]["count"])

    DOWN = "SELECT count(*) AS value, count(*) AS n FROM Span WHERE downstreamq FACET caller LIMIT 50 SINCE {since} UNTIL {until}"

    def down_gate(self, min_n=100, query=None, old_path=False):
        gate = self.old_gate() if old_path else self.gate()
        gate["downstream"] = [{"name": "ledger", "self": ["us", "us-canary"], "min_n": min_n,
                               "source": {"kind": "facet", "query": query or self.DOWN}}]
        return gate

    def down_rows(self, callers, flag_sites=None, old_sites=None, old_total=100000):
        base = self.old_rows(flag_sites or {"s1": 1, "s2": 1}, old_sites or {}, old_total=old_total)

        def rows(q, s, u):
            if "downstreamq" in q:
                return [{"facet": c, "value": v, "n": n} for c, (v, n) in callers.items()]
            return base(q, s, u)
        return rows

    def down_queries(self, nr):
        return [q for q in nr.queries if "downstreamq" in q]

    def test_downstream_other_callers_at_half_our_rate_downgrades_to_trip(self):
        callers = {"us": (2, 1000), "us-canary": (0, 1000), "billing": (30, 10000), "web": (30, 10000)}
        result, _ = evaluate(self.down_gate(), self.down_rows(callers))
        self.assertEqual(result["result"], "fail")
        self.assertFalse(result["hard"])
        self.assertEqual(nr_gate.verdict([result]), "trip")
        self.assertTrue(result["outage"]["downgraded"])
        self.assertEqual(result["outage"]["downstream"], [{
            "name": "ledger", "our_errors": 2, "our_n": 2000, "our_rate_pct": 0.1,
            "other_errors": 60, "other_n": 20000, "other_rate_pct": 0.3, "downgraded": True}])
        self.assertIn("; downstream ledger: other callers at 0.300% of 20000 calls vs ours 0.100%, "
                      "looks like a wider outage", result["detail"])

    def capped_total_gate(self, gate):
        gate["n_source"] = {"kind": "facet", "query": self.TOTAL.replace("SINCE", "FACET site LIMIT 2 SINCE")}
        return gate

    def capped_total_rows(self, base):
        def rows(q, s, u):
            if "WHERE flag" in q:
                return [{"facet": "a", "value": 400}, {"facet": "b", "value": 400}]
            return base(q, s, u)
        return rows

    def test_capped_flag_path_total_keeps_hard_and_blocks_the_outage_downgrade(self):
        gate = self.capped_total_gate(self.old_gate())
        result, _ = evaluate(gate, self.capped_total_rows(self.old_rows({"s1": 1, "s2": 1}, {"o1": 3, "o2": 2})))
        self.assertTrue(result["hard"])
        self.assertIsNone(result["n"])
        self.assertFalse(result["outage"]["downgraded"])
        self.assertIn("LIMIT", result["detail"])

    def test_pooled_capped_flag_path_total_is_thin_not_clean(self):
        gate = self.capped_total_gate(self.gate())
        result = self.pooled_evaluate(gate, self.capped_total_rows(self.rows({"s1": 1})))
        self.assertEqual(result["result"], "thin")
        self.assertEqual(nr_gate.verdict([result]), "thin")

    def test_unknown_flag_path_total_is_not_compared_downstream(self):
        nr = fakes.FakeNr(self.down_rows({"us": (2, 1000), "billing": (30, 10000)}))
        nr.fail_on = "WHERE flag"
        result = nr_gate.evaluate(self.down_gate(), T, T + H, step_pct=10, config=config(), query_fn=query_fn_from(nr))
        self.assertTrue(result["hard"])
        entry = result["outage"]["downstream"][0]
        self.assertFalse(entry["downgraded"])
        self.assertIn("total is unknown", entry["error"])
        self.assertEqual(self.down_queries(nr), [])

    def test_capped_flag_path_count_is_not_compared_downstream(self):
        gate = self.down_gate()
        gate["source"]["query"] = self.FACET.replace("LIMIT MAX", "LIMIT 2")
        callers = {"us": (2, 1000), "billing": (30, 10000)}
        result, nr = evaluate(gate, self.down_rows(callers))
        self.assertTrue(result["hard"])
        entry = result["outage"]["downstream"][0]
        self.assertFalse(entry["downgraded"])
        self.assertIn("LIMIT", entry["error"])
        self.assertEqual(self.down_queries(nr), [])

    def test_downstream_failures_too_few_to_explain_the_flag_errors_stay_hard(self):
        callers = {"us": (1, 10000), "billing": (1, 10000)}
        result, _ = evaluate(self.down_gate(), self.down_rows(callers, flag_sites={"s1": 5000, "s2": 5000}))
        self.assertTrue(result["hard"])
        self.assertEqual(nr_gate.verdict([result]), "hard")
        self.assertFalse(result["outage"]["downstream"][0]["downgraded"])

    def test_downstream_other_callers_below_half_our_rate_stays_hard(self):
        callers = {"us": (10, 1000), "billing": (1, 10000)}
        result, _ = evaluate(self.down_gate(), self.down_rows(callers))
        self.assertTrue(result["hard"])
        self.assertEqual(nr_gate.verdict([result]), "hard")
        self.assertFalse(result["outage"]["downgraded"])
        self.assertFalse(result["outage"]["downstream"][0]["downgraded"])
        self.assertIn("; downstream ledger: not a wider outage", result["detail"])

    def test_downstream_other_callers_below_min_n_stays_hard(self):
        callers = {"us": (2, 1000), "billing": (5, 50)}
        result, _ = evaluate(self.down_gate(min_n=100), self.down_rows(callers))
        self.assertTrue(result["hard"])

    def test_downstream_with_no_self_rows_stays_hard(self):
        result, _ = evaluate(self.down_gate(), self.down_rows({"billing": (50, 10000)}))
        self.assertTrue(result["hard"])
        self.assertFalse(result["outage"]["downstream"][0]["downgraded"])

    def test_downstream_other_callers_without_errors_stays_hard(self):
        result, _ = evaluate(self.down_gate(), self.down_rows({"us": (2, 1000), "billing": (0, 10000)}))
        self.assertTrue(result["hard"])

    def test_downstream_query_unavailable_stays_hard(self):
        nr = fakes.FakeNr(self.down_rows({"us": (2, 1000), "billing": (50, 10000)}))
        nr.fail_on = "downstreamq"
        result = nr_gate.evaluate(self.down_gate(), T, T + H, step_pct=10, config=config(), query_fn=query_fn_from(nr))
        self.assertTrue(result["hard"])
        entry = result["outage"]["downstream"][0]
        self.assertFalse(entry["downgraded"])
        self.assertIn("unavailable", entry["error"])
        self.assertIn("; downstream ledger: query unavailable", result["detail"])

    def test_downstream_query_rejected_stays_hard(self):
        rows = self.down_rows({"us": (2, 1000), "billing": (50, 10000)})

        def query_fn(query):
            if "downstreamq" in query:
                raise rm_common.UsageError("newrelic rejected the query")
            return rows(query, T, T + H)
        result = nr_gate.evaluate(self.down_gate(), T, T + H, step_pct=10, config=config(), query_fn=query_fn)
        self.assertTrue(result["hard"])
        self.assertIn("rejected", result["outage"]["downstream"][0]["error"])

    def test_downstream_capped_facet_stays_hard(self):
        query = self.DOWN.replace("LIMIT 50", "LIMIT 2")
        callers = {"us": (2, 1000), "billing": (50, 10000)}
        result, _ = evaluate(self.down_gate(query=query), self.down_rows(callers))
        self.assertTrue(result["hard"])
        entry = result["outage"]["downstream"][0]
        self.assertFalse(entry["downgraded"])
        self.assertIn("LIMIT", entry["error"])

    def test_downstream_downgrades_when_old_path_says_no(self):
        callers = {"us": (2, 1000), "billing": (30, 10000)}
        result, _ = evaluate(self.down_gate(old_path=True), self.down_rows(callers, old_sites={"o1": 1}))
        self.assertFalse(result["hard"])
        self.assertEqual(nr_gate.verdict([result]), "trip")
        self.assertTrue(result["outage"]["downgraded"])
        self.assertEqual(result["outage"]["old_sites"], ["o1"])
        self.assertTrue(result["outage"]["downstream"][0]["downgraded"])

    def test_old_path_downgrades_when_downstream_says_no(self):
        callers = {"us": (10, 1000), "billing": (1, 10000)}
        result, _ = evaluate(self.down_gate(old_path=True), self.down_rows(callers, old_sites={"o1": 3, "o2": 2}))
        self.assertFalse(result["hard"])
        self.assertTrue(result["outage"]["downgraded"])
        self.assertFalse(result["outage"]["downstream"][0]["downgraded"])

    def test_downstream_not_queried_when_pooled(self):
        callers = {"us": (2, 1000), "billing": (30, 10000)}
        nr = fakes.FakeNr(self.down_rows(callers, flag_sites={"s1": 1, "s2": 1}))
        result = nr_gate.evaluate(self.down_gate(), T, T + H, step_pct=10, config=config(), query_fn=query_fn_from(nr),
                                  pooled=True, now_ms=T + H)
        self.assertEqual(self.down_queries(nr), [])
        self.assertNotIn("outage", result)

    def test_downstream_not_queried_when_window_is_not_hard(self):
        callers = {"us": (2, 1000), "billing": (30, 10000)}
        result, nr = evaluate(self.down_gate(), self.down_rows(callers, flag_sites={"s1": 1}))
        self.assertFalse(result["hard"])
        self.assertEqual(self.down_queries(nr), [])
        self.assertNotIn("outage", result)

    def test_downgraded_by_downstream_with_failing_exclusion_query_is_still_a_trip(self):
        nr = fakes.FakeNr(self.down_rows({"us": (2, 1000), "billing": (30, 10000)}))
        nr.fail_on = "AND (a = 1)"
        result = nr_gate.evaluate(self.down_gate(), T, T + H, step_pct=10, config=self.exclusion_cfg(),
                                  query_fn=query_fn_from(nr))
        self.assertEqual(nr_gate.verdict([result]), "trip")
        self.assertIsNone(result["excluded"][0]["count"])

    def test_wrong_host_hard(self):
        gate = {"name": "host", "role": "wrong_host", "min_n": 20, "account": "main",
                "source": {"kind": "facet",
                           "query": "SELECT filter(count(*), WHERE bad) AS value, count(*) AS n FROM T "
                                    "FACET host LIMIT 50 SINCE {since} UNTIL {until}"}}
        result, _ = evaluate(gate, lambda q, s, u: [{"facet": "h1", "value": 12, "n": 20}])
        self.assertTrue(result["hard"])
        result, _ = evaluate(gate, lambda q, s, u: [{"facet": "h1", "value": 6, "n": 10}])
        self.assertFalse(result["hard"])
        self.assertEqual(result["result"], "thin")
        result, _ = evaluate(gate, lambda q, s, u: [{"facet": "h1", "value": 1, "n": 100}])
        self.assertEqual(result["result"], "pass")

    WRONG_HOST_GATE = {"name": "host", "role": "wrong_host", "min_n": 20, "account": "main",
                       "source": {"kind": "facet",
                                  "query": "SELECT filter(count(*), WHERE bad) AS value, count(*) AS n FROM T "
                                           "FACET host LIMIT 50 SINCE {since} UNTIL {until}"}}

    def test_wrong_host_pass_reports_every_host_and_the_worst_share(self):
        rows = [{"facet": "host-a", "value": 1, "n": 43717}, {"facet": "host-b", "value": 0, "n": 28183}]
        result, _ = evaluate(self.WRONG_HOST_GATE, lambda q, s, u: rows)
        self.assertEqual(result["result"], "pass")
        self.assertEqual(result["value"], round(1 / 43717, 6))
        self.assertEqual(result["n"], 43717)
        self.assertEqual(result["hosts"], [{"host": "host-a", "bad": 1, "n": 43717},
                                           {"host": "host-b", "bad": 0, "n": 28183}])
        self.assertIn("host-a", result["detail"])
        self.assertIn("1 of 43717", result["detail"])
        self.assertIn("threshold", result["detail"])

    def test_wrong_host_thin_reports_hosts_and_keeps_reason(self):
        rows = [{"facet": "host-a", "value": 6, "n": 10}]
        result, _ = evaluate(self.WRONG_HOST_GATE, lambda q, s, u: rows)
        self.assertEqual(result["result"], "thin")
        self.assertEqual(result["value"], 0.6)
        self.assertEqual(result["n"], 10)
        self.assertEqual(result["hosts"], [{"host": "host-a", "bad": 6, "n": 10}])
        self.assertIn("host-a", result["detail"])
        self.assertIn("below min_n", result["detail"])

    def test_wrong_host_fail_reports_hosts_and_names_the_worst(self):
        rows = [{"facet": "host-a", "value": 12, "n": 20}, {"facet": "host-b", "value": 0, "n": 50}]
        result, _ = evaluate(self.WRONG_HOST_GATE, lambda q, s, u: rows)
        self.assertEqual(result["result"], "fail")
        self.assertTrue(result["hard"])
        self.assertEqual(result["value"], 0.6)
        self.assertEqual(result["n"], 20)
        self.assertEqual(len(result["hosts"]), 2)
        self.assertIn("host-a", result["detail"])
        self.assertIn("12 of 20", result["detail"])

    def test_wrong_host_worst_comes_from_hosts_that_meet_min_n(self):
        rows = [{"facet": "host-x", "value": 4, "n": 4}, {"facet": "host-a", "value": 12, "n": 20}]
        result, _ = evaluate(self.WRONG_HOST_GATE, lambda q, s, u: rows)
        self.assertTrue(result["hard"])
        self.assertEqual(result["value"], 0.6)
        self.assertEqual(result["n"], 20)
        self.assertTrue(result["detail"].startswith("worst host host-a"))

    def test_wrong_host_empty_reports_no_hosts(self):
        result, _ = evaluate(self.WRONG_HOST_GATE, lambda q, s, u: [])
        self.assertEqual(result["hosts"], [])
        self.assertIsNone(result["value"])
        self.assertIsNone(result["n"])
        self.assertTrue(result["detail"])

    def test_wrong_host_capped_or_empty_is_thin_and_missing_n_is_usage_error(self):
        gate = self.WRONG_HOST_GATE
        healthy = lambda q, s, u: [{"facet": f"h{i}", "value": 0, "n": 100} for i in range(50)]  # noqa: E731
        result, _ = evaluate(gate, healthy)
        self.assertEqual(result["result"], "thin")
        self.assertFalse(result["hard"])
        self.assertEqual(evaluate(gate, lambda q, s, u: [])[0]["result"], "thin")
        with self.assertRaises(rm_common.UsageError):
            evaluate(gate, lambda q, s, u: [{"facet": "h1", "value": 90}])

    def test_errors_empty_n_source_is_short_even_with_min_n_zero(self):
        gate = self.gate()
        for total_rows in ([], [{"value": 0}]):
            def rows(q, s, u, total_rows=total_rows):
                return [] if "status = 500" in q else total_rows
            result, _ = evaluate(gate, rows)
            self.assertEqual(result["result"], "short")
            self.assertFalse(result["hard"])

    def test_errors_below_min_n_or_without_rows_still_trip(self):
        gate = dict(self.gate(), min_n=50)
        for total in (0, 4):
            with self.subTest(total=total):
                result, _ = evaluate(gate, self.rows({"s1": 1}, total=total))
                self.assertEqual(result["result"], "fail")
                self.assertFalse(result["hard"])
        result, _ = evaluate(gate, self.rows({}, total=4))
        self.assertEqual(result["result"], "short")

    def test_rate_prong_counts_only_from_min_rows_for_rate(self):
        result, _ = evaluate(self.gate(), self.rows({"s1": 1}, total=4))
        self.assertEqual(result["result"], "fail")
        self.assertFalse(result["hard"])
        result, _ = evaluate(self.gate(), self.rows({"s1": 2}, total=999))
        self.assertFalse(result["hard"])
        result, _ = evaluate(self.gate(), self.rows({"s1": 2}, total=1000))
        self.assertTrue(result["hard"])
        cfg = config()
        cfg["hard"]["min_rows_for_rate"] = 4
        result, _ = evaluate(self.gate(), self.rows({"s1": 1}, total=4), cfg=cfg)
        self.assertTrue(result["hard"])
        result, _ = evaluate(self.gate(), self.rows({"s1": 1, "s2": 1}, total=4))
        self.assertTrue(result["hard"])

    def test_missing_min_rows_for_rate_is_a_config_error_unless_sites_make_it_hard(self):
        cfg = config()
        del cfg["hard"]["min_rows_for_rate"]
        for total in (4, 100000):
            with self.subTest(total=total):
                with self.assertRaisesRegex(rm_common.UsageError, "min_rows_for_rate"):
                    evaluate(self.gate(), self.rows({"s1": 1}, total=total), cfg=cfg)
        result, _ = evaluate(self.gate(), self.rows({"s1": 1, "s2": 1}, total=4), cfg=cfg)
        self.assertTrue(result["hard"])


class VerdictAndMainTests(unittest.TestCase):
    def test_verdict_precedence(self):
        self.assertEqual(nr_gate.verdict([{"result": "pass"}, {"result": "thin"}]), "thin")
        self.assertEqual(nr_gate.verdict([{"result": "fail"}, {"result": "thin"}]), "trip")
        self.assertEqual(nr_gate.verdict([{"result": "fail"}, {"result": "pass", "hard": True}]), "hard")
        self.assertEqual(nr_gate.verdict([{"result": "pass"}]), "clean")
        self.assertEqual(nr_gate.verdict([]), "thin")
        self.assertEqual(nr_gate.verdict([{"result": "pass"}, {"result": "short"}]), "short")
        self.assertEqual(nr_gate.verdict([{"result": "short"}, {"result": "thin"}]), "thin")
        self.assertEqual(nr_gate.verdict([{"result": "short"}, {"result": "fail"}]), "trip")

    def test_no_flag_path_rows_is_empty_not_short_or_clean(self):
        no_rows = {"role": "errors", "result": "short", "n": 0}
        self.assertEqual(nr_gate.verdict([no_rows, {"result": "pass"}]), "empty")
        self.assertEqual(nr_gate.verdict([no_rows, {"result": "short", "n": 0}]), "empty")
        self.assertEqual(nr_gate.verdict([no_rows, {"result": "fail"}]), "trip")
        self.assertEqual(nr_gate.verdict([no_rows, {"result": "thin"}]), "thin")
        self.assertEqual(nr_gate.verdict([dict(no_rows, n=3), {"result": "pass"}]), "short")
        self.assertEqual(nr_gate.verdict([no_rows, dict(no_rows, n=None, result="thin")]), "thin")
        self.assertEqual(nr_gate.verdict([{"role": "extra", "result": "short", "n": 0}]), "short")

    def test_window_with_no_flag_path_rows_exits_5(self):
        errors = HardTests().gate()
        extra = {"name": "a", "role": "extra", "rule": "max_count", "threshold": 5, "account": "main",
                 "source": {"kind": "aggregate", "query": AGG}}
        nr = fakes.FakeNr(HardTests().rows({}, total=0))
        code, out = self.run_main(config(gates=[errors, extra]), nr)
        self.assertEqual(code, 5)
        self.assertEqual(json.loads(out)["verdict"], "empty")

    def test_window_with_no_flag_path_rows_and_a_wrong_host_gate_is_empty(self):
        errors = HardTests().gate()
        nr = fakes.FakeNr(lambda q, s, u: [] if "FACET host" in q else HardTests().rows({}, total=0)(q, s, u))
        code, out = self.run_main(config(gates=[errors, HardTests.WRONG_HOST_GATE]), nr)
        self.assertEqual(code, 5)
        self.assertEqual(json.loads(out)["verdict"], "empty")

    def test_empty_never_hides_an_unavailable_or_capped_wrong_host_gate(self):
        no_rows = {"role": "errors", "result": "short", "n": 0}
        unavailable = {"role": "wrong_host", "result": "thin", "n": None}
        below_min_n = {"role": "wrong_host", "result": "thin", "n": 5, "hosts": [{"host": "h", "bad": 3, "n": 5}]}
        self.assertEqual(nr_gate.verdict([no_rows, unavailable]), "thin")
        self.assertEqual(nr_gate.verdict([no_rows, below_min_n]), "thin")
        self.assertEqual(nr_gate.verdict([dict(no_rows, n=3), dict(unavailable, hosts=[])]), "thin")

    def test_short_window_exits_4(self):
        nr = fakes.FakeNr(lambda q, s, u: [{"value": 1, "n": 3}])
        cfg = self.two_gates()
        for gate in cfg["gates"]:
            gate["min_n"] = 10
        code, out = self.run_main(cfg, nr)
        self.assertEqual(code, 4)
        self.assertEqual(json.loads(out)["verdict"], "short")

    def run_main(self, cfg, nr):
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "config.json"
            path.write_text(json.dumps(cfg), encoding="utf-8")
            out = io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                code = nr_gate.main(["--config", str(path), "--since", str(T), "--until", str(T + H),
                                     "--step", "10"], run=fakes.routed(nr=nr), which=lambda n: "newrelic")
        return code, out.getvalue()

    def two_gates(self):
        first = {"name": "a", "role": "extra", "rule": "max_count", "threshold": 5, "account": "main",
                 "source": {"kind": "aggregate", "query": AGG}}
        second = dict(first, name="b", source={"kind": "aggregate", "query": AGG.replace("WHERE q", "WHERE second")})
        return config(gates=[first, second])

    def test_cli_error_mid_run_is_thin_not_clean(self):
        nr = fakes.FakeNr(lambda q, s, u: [{"value": 1, "n": 10}])
        nr.fail_on = "WHERE second"
        code, out = self.run_main(self.two_gates(), nr)
        self.assertEqual(code, 3)
        self.assertEqual(json.loads(out)["verdict"], "thin")

    def test_every_gate_unavailable_exits_66(self):
        nr = fakes.FakeNr(lambda q, s, u: [{"value": 1, "n": 10}])
        nr.fail_on = "FROM T"
        code, out = self.run_main(self.two_gates(), nr)
        self.assertEqual(code, 66)
        self.assertEqual(out, "")

    def test_hard_gate_wins_over_later_unavailable_gate(self):
        errors = HardTests().gate()
        later = dict(self.two_gates()["gates"][0], name="late",
                     source={"kind": "aggregate", "query": AGG.replace("WHERE q", "WHERE late")})
        nr = fakes.FakeNr(lambda q, s, u: [{"facet": "s1", "value": 1}, {"facet": "s2", "value": 1}]
                          if "status = 500" in q else [{"value": 1000}])
        nr.fail_on = "WHERE late"
        code, out = self.run_main(config(gates=[errors, later]), nr)
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(out)["verdict"], "hard")

    def hard_errors_gate_rows(self):
        return lambda q, s, u: ([{"facet": "s1", "value": 1}, {"facet": "s2", "value": 1}]
                                if "status = 500" in q else [{"value": 1000}])

    def test_hard_gate_wins_over_later_rejected_query(self):
        later = dict(self.two_gates()["gates"][0], name="late",
                     source={"kind": "aggregate", "query": "SELECT count(*) AS value FROM T"})
        nr = fakes.FakeNr(self.hard_errors_gate_rows())
        code, out = self.run_main(config(gates=[HardTests().gate(), later]), nr)
        self.assertEqual(code, 2)
        payload = json.loads(out)
        self.assertEqual(payload["verdict"], "hard")
        self.assertEqual(len(payload["config_errors"]), 1)
        self.assertIn("SINCE", payload["config_errors"][0])

    def test_hard_gate_wins_over_earlier_rejected_query(self):
        earlier = dict(self.two_gates()["gates"][0], name="early",
                       source={"kind": "aggregate", "query": "SELECT count(*) AS value FROM T"})
        nr = fakes.FakeNr(self.hard_errors_gate_rows())
        code, out = self.run_main(config(gates=[earlier, HardTests().gate()]), nr)
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(out)["verdict"], "hard")

    def test_hard_gate_wins_over_later_gate_missing_source(self):
        later = {k: v for k, v in self.two_gates()["gates"][0].items() if k != "source"}
        nr = fakes.FakeNr(self.hard_errors_gate_rows())
        code, out = self.run_main(config(gates=[HardTests().gate(), dict(later, name="late")]), nr)
        self.assertEqual(code, 2)
        payload = json.loads(out)
        self.assertEqual(payload["verdict"], "hard")
        self.assertEqual(len(payload["config_errors"]), 1)
        self.assertIn("source", payload["config_errors"][0])

    def test_gate_missing_source_without_hard_exits_64(self):
        bad = {k: v for k, v in self.two_gates()["gates"][0].items() if k != "source"}
        code, out = self.run_main(config(gates=[bad]), fakes.FakeNr(lambda q, s, u: []))
        self.assertEqual(code, 64)
        self.assertEqual(out, "")

    def test_missing_min_rows_for_rate_without_hard_exits_64(self):
        cfg = config(gates=[HardTests().gate()])
        del cfg["hard"]["min_rows_for_rate"]
        code, out = self.run_main(cfg, fakes.FakeNr(HardTests().rows({"s1": 1})))
        self.assertEqual(code, 64)
        self.assertEqual(out, "")

    def test_rejected_query_without_hard_still_exits_64(self):
        bad = dict(self.two_gates()["gates"][0], source={"kind": "aggregate", "query": "SELECT count(*) AS value FROM T"})
        nr = fakes.FakeNr(lambda q, s, u: [{"value": 1, "n": 10}])
        code, out = self.run_main(config(gates=[bad]), nr)
        self.assertEqual(code, 64)
        self.assertEqual(out, "")

    def test_rejected_query_is_usage_error_not_unavailable(self):
        def bad(argv, **kwargs):
            return fakes.done("", 1, "NRQL Syntax Error: Error at line 1 position 20, unexpected ')'")
        with self.assertRaises(rm_common.UsageError):
            nr_gate.nrql("0", "q", run=bad, cli="newrelic")

    def test_oserror_is_unavailable(self):
        def broken(argv, **kwargs):
            raise PermissionError("denied")
        with self.assertRaises(rm_common.Unavailable):
            nr_gate.nrql("0", "q", run=broken, cli="newrelic")

    def test_config_missing_key_exits_64(self):
        cfg = self.two_gates()
        del cfg["newrelic"]
        code, _ = self.run_main(cfg, fakes.FakeNr(lambda q, s, u: []))
        self.assertEqual(code, 64)

    def test_gate_without_threshold_exits_64(self):
        cfg = self.two_gates()
        del cfg["gates"][0]["threshold"]
        code, _ = self.run_main(cfg, fakes.FakeNr(lambda q, s, u: [{"value": 1, "n": 10}]))
        self.assertEqual(code, 64)

    def test_bad_arguments_exit_64(self):
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as caught:
                nr_gate.main(["--config", "c.json", "--since", "1.5", "--until", "2", "--step", "10"])
        self.assertEqual(caught.exception.code, 64)

    def test_zero_n_rate_gate_is_short_not_a_crash(self):
        gate = RuleTests().agg_gate("max_rate", 5, min_n=0)
        result, _ = evaluate(gate, lambda q, s, u: [{"value": 0, "n": 0}])
        self.assertEqual(result["result"], "short")

    def test_raw_source_without_limit_max_fails_at_config_load(self):
        gate = {"name": "p", "role": "extra", "rule": "max_count", "threshold": 1, "account": "main",
                "source": {"kind": "raw", "query": RAW.replace(" LIMIT MAX", ""), "value_field": "duration"}}
        nr = fakes.FakeNr(lambda q, s, u: [])
        code, _ = self.run_main(config(gates=[self.two_gates()["gates"][0], gate]), nr)
        self.assertEqual(code, 64)
        self.assertEqual(nr.calls, [])

    def test_main_clean_and_never_calls_ldcli(self):
        nr = fakes.FakeNr(lambda q, s, u: [{"value": 1, "n": 10}])
        code, out = self.run_main(self.two_gates(), nr)
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertEqual(payload["verdict"], "clean")
        self.assertEqual(len(payload["queries"]), 2)
        self.assertTrue(all(c[0] == "newrelic" for c in nr.calls))

    def test_unknown_account_is_usage_error(self):
        cfg = self.two_gates()
        cfg["gates"][0]["account"] = "missing"
        code, _ = self.run_main(cfg, fakes.FakeNr(lambda q, s, u: []))
        self.assertEqual(code, 64)

    def test_non_list_output_is_unavailable(self):
        def bad(argv, **kwargs):
            return fakes.done('{"error": "x"}')
        with self.assertRaises(rm_common.Unavailable):
            nr_gate.nrql("0", "q", run=bad, cli="newrelic")


if __name__ == "__main__":
    unittest.main()
