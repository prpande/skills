# Gates

`nr_gate.py` applies the mechanical parts. The session applies the judgment
parts and writes what it decided into the check report.

## Core gate (every rollout)

1. **Countable unexpected 500s on the flag path** (`role: errors`).
   - Counted: HTTP 500 on the flag path, and 401/403/404 the change could cause.
     The example query counts all four codes; the plan narrows the list to
     the client-visible 4xx the new path can return. Drop any 4xx code that
     ordinary clients already trigger, because it counts toward `hard`.
   - Not counted:
     - 499 client cancels. They are never errors, but they stay in latency.
     - 503s, network errors and timeouts. The latency rules and the wrong-host backstop cover them.
     - 500s matching an `exclusions` entry.
   - **Adding an exclusion:** add one only after showing the same error on
     routes that never read the flag, in the same hours. Write that evidence
     into the entry. Adding an exclusion changes `config.json`, so automatic
     steps stop until the user re-approves.
   - **Verdict:** countable rows at 2+ sites give `hard`. So does a rate
     above `hard.max_rate_pct` (0.1%) of flag-path rows, but only in an
     interval with at least `hard.min_rows_for_rate` flag-path rows. Below
     that, one error is not a rate. The key has no default: without it the
     gate exits 64 unless the site prong already gives `hard`. Every counted
     code feeds that rule, 4xx included, so a 4xx code in the query can
     switch the flag off under the grant. List only 4xx codes the change
     could cause that never occur in ordinary traffic. Any count above
     the gate's `threshold` (0 by default) gives a trip, at any volume, even
     when the count query is capped. With
     no such count, fewer flag-path rows than `min_n`, or none at all
     (`n_source` empty or 0), give `short`. When every errors gate counts 0
     flag-path rows and nothing else failed or hit a cap, the window's
     verdict is `empty`.
     Errors at 2+ sites give `hard` even when the `n_source` query is
     unavailable or rejected; the total and rate are then reported as unknown.
     An `n_source` result at its LIMIT is treated as an unknown total too, and
     the gate is `thin` unless it already failed.
     A count above the threshold fails the gate in that case too, with the
     rate unknown. An errors row with a value above 0 and no `facet` exits 64.
     For the other rules, a `min_n` above 0 with no `n` column exits 64.
     Likewise, once `hard` is established, an exclusion-count query that is
     unavailable or rejected does not undo it; that exclusion is listed with
     a null count and its own error.
   - **Wider-outage check:** a per-window `hard` becomes a trip, with an
     `outage` note in the result, when the same errors show up beyond the
     new path. A trip still blocks the step and notifies the user; only the
     automatic flag-off is held back. Either signal is enough:
     - `old_path`: the same error query on traffic not on the new path
       (`source`, a facet on the site with `{exclusions}`) and its row count
       (`n_source`). An outage when its errors sit at `hard.min_sites` or
       more sites and its rate is at least half the new path's rate.
     - `downstream`: one entry per downstream API the new path calls, each
       with `name`, `self` (the caller facet values that are this service),
       `min_n`, and a `source` faceted on the caller with `AS value` (errors)
       and `AS n` (calls). An outage when the other callers made at least
       `min_n` calls with some errors, their error rate is at least half of
       this service's rate on that API, and this service's failed calls to
       the API number at least half the counted flag-path errors, so the API
       can explain them.
     A query that fails, a capped facet, an unknown flag-path total, or
     missing rows on either side leaves `hard` as it is. Pooled runs and
     windows that are not `hard` run neither query. `old_path` loses power
     as the step nears 100%, because little traffic is left on the old
     path; `downstream` keeps working there.
2. **Wrong-host backstop** (`role: wrong_host`). A host whose 503s or
   network errors are above half its calls, with n ≥ `min_n`, gives
   `hard`. A wrong host fails everything. With no failing host in view, an
   empty result or a facet at its `LIMIT` is `thin`, because a bad host
   may sit past the limit. In a window where every errors gate counts 0
   flag-path rows, an empty wrong-host result is expected and the window
   stays `empty`. Rows without `value` and `n` exit 64. The source must be
   a `facet` source with a FACET clause on the host, so each row is one host.
   - **List only hosts the new path calls and the old path does not.** The
     query counts the service's Span traffic to those hosts: custom
     transaction attributes such as the flag-path marker are not on Span
     events, so a Span query filtered to the flag path is always empty.
     Because only the new path calls a listed host, every call counted is
     the new path's, and a failing listed host is the new path's failure.
   - **Never list a host both paths call.** An outage there that only the
     old path meets would read as `hard` and turn the flag off, and a new
     path failing against it stays under half of the host's calls at every
     automatic step. The error and latency gates judge shared hosts. When
     the new path calls no host of its own, leave the gate out and say so
     in the plan.
3. **Latency against a like-for-like baseline** (`role: latency`,
   `max_ratio_vs_baseline`).
   - **What is compared:** flag-path p95 in the window against the same
     sites' p95 at the same weekday and hour a week earlier, n ≥ 50 on each
     side. The threshold comes from the plan; 1.5× is the starting value.
   - **Like-for-like:** both sides keep 499s. The baseline is restricted to
     the control path (`newPath IS NOT TRUE`), so it is those sites' control-path p95.
   - **Site list:** it comes from the flag-path rows (`sites_field`). The
     baseline query filters to those sites through `{sites}`, run in chunks
     of 250.
   - **No site attribute on the control:** compare with the live control in
     the same window (`max_ratio_vs_control`), and label the result
     "mixed sites" in the report.
   - **One or two sites drive the trip** (it goes away without them):
     compare each with its own history (same weekday, past four weeks,
     hour ±1) before calling the trip.
4. **Volume sanity** (`role: volume`, `min_share` with `threshold_factor`).
   The flag-path share should be close to step × `version_ceiling`. A share
   far off means the split or the telemetry is wrong, and that is a trip.
   The share is request-weighted. When buckets are whole sites, uneven
   traffic per site can fail a correct low step (1-10%) or let one large
   site hide sites that never switched, so pair the volume gate with a
   `cohort` gate counting sites.

## Cohort and leak check (`role: cohort`)

The sites (or other bucket keys) on the new path should roughly match the
step. Leaks are flag-off sites reaching the new path, or flag-on sites
reaching the old path. Leaks stay under a plan threshold, 3% by default,
using `max_share` with an absolute `threshold`. Cached flag values cause a
little leakage.

`references/config.example.json` ships `new-path-site-share`: distinct
sites on the new path over all distinct sites, scored by `max_share` with
`threshold_factor` 1.5, so the share may not exceed 1.5 times the step,
widened for sampling noise and never below one site (see Rule results). At
40 sites and a 1% step it passes up to 2 sites and fails at 3, which
chance gives in under 1% of windows (about 0.8%), while a real leak of many sites
still fails. At high steps the cap passes everything; the leak check above
needs an absolute `threshold` and a source that counts the leaking sites.

## Extras (per change, written at plan time)

An extra covers anything the change can break without a 500:
- parity or shadow mismatches against a baseline rate;
- null or missing fields per 1,000 rows;
- partial-failure warnings;
- slow-call share above a cut-off.

Each extra names its query, rule, threshold and `min_n`. The plan says why
the extra exists. Write-path changes with too little volume for rates use
`max_count` 0 on server errors, plus a synthetic case matrix the user
approves. Record every created id, then read each one back.

## Gate entry shape

```json
{"name": "...", "role": "errors|wrong_host|latency|volume|cohort|extra",
 "rule": "max_count|max_rate|max_ratio_vs_baseline|max_ratio_vs_control|min_share|max_share",
 "threshold": 1.5, "threshold_factor": 0.7, "per": 1000, "min_n": 50, "account": "main",
 "source": {...}, "baseline": {...}, "control": {...}, "n_source": {...}}
```

### Source kinds

| Kind | Query returns | Scored as |
|---|---|---|
| `aggregate` | one row `{value, n}`: alias your columns `AS value`, `AS n` | `value`, `n` |
| `facet` | rows `{facet, <attr>, value, n}`; rows without `value` exit 64 | sum of `value`, sum of `n` |
| `raw` | rows with `value_field` (and `sites_field`) | `stat` over values: `p50`, `p95`, `p99`, `mean`, `count` |

- Set `"ranking": true` on a facet source when only the top rows matter.
  Without it, a facet that returns exactly its `LIMIT` rows (10 when no
  LIMIT, 5,000 for MAX) is capped, and the gate's result is `thin`. A capped
  `max_count` or errors count already above its threshold fails instead:
  the rows seen are enough to trip it. An errors gate with `old_path` or
  `downstream` takes no `ranking: true` on any of its sources: the
  wider-outage check needs to know when a count was cut off.
- `baseline` takes `offset_hours` (168 = one week).

### Placeholders

| Placeholder | Filled with |
|---|---|
| `{since}`, `{until}` | epoch ms. Required as `SINCE {since} UNTIL {until}` in every query |
| `{sites}` | quoted site ids, 250 per query (`raw` only) |
| `{exclusions}` | `AND NOT (<where>)` for each exclusion (errors gates) |

### Rule results

- Below `min_n` on either side, or with no rows, the result is `short`: too
  few rows to judge this window, and nothing failed in it.
- A `max_count` value above its threshold fails at any n, even when its
  query is capped.
- `max_rate` is `value / n × per`; `per` defaults to 1000.
- `min_share` and `max_share` compare `value / n` with `threshold`, or with
  a limit derived from the expected share `p = step/100 × version_ceiling`.
  A derived limit allows for sampling noise of 3 standard deviations,
  `3 × sqrt(p(1-p)/n)`: `min_share` passes at or above the lower of
  `threshold_factor × p` and `p` minus that margin (never below 0);
  `max_share` passes at or below the highest of `threshold_factor × p`,
  `p` plus that margin, and one bucket (`1/n`). An absolute `threshold`
  has no margin.

## Verdicts

| Verdict | Meaning | Exit |
|---|---|---|
| `clean` | every gate passed with enough data, no cap hit | 0 |
| `trip` | a gate failed; report "RULE TRIPPED"; the user decides | 1 |
| `hard` | hard thresholds above; flag-off under the grant | 2 |
| `thin` | a cap hit, New Relic unavailable, a wrong-host result it cannot judge, or no gates; not clean, not a trip | 3 |
| `short` | nothing failed, and at least one gate had fewer rows than `min_n`; the window counts as checked, and the step needs a clean pooled check | 4 |
| `empty` | nothing failed or hit a cap, and every errors gate's `n_source` counted 0 flag-path rows: the new path was dark or New Relic received nothing. The window counts as checked, never as clean or short, and no automatic step follows it | 5 |

A gate whose query is rejected, or that lacks a required key such as `source`,
exits 64 with no verdict, unless another gate already gave `hard`. Then the
`hard` verdict is reported, the bad gate counts as `thin`, and `config_errors`
lists the problem.

The session can disagree with a script verdict only by recording a
`--session-verdict` with a `--reason`. A script `trip` or `hard` opens a trip
whatever the session verdict says, so the next step still needs the user's
go. To stop a cause tripping again, add an exclusion to the config, which
needs re-approval. The session never records `clean` over `thin`, `short`
or `empty`, nor `short` over `thin` or `empty`, and `rollout_state.py`
refuses each.

## Pooled check

A low-volume step has `short` or `empty` windows. Before an automatic step
after one,
`policy.py` needs a clean pooled check: `nr_gate.py --pooled` over the whole
step, from the flip (at or before plan approval, for an adopted step) to the
last window's end, recorded with `rollout_state.py record-pooled`. The newest
pooled check that starts in that range decides, and it must end at or after
the last full window. A pooled `short` means the step still lacks rows, so it
waits for the user's go. A pooled `trip` or `hard` opens a trip, unless a
pooled check already opened one as bad or worse for the step, open or
resolved: the same evidence stays in every later pooled span, and the step
waits for the user's go either way. A pooled `hard` never runs a
flag-off under the grant; only a window's own check does.

`--pooled` changes how gates are judged:
- Errors gates judge only the rate prong: `hard` when the count over the
  total is above `hard.max_rate_pct` with a total of at least
  `hard.min_rows_for_rate`. The site-count prong is not judged.
- `max_count` gates pass with "counts are judged per window".
- Other rules run as in a window.
- Any gate whose span starts before `newrelic.retention_days` is `short`,
  so a step that runs past retention waits for the user's go. For a
  `max_ratio_vs_baseline` gate the span includes its baseline window.
- The output carries `pooled: true`.

`record-pooled` refuses a start outside the range from the current flip to
the point the step's evidence starts counting (the flip, or plan approval for
an adopted step), and an end that is not after the newest pooled check's end
for this step.

## NRQL rules `nr_gate.py` enforces

- Explicit `SINCE`/`UNTIL` in epoch ms. A `dateOf`/`hourOf` facet without
  `WITH TIMEZONE 'UTC'` exits 64.
- A `raw` query must end in `LIMIT MAX`; without it New Relic returns 100
  rows and says nothing, so `nr_gate.py` exits 64.
- A raw pull that returns exactly 5,000 rows is split in half recursively.
  At a one-minute window that still hits the cap, the result is capped
  (`thin`).
- Never `FACET` with `TIMESERIES`: the CLI returns empty output. Use
  `dateOf`/`hourOf` facets or `cases()`.
- Percentiles are computed locally from raw rows, so pieces of a split window
  merge correctly.
- Gate signals come from events, attributes, or INFO-level logs, never from
  a log level the account does not ship.

## newrelic CLI output (checked live)

- `newrelic nrql query --accountId <id> --query "<q>"` prints a JSON array.
- An aggregate gives `[{"value": ...}]`.
- A facet gives `[{"facet": ..., "<attr>": ..., "value": ..., "n": ...}]`.
- A raw select gives `[{"<field>": ..., "timestamp": ...}]`.
