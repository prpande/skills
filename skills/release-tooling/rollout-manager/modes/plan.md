# plan `<flag> [change] [duration] [impact]`

A new rollout, from a flag nobody outside internal contexts is served yet.
The result is a plan the user approves once. That approval authorizes step 0
and the 1% calibration step, and nothing past 1%.

Ask for whichever input is missing, one question per turn: the flag key, the
change (PR, branch or code path), the duration, and the impact (`low`,
`normal` or `high`). The impact is about how much evidence the change needs
before it ramps. It is not the size of the PR.

## 1. Create the folder and read the flag live

1. Pick the rollout folder (`references/rollout-folder.md`) and create it.
2. Write `config.json` with `schema_version` and the `flag` section first, then check it and read the flag.
   Stop on any problem, fix it and rerun:
   ```
   python "<skill>/scripts/rollout_state.py" validate-config --folder "<folder>" --only schema_version,flag
   python "<skill>/scripts/ld_state.py" --config "<folder>/config.json"
   ```
3. If the moving part or any rule serves the new path to anyone outside
   internal contexts, stop. This is a rollout in flight: switch to
   `modes/adopt.md`.
4. Run `python "<skill>/scripts/rollout_state.py" init --folder "<folder>"`.

## 2. Read the change

Find:
- where the flag is read, and its code default;
- which endpoints and downstream calls switch;
- what telemetry marks the flag path (an attribute, a path, a service);
- for app flags, the first app version with the wiring (`references/app-read.md`).

If nothing in telemetry tells the flag path from the control, say so now and
propose the split: a path attribute the change should add, or a site cohort
read from the bucketing. Do not discover this at 1%.

## 3. Find the traffic shape

Run ad-hoc NRQL through `newrelic nrql query`, with epoch `SINCE`/`UNTIL`.
Find the daily volume per affected endpoint and the daily peak hour. Set
`ladder.step_window_utc` to an hour or two before the weekday peak. A
write path with too little volume for rates gets the write-path gate in
`references/gates.md`.

From the volume, write down in the plan:
- `hard.min_rows_for_rate`, which every config sets. Propose 1,000: below
  that, a 0.1% rate is one error, not a rate;
- the hard rule as it applies: with fewer than `hard.min_rows_for_rate`
  flag-path rows per window, an error trips but only errors at 2+ sites
  turn the flag off. If no window at any step reaches that many rows, say
  that the rate prong never fires for this flag;
- the steps whose windows will be `short`, and how many days each needs to
  reach every gate's `min_n` across the step. Those steps wait for the
  user's go until a pooled check is clean.

## 4. Build the ladder from duration and impact

- **Steps.** Default: 1 → 10 → 25 → 50 → 75 → 100. `low` impact may drop
  25 and 75. `high` adds 5 after 1.
- **Spread the duration over the steps, under these floors:**
  - the 1% step spans at least one full weekday peak;
  - 75% spans at least one full weekday, because 100% removes the control;
  - no step is shorter than two check intervals at its cadence;
  - steps land only inside `step_window_utc` on `step_days`.
- **If the duration cannot meet the floors,** say by how much, and offer the
  shortest duration that can.
- **The dwell is a minimum.** A step waits longer whenever its gate is not
  clean.
- **In `plan.md`,** write the ladder as a table: step, earliest date, dwell
  and who decides.

## 5. Write the gates, control and contexts

- **Gates:** the core gate from `references/gates.md`, on the endpoints the
  change touches, plus an extra for each thing the change can break without
  a 500. Say why each extra exists. The wrong-host gate lists only hosts
  the new path calls and the old path does not; name them and how you
  know, or leave the gate out when there are none.
- **Wider-outage check:** give each errors gate an `old_path` (the same
  error query and row count on traffic not on the new path) and a
  `downstream` entry for each downstream API the new path calls whose
  errors it counts. Before writing a `downstream` entry, run its query and
  show that the API's own telemetry carries a caller attribute that
  separates this service from other callers, with the values that go in
  `self`. Leave an API out when it has none, and say so in the plan.
- **Contexts:** the internal and excluded contexts, plus a sample source
  that yields real bucket keys and the attributes the flag's rules test.
- **Test environment:** ask which environment step 0 is rehearsed on, and
  put its key in `flag.test_environments`. `ld_step.py` refuses any
  `--environment` not listed there.
- **Validate the whole config first:**
  `rollout_state.py validate-config --folder <folder>`. Exit 64 lists
  every problem (missing keys, placeholder values such as `<identifier>`
  markers, `REPLACE`/`TODO`/`CHANGEME`, `example-` prefixes and all-zero ids,
  malformed gates, a gate account that `newrelic.accounts` does not
  define). Fix them all before
  running any gate.
- **Run every gate query once now,** over yesterday, to check that it parses
  and returns the shape its source kind expects. A gate that has never run
  is not a gate.

## 6. Write `plan.md`

`plan.md` covers, in this order:
1. The change and the flag, with the test environment key.
2. The ladder table.
3. The gates, with thresholds and minimum samples.
4. The control.
5. The authority table from `SKILL.md`. Include `auto_ceiling`, and whether
   the flag-off grant is kept.
6. These lines, verbatim:
   - "The flag-off grant acts only while a session is ticking this rollout."
   - "Approving this plan is the go for step 0 and for the 1% step; every step after 1% waits for calibration."
7. For app flags: the rollback-lag statement from `references/app-read.md`.
8. Cleanup: hold `hold_at_100_days` at 100%, then the removal PR, then archive.

Present the plan with the strongest case against it, then ask for approval
in one numbered question. Approval options: approve; change something; or
approve with the flag-off grant struck. On approval:

```
python "<skill>/scripts/rollout_state.py" approve --folder "<folder>" --quote "<the user's words>"
```

If the user strikes the grant, set `"flag_off_grant": false` before running
`approve`.

## 7. Step 0 and 1%

0. **Lease first:** `step.md` refreshes the lease and `ld_step.py` refuses
   a session that does not hold it, so claim it now. Use one `<owner-id>`
   for every rollout this session claims: the id in the `--owner` argument
   of the existing `/rollout-manager tick` job in `CronList`, or a fresh
   random one when there is no such job (section 8 reuses it):
   ```
   rollout_state.py lease claim --folder <folder> --owner-name "<session name>" --owner-id <owner-id> --now <ms>
   ```
1. **Test environment first:**
   `ld_step.py init --folder <folder> --quote "<approval quote>" --environment <test-env>`,
   where `<test-env>` is the key listed in `flag.test_environments` and
   shown in the approved plan. Exit 0 is required.
2. **Production:** `ld_step.py init --folder <folder> --quote "<approval quote>" --owner-id <owner-id>`.
   `init` refuses unless `<owner-id>` holds the lease. If someone has ramped the flag since section 1, `init` refuses: the flag
   is on and already serves the new path. Switch to `modes/adopt.md`.
3. **Served values:** `ld_served.py --config <folder>/config.json`, with a
   10-minute tool timeout (600000 ms). Internal contexts must get the new
   path. Read its exit codes as `modes/step.md` step 4 does.
4. **The 1% step:** `modes/step.md`, with `how go` and the approval quote.

## 8. Arm the schedule and the watchdog

**Schedule (`CronCreate`).**
- Work out the shortest cadence among this session's active rollouts,
  counting the one just claimed.
- If no `/rollout-manager tick` job exists in `CronList`, create one. If one
  exists with a longer interval than that cadence, delete it and create a
  replacement. Otherwise leave it:
  - `recurring: true`;
  - a cron at the shortest cadence, on an off-minute;
  - prompt `/rollout-manager tick --owner <owner-id>`, where `<owner-id>`
    is the id used to claim the lease in section 7.
- How the cron behaves:
  - Times are local, not UTC.
  - A job fires only while the session is idle, and may run up to half its
    period late (30 minutes at most).
  - Recurring jobs expire after 30 days. They fire a last time with a note
    saying so, and `tick` re-arms on that note.
- If the harness has no cron tool, say so. The user runs
  `/rollout-manager tick` by hand.

**Watchdog.**
- Check whether it is installed: `schtasks /Query /TN rollout-manager-watchdog`
  on Windows, `crontab -l` elsewhere.
- If missing, ask once whether to install it, explaining that it only
  alerts when no session is ticking this rollout.
- On the user's go, run `python "<skill>/scripts/watchdog.py" install`.

Commit the rollout folder to its local git.
