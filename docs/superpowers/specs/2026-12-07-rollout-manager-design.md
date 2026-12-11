# rollout-manager design

A skill that runs a staged LaunchDarkly rollout from inside a Claude Code
session. The user starts it when a change ships behind a flag. The skill
plans a ladder (internal → 1% → … → 100%) from a duration the user gives,
checks health in New Relic between steps, makes the steps that the plan
allows it to make, verifies what LaunchDarkly actually serves after every
change, and ends with the flag-removal work. It can also take over a
rollout someone has been stepping by hand, from whatever state it is in.
One session can run several rollouts at once.

The procedure is the one the user's migration rollouts used in late 2026,
written down once so each new rollout starts from it instead of
rediscovering it. Those rollouts worked, but the same failures recurred:
stop rules that were wrong on day one, baselines that compared different
sites, NRQL results silently truncated at the 5,000-row cap, a check
cadence that died overnight without anyone noticing, a go/no-go that read
the flag's configuration but never what it served, and a "rollout at 70%"
premise that was a stale step on another platform.

## 1. Goals, non-goals, anti-goals

Goals:

- One invocation plans a rollout from: the flag, the change (PR or code
  path), a duration, and an impact level. The plan states the ladder, the
  dwell per step, the gates, the control, what the skill may do alone and
  what needs the user, and is approved once by the user.
- Taking over an in-flight rollout starts from the live flag and its audit
  log, never from a stated percentage.
- Every LaunchDarkly write is one semantic patch guarded by the expected
  version, and is followed by a check that nothing but the intended part
  changed and that sampled contexts are served what the plan expects.
- Gate queries never return a silently truncated result: a capped query is
  split or reported as capped, and a capped or thin result is never
  "clean".
- Every report names the time windows nobody checked.
- Several rollouts in one session share one schedule and survive
  compaction, because all state lives in files.
- The public repo holds no account ids, app ids, service names, segment
  keys or customer identifiers. Those live in a per-rollout folder outside
  the repo.

Non-goals:

- A standalone daemon or OS-scheduled runner that checks or steps. The
  rollout runs in the user's Claude session with its context. A dead
  session stops checks; it never causes a step (section 8). The one thing
  outside the session is a notify-only watchdog that says a rollout is
  unwatched (section 8.1).
- Multivariate flags. Version one handles boolean flags whose rollout is a
  percentage on the fallthrough or on one named rule.
- Creating flags, segments or alerts. The plan may say an alert is
  missing; building it is someone else's work.
- Experimentation or metrics in LaunchDarkly. Health comes from New Relic.
- Posting to Slack. Drafts go to the user's outbox channel only when asked.

Anti-goals (it works but has failed):

- A gate that is rewritten after the fact until it stops tripping. After
  calibration, any gate change needs the user's go and blocks automatic
  steps until given (section 7).
- Checks the user did not ask for (the "device check" the migration lead
  imposed at 1%). The gates are what the plan lists; extras need approval.
- A "clean" verdict on thin, capped or partly uncovered data.
- An automatic step after an outside change to the flag. If the live
  version is not the one the skill last wrote or verified, the skill
  keeps checking health, opens a trip and makes no step until `adopt`
  re-reads the flag and the user accepts the new state.

## 2. Decisions taken with the user

| # | Decision | Choice |
|---|---|---|
| 1 | Who decides each step up | The user approves the plan once. The first step (1%, or the current step on takeover) calibrates the gates and needs the user's review. After calibration the skill steps by itself on clean gates up to 50%. 75%, 100%, and any step after a trip need the user's go. |
| 2 | What runs the checks | The Claude session, with its full context. Several flags per session. No standalone runner. A notify-only OS-scheduled watchdog alerts when a rollout's heartbeat goes stale; it never checks or steps. |
| 3 | What "healthy" means | A fixed core gate (countable unexpected 500s; latency against a control) on the endpoints the change touches, plus per-change extras written at plan time. All approved with the plan. |
| 4 | Which flags | Backend-read and app-read. App-read is a flag kind declared in the plan that changes the control, the rollback expectations and the share ceiling. |
| 5 | Flag-off without waiting | The narrow hard-failure grant (section 9) is written into every plan by default; the user may strike it per flag at approval. Everything else is report-only. |
| 6 | Duration | An input, sized by the change's impact. The skill derives the dwell per step from it. |
| 7 | In-flight rollouts | Supported: `adopt` takes over from the live state. |

### Approaches considered

- **A. Skill plus small tested scripts, judgment in the session (chosen).**
  Scripts own what must be exactly right and repeatable: LaunchDarkly
  reads and writes, served-value checks, NRQL runs with cap handling,
  state and coverage, and the automatic-step policy. The session owns what
  needs context: reading the change to write gates, classifying errors,
  per-site history, reports and conversation.
- **B. Prose only.** Least code; every rollout re-improvises the patch,
  the queries and the "clean" call, which is where the past failures
  came from. Rejected.
- **C. Full engine.** One state machine decides and steps; the session
  relays. Most deterministic, but the judgment calls get coded badly or
  dropped, and it contradicts decision 2. Rejected.

## 3. Identity and layout

Name: `rollout-manager`. Location: `skills/release-tooling/rollout-manager/`.

```
skills/release-tooling/rollout-manager/
  SKILL.md                    route by mode; rules every mode obeys
  modes/
    plan.md                   new rollout → plan → approval
    adopt.md                  take over an in-flight flag
    tick.md                   one scheduled pass over every active rollout
    step.md                   one flag change (auto or on the user's go)
    off.md                    flag-off under the grant or on request
    status.md                 read-only summary of every rollout
    cleanup.md                hold at 100%, removal PR, archive
  references/
    rollout-folder.md         folder layout, config and state schemas
    gates.md                  core gate, counted vs excluded, baselines,
                              control, cohort check, minimum samples
    app-read.md               what changes for app-read flags
    reporting.md              report shapes, decision log, notifications
    ldcli.md                  the ldcli calls the scripts make and their gotchas
  scripts/
    rm_common.py              shared I/O: JSON read/write, epoch helpers,
                              CLI discovery, subprocess wrapper
    ld_state.py               read and normalise a flag's env state
    ld_step.py                one guarded semantic patch, then assert
    ld_served.py              evaluate sampled contexts, compare to plan
    nr_gate.py                run a rollout's gate queries, emit a verdict
    rollout_state.py          state file, windows, coverage, lease
    policy.py                 may the skill step automatically now?
    watchdog.py               notify-only stale-heartbeat alert, run by
                              the OS scheduler
skill-tests/rollout-manager/
  tests/…                     unit tests per script, fakes for ldcli and
                              the newrelic CLI
```

The README gets a row and install lines. The validator must pass.

## 4. The rollout folder

Each rollout lives in a folder outside the repo, chosen at plan time. The
default is the effort's docs folder,
`<docs-root>/<Effort>/rollouts/<flag-key>/`, committed to that local git
and never pushed. If no effort folder exists, the skill asks where.

| File | Written by | Holds |
|---|---|---|
| `plan.md` | session, user approves | the plan in prose: ladder, dwell, gates, control, authority, cleanup |
| `config.json` | session at plan time | everything scripts need: LD project/env/flag, moving part, variations, contexts to sample, NR accounts, gate queries and thresholds, step window, cadence |
| `state.json` | scripts only | approval binding, step history, checks, coverage, open trips, lease |
| `checks/<window-end>.md` | session | one report per check, verbatim queries and numbers |
| `decisions.md` | session | one row per question to the user: item, recommendation, case against, answer |
| `ld-snapshots/<version>.json` | `ld_step.py` | the full flag JSON before each write |

`config.json` and `state.json` carry `schema_version`. Scripts refuse a
version they don't know.

### 4.1 `config.json` (outline; the builder fixes exact keys in `references/rollout-folder.md`)

- `flag`: `project`, `environment`, `key`, `kind` (`backend` | `app`),
  `new_path_variation` (the value that means "new path"), `moving_part`
  (`fallthrough` or `{"rule_id": …}`), `context_kind`, `bucket_by`.
- `ladder`: ordered steps (percent), `dwell` per step (hours),
  `auto_ceiling` (default 50, may be lowered, never raised past 50),
  `step_window_utc` (e.g. `04:00-06:00`), `step_days` (default Mon–Thu).
- `cadence`: hours between checks per step band (default 1 h at ≤ 1%,
  2 h to 25%, 6 h to 75%, 24 h at 100%).
- `contexts`: internal contexts (must be served the new path), excluded
  contexts (must not), and how to sample ordinary contexts (a NRQL query
  that lists recently active context keys, or a fixed list).
- `newrelic`: one or more named accounts.
- `gates`: the core gate and the extras (section 6), each a named query
  template with placeholders, a rule type, a threshold and a minimum
  sample.
- `control`: how flag-path and control rows are told apart
  (an attribute, a path split, or a site cohort) and whether a live
  control exists at the current step.
- `flag_off_grant`: `true` | `false`, and for `app` kind whether the
  rollback lag has been measured.
- `hold_at_100_days`: default 14.

### 4.2 `state.json` (outline)

The skill's `references/rollout-folder.md` holds the exact keys.

- `plan`: `approved_at`, `quote` (the user's words), `plan_sha`
  and `config_sha` at approval.
- `calibrated`: `null` until the user accepts a check whose window
  starts after approval; then `at`, `quote` and `check_end`. Accepting
  calibration re-binds `plan_sha` and `config_sha` in the same write,
  since calibration usually adjusts thresholds.
- `flag_version`: the last version the skill wrote or verified.
- `flag_weights`: the moving part's weights at that version; `ld_step.py`
  refuses an `auto` or `go` step when the live weights differ. `off`
  checks only the live version it was given.
- `steps[]`: `from`, `to`, `version`, `at`, `how` (`init` | `auto` | `go`
  with quote | `off` | `adopted`), `quote`.
- `checks[]`: `start`, `end` (epoch ms), `verdict`, `session_verdict` and
  `reason` when the session's differs, `report` path.
- `uncovered[]`: windows that could not be checked, with why.
- `last_end`: end of the last checked or uncovered window.
- `trips[]`: every trip with `opened_at`, `kind`, `summary`, and
  `resolved_at`/`resolution`; an unresolved one blocks automatic steps.
- `lease`: `owner_name`, `owner_id` (session name and id), `heartbeat_at`.
- `done`: set by `finish`.

## 5. Modes

`SKILL.md` routes on the first word: `plan`, `adopt`, `tick`, `step`,
`off`, `status`, `cleanup`. With none, it runs `status` and asks.

### 5.1 `plan <flag> [change] [duration] [impact]`

1. Read the flag live (`ld_state.py`). Refuse to plan a flag that is
   already serving the new path to anyone outside internal contexts; route
   to `adopt`.
2. Read the change (PR, branch or code) to find: where the flag is read,
   its code default, which endpoints and calls switch, what telemetry marks
   the flag path, and for app flags, the first app version with the wiring.
   If nothing in telemetry tells the flag path from the control, say so
   now and propose the split (site cohort by bucketing, or a path
   attribute the change should add). Do not discover it at 1%.
3. Find the traffic shape in New Relic: daily volume per endpoint and the
   daily peak hour, to set `step_window_utc` and judge sample sizes. For a
   write path with low volume, rate rules cannot work; the gate becomes
   zero countable server errors plus a synthetic case matrix the user
   approves.
4. Build the ladder from duration and impact (section 5.8).
5. Write the gates (section 6), the control, and the contexts to sample.
6. Step 0 in production, if the flag is new: internal contexts only,
   moving part at 0%. Guard the trap where an off flag whose moving part
   serves the new path goes to 100% when turned on: set the weights to 0
   before turning it on. `ld_step.py init` does this in order (weights to
   0, add the internal targets, turn on), each write guarded and
   asserted, and runs only on the user's go. It refuses a flag that is
   already on and serving the new path to ordinary contexts: that rollout
   is in flight and goes to `adopt`. Verify in test first.
7. Write `plan.md`, `config.json`, initial `state.json`. Present the plan
   with the case against it. When the user approves,
   `rollout_state.py approve` records the quote and both hashes. Arm the
   session schedule (section 8).

### 5.2 `adopt <flag> [notes]`

1. Read the flag live and the audit log. Rebuild step history from audit
   entries (time, member, change, comment). State the live state in one
   line and correct any premise the user gave that disagrees with it.
2. Identify the moving part from the history (which part's weights moved);
   if ambiguous, ask.
3. Check what is served (`ld_served.py`) and, where traffic allows, that
   the observed split matches (the cohort check in section 6.4).
4. Then the same as `plan` steps 2–7, with the current step as the
   calibration step. Live weights that are not on the ladder become the
   current rung; the next step is the next rung above them. No automatic
   step until the plan is approved and calibration is accepted.

### 5.3 `tick`

The scheduled pass. For each rollout this session holds the lease on:

1. Refresh the lease heartbeat.
2. Read the live flag. If its version differs from `state.flag_version`,
   report the outside change, open a trip and ask the user to run
   `adopt`. The health check below still runs, and `off` under the grant
   still works against the live version; only steps are blocked.
3. If a check is due (cadence) run it from `last_end` to now, splitting
   the span into whole cadence-sized windows so a missed night is checked
   interval by interval; a trailing partial interval waits for the next
   tick. A window never spans a step flip: it closes at the flip and is
   checked against the step in force. Record any window that cannot be
   checked (for example past New Relic retention) as uncovered.
4. Write the check report. A trip or hard failure notifies the user
   immediately (section 10); a hard failure under the grant goes to `off`
   when it comes from a window's own check.
   When any check since the flip is `short` or `empty` and a window has ended since the
   newest pooled check, run the pooled check (`nr_gate.py --pooled` from the
   flip, or from approval for an adopted step, to the last window end) and
   record it with `record-pooled`. A pooled trip or hard opens a trip,
   notifies the user and never runs `off`; exit 66 skips the pooled check
   for this tick.
5. Ask `policy.py` whether an automatic step is allowed now. If yes, run
   `step`. If the next step needs the user's go and its preconditions are
   met, ask for the go once, with evidence and the case against.
6. At 100%, track the hold and move to `cleanup` when it ends.

A tick that finds nothing due prints one line per rollout and ends.

### 5.4 `step <flag> <to> [quote]`

Runs automatically from `tick`, or on the user's go (the quote is recorded;
a verified relay counts as the user's words). Calls `ld_step.py` with the
expected version and the expected current weights. After the write:
`ld_state.py` (version +1, only the moving part changed),
`ld_served.py` on the plan's contexts, re-baseline the cadence and
windows from the flip time, and report one line: flag, from → to, version,
time Z, "verified". Add a decision row for steps on the user's go.

### 5.5 `off <flag> [reason]`

Turns the flag path off for everyone outside internal contexts by setting
the moving part to 0% (not by turning the flag off, which also changes
internal contexts and, for some flags, falls back to an off variation the
plan did not choose). Under the grant this runs without waiting and is
reported at once. Turning back on always needs the user's go.

### 5.6 `status [flag]`

Read-only. One block per rollout: live step and version, next step and
when, authority (auto or needs go), last check and verdict, open trips,
uncovered windows, lease owner and heartbeat age, schedule armed or not.
Works from any session; a stale heartbeat is called out.

### 5.7 `cleanup <flag>`

After `hold_at_100_days` at 100% with no open trip:

1. Ask the user before opening the removal PR (never open it unasked).
2. The PR removes the flag read and its code default, sample-rate keys
   and temporary telemetry attributes that exist only for the rollout,
   and the old path if the plan says so. It lists every removed attribute
   so dashboards and alerts that read them get retired. A `git grep` of
   the flag key and its constant is empty afterwards.
3. Archive the flag only after the PR is merged and deployed everywhere,
   and only on the user's go. Archiving first serves the off variation,
   which is the old path.
4. Release the lease and mark the rollout done.

### 5.8 Ladder from duration and impact

Default steps: internal → 1 → 10 → 25 → 50 → 75 → 100. Impact `low` may
drop 25 and 75; `high` adds 5 after 1. The duration is spread over the
steps with floors:

- the calibration step spans at least one full weekday peak;
- 75% spans at least one full weekday, because 100% removes the control;
- no step is shorter than two check intervals at its cadence;
- steps land only inside `step_window_utc` on `step_days`. When the
  cadence would not fire inside the window, `tick` arms a one-off fire at
  the window's start so a due step is not missed.

If the duration cannot meet the floors, the plan says by how much and
offers the shortest duration that can. The dwell is a minimum: a step
waits longer whenever its gate is not clean.

## 6. Gates

`references/gates.md` holds the rules below; `nr_gate.py` applies the
mechanical parts; the session applies the judgment parts and records what
it decided in the check report.

### 6.1 Core gate (every rollout)

1. **Countable unexpected 500s on the flag path.** Counted: HTTP 500 on
   the flag path, and 401/403/404 the change could cause. Not counted:
   499 client cancels (never errors, but they stay in latency), 503s,
   network errors and timeouts (latency rules cover them), and 500s whose
   error matches a downstream exclusion in the config. An exclusion is
   added only after showing the same error on routes that never read the
   flag in the same hours; every excluded 500 is listed with its reason.
   Wrong-host backstop: 503s or network errors above half of the calls to
   one host in an interval give a `hard` verdict (a wrong host fails
   everything). The gate lists only hosts that the new path calls and the
   old path does not, so every call it counts is the new path's; a host
   both paths call is judged by the error and latency gates instead.
2. **Latency against a like-for-like baseline.** Flag-path p95 in the
   window against the same sites' control-path p95 at the same weekday and
   hour a week earlier, n ≥ 50 each side (thresholds from the plan;
   1.5× is the starting default). The site list comes from the flag-path
   rows; the baseline query filters to those sites in chunks of at most
   250 ids. When the control has no site attribute, compare with the live
   control in the same window and label the result "mixed sites". When a
   trip is driven by one or two sites (it disappears without them), the
   session compares each with its own history (same weekday, past four
   weeks, hour ±1) before calling it.
3. **Volume sanity.** Flag-path share of calls close to the step × the
   version ceiling (app flags) or the step (backend flags); a share far off
   means the split or the telemetry is wrong, which is a trip.

### 6.2 Extras (per change, written at plan time)

Anything the change can break without a 500: parity or shadow mismatch
counts against a baseline rate, null or missing fields per 1,000 rows,
partial-failure warnings, slow-call share above a cut-off. Each extra
names its query, rule type, threshold and minimum sample, and why it
exists.

### 6.3 Rule types

`nr_gate.py` supports a small closed set: `max_count`, `max_rate`
(per 1,000 or percent), `max_ratio_vs_baseline`, `max_ratio_vs_control`,
`min_share` / `max_share`. Each takes `min_n`. Below `min_n`, or with no
rows, the rule is `short`: too few rows to judge the window, and nothing
failed in it. A `max_count` value above its threshold fails at any n, and
so does an error count above the core gate's threshold. A share limit
derived from the step (`threshold_factor`) widens by 3 standard deviations
of sampling noise, and a `max_share` limit is never below one bucket, so a
small population at a low step does not fail on chance alone; an absolute
`threshold` is used as written.

### 6.4 Cohort and leak check

Sites (or other bucketing keys) on the new path ≈ the step; flag-off sites
reaching the new path, and flag-on sites reaching the old path, under a
plan threshold (3% by default; cached flag values cause a little).

### 6.5 Verdicts and exit codes

| Verdict | Meaning | `nr_gate.py` exit |
|---|---|---|
| `clean` | every rule passed with enough data, no cap hit | 0 |
| `trip` | a rule failed; report "RULE TRIPPED", the user decides | 1 |
| `hard` | countable 500s at 2+ sites, or above 0.1% of flag-path rows in an interval with at least `hard.min_rows_for_rate` flag-path rows (required in every config, 1,000 proposed), or the wrong-host backstop; an errors gate's `hard` drops to `trip` when its `old_path` shows the same errors at half its rate or more, or a `downstream` API fails for other callers at half this service's rate or more and its failures account for at least half the flag-path errors | 2 |
| `thin` | a query capped, New Relic unavailable, a wrong-host result it cannot judge (an empty wrong-host result in an `empty` window is expected, not `thin`), or no gates; not clean, not a trip | 3 |
| `short` | nothing failed, and a rule had fewer rows than `min_n`; the window counts as checked, and the step needs a clean pooled check (section 7) | 4 |
| `empty` | nothing failed or capped, and every errors gate counted 0 flag-path rows (new path dark, or no New Relic ingest); the window counts as checked, never as clean or short, and no automatic step follows it: the session tells ingest from dark with one service-wide count and asks the user | 5 |
| — | config or usage error | 64 |
| — | newrelic CLI or account unavailable | 66 |

The session may downgrade a `hard` or `trip` only by adding an
exclusion with evidence. Exclusions live in `config.json`, so adding one
changes the config hash and blocks automatic steps until the user
re-approves. `rollout_state.py record-check` stores the script verdict
and, when the session's differs, the session verdict with its reason,
beside it and never in its place: a script `trip` or `hard` always opens
a trip, and `off` under the grant acts on a script `hard` whatever the
session says. The session never upgrades `thin`, `short` or `empty` to
`clean`, nor `thin` or `empty` to `short`.

### 6.6 NRQL rules the scripts enforce

- Every query has explicit `SINCE`/`UNTIL` in epoch ms computed in code,
  `WITH TIMEZONE 'UTC'` where faceting by date or hour.
- A raw pull that returns exactly the cap is split in half recursively; a
  `FACET` result that returns exactly its `LIMIT` is reported capped
  (verdict `thin`) unless the query is a ranking.
- A `raw` query must say `LIMIT MAX`; without it New Relic truncates
  silently, so the script exits 64.
- Percentiles are reported with their n. The script reports each
  interval; `tick` runs the cumulative query beside it, so a late
  regression is not diluted and bucket snapping is visible.
- Never `FACET` with `TIMESERIES` (the CLI fails with empty output); use
  `dateOf`/`hourOf` facets or `cases()` windows.
- Gate signals come from events or attributes, or INFO-level logs; never
  from a log level the account does not ship.

## 7. Automatic steps (`policy.py`)

The automatic step is allowed only when every condition holds; the script
prints each condition and its value:

1. The plan is approved and `plan.md` and `config.json` still hash to the
   approved values.
2. Calibration is accepted.
3. The live flag version equals `state.flag_version`.
4. The next step is ≤ `auto_ceiling` (never above 50) and is not the step
   after a trip.
5. No open trip.
6. The dwell for the current step has passed since the step's flip time.
7. Every window since the flip time is checked (no uncovered window);
   for an adopted rung, since plan approval, as nothing watched it before,
   the last check covering at least one full cadence interval is `clean`
   or `short` (an `empty` one blocks), as is the newest check since the flip
   of any length, and that full check ended within the last two cadence
   intervals.
8. Now is inside `step_window_utc` on a `step_days` day.
9. When any check since the flip is `short` or `empty`, a pooled check (`nr_gate.py
   --pooled` over the whole step, recorded with `rollout_state.py
   record-pooled`) that starts at the flip (or at or before plan approval,
   for an adopted rung) and ends at or after the newest check is
   `clean`. A pooled `trip` or `hard` opens a trip; it never runs a
   flag-off under the grant.

Anything else asks the user. A gate or threshold change after approval
changes the config hash, which blocks automatic steps until the user
re-approves.

## 8. Scheduling inside the session

- One recurring session schedule per session (the harness's cron tool),
  firing at the shortest cadence among the session's active rollouts; it
  runs `tick`. `tick` skips rollouts not yet due.
- Everything a tick needs comes from the rollout folders, so compaction,
  a resume or a restart loses nothing. On every resume and every
  `status`, the skill checks the schedule is armed and re-arms it if not.
  If the harness expires recurring jobs, `tick` re-arms before expiry.
- Missed fires are caught up from `last_end`, interval by interval.
  Uncovered windows are reported, never folded into a "clean".
- The lease stops two sessions ticking the same rollout. Taking over a
  rollout whose heartbeat is fresh needs the owner's release or the user's
  go; a stale heartbeat (older than two cadence intervals) is reported and
  can be taken over with the user's go.
- A dead session stops checks and steps. The watchdog (8.1) makes that
  visible while it happens; the reports and `status` name the gap after.
- If the harness has no cron tool, the skill says so and the user runs
  `tick` by hand; nothing else changes.

### 8.1 Watchdog

- `rollout_state.py approve` adds the rollout folder to a user-level
  registry (`~/.claude/rollout-manager/active.json`);
  `rollout_state.py finish` removes it, run by `cleanup` or when the user
  stops a rollout for good. A rollout at 0% after `off` stays registered.
- `watchdog.py check`, run by the OS scheduler every 15 minutes, reads
  each registered `state.json` and alerts when the lease heartbeat is
  older than two cadence intervals of that rollout's current step. It
  alerts once per stale episode and once more when the heartbeat
  recovers; its own memory of what it alerted lives in the registry
  folder, never in the rollout folder.
- It reads only. It never runs a gate, never calls `ldcli` or
  `newrelic`, never writes to a rollout folder.
- The alert is an OS notification naming the flag, the heartbeat age
  and the last check's verdict.
- `watchdog.py install` registers the scheduled job and `uninstall`
  removes it. `plan` offers to install it when it is missing, and
  installs only on the user's go. On Windows the job runs `pythonw.exe`
  so no console window opens.

## 9. Flag-off grant

Default in every plan, strikable per flag at approval: the skill runs
`off` without waiting only on a `hard` verdict from a window's own check; a
pooled check's `hard` never runs it. The grant acts only while
a session is ticking the rollout; `plan.md` says so in its own line. Latency, extras,
cohort and one-site trips are report-only. Re-enabling needs the user's
go. For `app` flags the plan states that a flag-off reaches devices only
on a flag update or app restart. It also states that the grant protects
little until the rollback lag has been measured once on internal contexts,
which is a planned step that needs the user's go.

## 10. Reporting

- Each check: a report file whose first line is `clean`, `thin`, `short`,
  `EMPTY: no flag-path traffic` (then `ingest` or `dark`), `RULE TRIPPED`
  or `HARD FAILURE`. It also has the window, the n per
  side, the numbers per rule, excluded 500s with reasons, uncovered
  windows and the queries as run.
- In the session: one line per rollout per tick; full detail only when not
  clean.
- Notification: a push notification on `trip`, `hard`, any flag-off, any
  step, and any outside change to the flag.
- Questions to the user: one per turn, numbered options, recommendation
  and the case against; answers go to `decisions.md`.
- Slack: drafts to the user's outbox channel only when the user asks; no
  posting elsewhere.

## 11. App-read flags

Declared with `kind: app`. Differences, detailed in `references/app-read.md`:

- Control: the backend usually cannot see the served value. The split is
  by where traffic arrives (old path vs new path in server and mobile
  telemetry, or the calling app's identity).
- Version ceiling: builds older than the first wired version never read the
  flag; the plan measures their share and the expected new-path share is
  step × wired share.
- Device-side failures (DNS, TLS, WAF, auth headers) never reach the
  backend; the core gate adds a mobile-telemetry check of request errors
  by host on the new path against the old path.
- The moving part is often a platform rule, not the fallthrough; the
  other platforms' rules must stay unchanged and `ld_step.py` asserts it.
- Rollback lag: see section 9.

## 12. Scripts

All stdlib Python 3.11+, UTF-8 I/O, no network calls except through the
`ldcli` and `newrelic` CLIs, paths passed as arguments. Each prints JSON
on stdout and a short human line on stderr.

| Script | Contract |
|---|---|
| `ld_state.py --config <c>` | prints normalised state: on, version, moving part weights, every rule (id, description, clauses, serve), targets, prerequisites. Read-only. |
| `ld_step.py step --folder <f> --to <pct> --expect-version <v> --comment <text> --how auto\|go\|off [--quote <text>] [--owner-id <id>] [--environment <env>]` | snapshots the flag, refuses if the live version differs from `--expect-version`; for `auto` and `go` also when it differs from `state.flag_version` or the moving part's weights differ from `flag_weights`. Enforces step authority itself: an `auto` or `go` step on the config's environment needs `--owner-id` equal to the lease owner in `state.json`, else it refuses (an `off` step and a `--environment` write skip the lease check); `go` needs the user's quote; `auto` re-runs the section 7 policy and accepts only its next rung, and refuses a moving part that serves a fixed variation (`go` and `off` convert it into a rollout). Sends one semantic patch (`updateFallthroughVariationOrRollout` or `updateRuleVariationOrRollout`, keeping context kind and bucket-by), re-reads, asserts version +1 and only the moving part changed, then updates `state.json` under a lock (section 12.1). The guard is read-compare-write, so a change landing between read and write shows up in the post-write assert. Exit 0 done, 1 refused (nothing written), 2 the flag may have changed and something is wrong; its result says `assert failed`, `verified, not saved` or `unknown` (a failed write whose re-read also failed); report at once. 64 usage, 66 ldcli unavailable. `ld_step.py init --folder <f> --quote <text>` runs the step-0 sequence of section 5.1. `--environment` points either at a test environment. |
| `ld_served.py --config <c> [--sample <n>] [--max-seconds <s>]` | evaluates internal, excluded and sampled ordinary contexts, each built with the `bucket_by` attribute and every attribute the flag's rule clauses read; prints each context's served value and reason; compares the share of sampled contexts that reach the moving part with the step within a binomial tolerance. A context missing an attribute a clause reads is a config error (64). Evaluate calls are paced (`contexts.min_call_interval_seconds`, default 1 s) and a rate-limited call is retried with backoff; when LaunchDarkly keeps refusing, a CLI call fails, or the run reaches its time limit (default 540 s, so it ends inside a 10-minute tool call), it prints what it evaluated with `"complete": false`, the count evaluated and the reason, never a pass: exit 1 if a context it got to was already wrong, else 66. Exit 0 as expected, 1 not. |
| `nr_gate.py --config <c> --since <ms> --until <ms> --step <pct> [--pooled]` | runs the gates with section 6.6 rules against the step in force for that window; prints per-rule results and the verdict; exit per 6.5. `--pooled` judges a whole step (section 7 condition 9): errors gates use only the rate prong and `max_count` gates pass. Never touches LaunchDarkly. |
| `rollout_state.py <sub> --folder <f>` | `init`, `approve` (quote and hashes), `calibrate` (quote, re-binds hashes), `windows` (due windows from `last_end`, each `[start, end, step]`), `record-check`, `record-pooled` (a check over the whole step, section 7), `record-uncovered`, `adopt-baseline`, `lease claim\|refresh\|release`, `open-trip`, `resolve-trip`, `finish`, and `validate-config`, which lists every problem in `config.json` and needs no state file. Coverage is reported by `policy.py`. Every read-modify-write runs under the lock of section 12.1; a held lock exits 1. Atomic writes (temp file + rename, retry on Windows sharing errors). |
| `policy.py --folder <f> --now <ms> --live-version <v>` | section 7; exit 0 allowed, 1 not allowed (prints why). |
| `watchdog.py check\|install\|uninstall [--registry <dir>] [--now <ms>]` | section 8.1. `check` exits 1 when it raised a new stale alert, 0 otherwise (a rollout still stale after its first alert, or a recovery notice); a `--registry` that is not a folder is 64. A rollout with no lease or an unreadable state counts as stale. The notifier is an injected callable so tests send nothing. |

### 12.1 State lock

Writers of `state.json` take `<state>.lock`, created exclusively. A
writer waits up to 10 seconds; a lock older than 10 minutes is broken as
stale. `ld_step.py` re-reads the state under the lock before saving.

`skills/pr-tooling/pr-autopilot/scripts/nrql.py` already does newrelic
CLI discovery and account resolution. Use it as the pattern; `rm_common.py`
implements its own, since skills install separately and cannot import
across skill folders.

## 13. Testing

- Unit tests for every script with fake `ldcli` and `newrelic` runners
  (injected callables, as the pr-autopilot and pr-watch tests do).
- Must cover: the version guard and the only-the-moving-part assert (a
  fake that changes another rule makes `ld_step.py` exit 2, and so does a
  fake whose version moves between read and write); the `init` sequence
  order; fallthrough
  and rule steps; weight arithmetic in thousandths; the 0%-before-on
  trap; cap splitting and the capped-FACET `thin` verdict; each rule type
  at, below and above threshold and below `min_n`; exclusions; the hard
  thresholds; window splitting and uncovered windows; lease claim on a
  fresh vs stale heartbeat; every `policy.py` condition failing alone;
  config-hash change blocking automatic steps; calibration re-binding the
  hashes; the watchdog alerting once per stale episode, once on recovery,
  and never writing to a rollout folder.
- Fixtures contain no real account ids, keys or site ids.
- `python scripts/validate.py` passes.

## 14. Left to the builder

- Exact `config.json` and `state.json` keys, and the placeholder syntax
  in gate query templates.
- The binomial tolerance in `ld_served.py` and the default sample size.
- The harness cron tool's exact API, expiry behaviour and how `tick`
  re-arms it (verify against the live tool).
- The OS notification mechanism per platform and the scheduler commands
  `watchdog.py install` runs (verify on the machine).
- Wording of the mode files, within the rules above.
