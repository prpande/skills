# tick `[--owner <owner-id>]`

One scheduled pass. Read `~/.claude/rollout-manager/active.json`. Work only on
rollouts whose `state.json` lease `owner_id` equals `--owner`.

A run by hand without `--owner`:
- If the lease's `owner_name` is this session, use the lease's `owner_id`.
- Otherwise the rollout belongs to another session. Report it and leave it.

Take one rollout at a time, in this order:

Every `--now <ms>` below is the current epoch in milliseconds. Get it with
`python -c "import time; print(int(time.time() * 1000))"`. A value ahead of
the clock is refused.

## 1. Heartbeat

`rollout_state.py lease refresh --folder <f> --owner-name <name> --owner-id <id> --now <ms>`.
Exit 1 means another session holds the lease. Report it and skip this
rollout.

## 2. Outside changes

Run `ld_state.py`. If the live version differs from `state.flag_version`:
1. Run `rollout_state.py open-trip --kind outside-change --summary "<v_old> -> <v_new>: <what changed>"`,
   unless an open `outside-change` trip already exists.
2. Push a notification. Ask the user to run `adopt`.
3. Keep going with step 3. Health still matters, and `off` under the grant
   still works against the live version. Only steps are blocked.

## 3. Checks

1. Run `rollout_state.py windows --folder <f> --now <ms>`. It lists the due
   windows and writes off any that are past New Relic retention.
2. For each due window, oldest first:
   1. Each window is `[start, end, step]`. Run
      `nr_gate.py --config <f>/config.json --since <start> --until <end> --step <step>`.
   2. Exit 64: stop this rollout and report the config error. If the error
      is a missing `hard.min_rows_for_rate`, propose 1,000 per `modes/plan.md`
      section 3; adding it needs the user's go, then re-approval.
   3. Exit 66: stop checking this rollout for this tick, and record no later
      window. The window stays the earliest due one and is tried again next
      tick. `windows` writes it off once it is past New Relic retention. To
      write it off sooner, only on the user's say-so, run
      `rollout_state.py record-uncovered --folder <f> --start <s> --end <e> --why "newrelic unavailable"`.
   4. Exit 2 (`hard`) and `flag_off_grant` is true: run `modes/off.md` now,
      before any query, report or record, whatever your own verdict. Then
      carry on with the steps below to record the check and report, and stop
      this rollout's tick after them.
   5. Exit 5 (`empty`): no flag-path rows in the window. Tell which kind
      with one count of all the service's transactions over the same window,
      from the account the errors gate reads: about zero is `ingest` (New
      Relic received nothing, or the service was down); normal volume is
      `dark` (the new path got no traffic: targeting, routing or another
      flag upstream). Put the kind in the report and the tick line, and push
      a notification for the first `empty` window in a run of them.
   6. Judge what the script cannot:
      - Is a 500 from a downstream failure? Prove it on routes that never
        read the flag before treating it as excluded, and treat it so only
        through a config change.
      - Is a latency trip driven by one or two sites? Compare each with its
        own four-week history.
      - If your verdict differs from the script's, it needs a written reason.
   7. Write `checks/<window-end epoch ms>.md` per `references/reporting.md`.
   8. Run `rollout_state.py record-check --start <s> --end <e> --verdict <script verdict> --report <path>`
      with the window's own `start` and `end`; a span longer than one cadence
      window or across a flip is refused.
      Add `--session-verdict <v> --reason "<why>"` only when your verdict
      differs. A script `trip` or `hard` opens a trip either way, so the
      next step waits for the user's go.
   9. Script `trip`: push a notification and report "RULE TRIPPED". When an
      errors gate's result has `outage.downgraded` true, the window would
      have been `hard` but the old path or a downstream API's other callers
      show the same errors: say "looks like a wider outage, not the flag",
      give its numbers, and ask the user whether to turn the flag off.
   10. Script `hard`: push a notification and report. If `off` ran under the
      grant, stop this rollout's tick.
3. Once a step has had at least one full window:
   - **Any check since the flip is `short` or `empty`:** run the pooled check only when
     a window has ended since the newest pooled check for this step. Run
     `nr_gate.py --config <f>/config.json --pooled --since <flip, or approval for an adopted step> --until <last window end> --step <current step>`.
     Write `checks/pooled-<end epoch ms>.md`, then run
     `rollout_state.py record-pooled --folder <f> --start <s> --end <e> --verdict <script verdict> --report <path>`.
     - Exit 64: stop and report.
     - Exit 66: skip the pooled check this tick, and do not ask the user for
       a go on `pooled_evidence` this tick. The next tick retries.
     - Exit 1 or 2 opens a trip, unless a pooled check already opened one as bad or worse for this step, so
       push a notification and report "RULE TRIPPED" (exit 1) or "HARD
       FAILURE" (exit 2). Exit 2 here never runs `off.md`.
     - Exit 4 or 5 records as it is; neither is evidence for a step.
   - **Otherwise:** run `nr_gate.py --pooled` over the same span and report
     the latency gates' values from it beside the per-interval values. This
     run is not recorded.
4. A window never spans a step. `windows` closes the open one at the flip and
   judges it at the old step, then starts the new cadence at the flip.

## 4. Steps

1. Run `policy.py --folder <f> --now <ms> --live-version <v>`.
2. **Exit 0:** run `modes/step.md` with `how auto` and `--to` the policy's
   `next`. `ld_step.py` re-runs the policy and refuses any other target.
3. **Exit 1:**
   - **Only `within_auto_ceiling`, `not_after_trip`, `no_open_trip` or
     `pooled_evidence` fail:** ask the user for the go, once, with the
     evidence and the case against. For `pooled_evidence`, give the pooled
     rows and errors per gate, and name the gates still below `min_n`.
     When the newest pooled check is `thin` (a capped query or New Relic
     unavailable), do not ask: report it and wait for a pooled check that
     is not `thin`.
     Check `decisions.md` for an open question on this step first; don't ask
     twice. For an open trip, ask whether it is closed as well. If the user
     says it is, run
     `rollout_state.py resolve-trip --folder <f> --id <trip id> --resolution "<the user's words>"`
     before the step, which then runs with `how go`.
   - **`last_check_clean` fails because the newest full check, or a newer
     shorter one, is `empty`:**
     report "no flag-path traffic since <end of the last window with
     flag-path rows>", with the kind (`ingest` or `dark`). Never step on it
     alone. Ask the user for the go once, as above, only when every other
     failing condition is one of the four in the bullet above and neither
     that bullet's `thin` rule nor an exit 66 in section 3 this tick applies; otherwise
     print the failing conditions in the tick line and wait.
   - **Calibration is the gap:** if `calibrated` fails and a full check
     after approval exists, ask the user to accept calibration once. Show
     the numbers, and any threshold you propose to change. Changes go into
     `config.json` before
     `rollout_state.py calibrate --folder <f> --quote "<words>" --check-end <ms>`.
   - **Otherwise** print the failing conditions in the tick line and wait.
4. **Step window.** If a step will be due but the next cron fire lands
   outside `step_window_utc`, create a one-off `CronCreate` job
   (`recurring: false`) with the same tick prompt. Take its schedule from
   `next_step_window.cron` in the `windows` output, which is the next window
   start in local cron fields.

## 5. At 100%

Once `hold_at_100_days` has passed with no open trip, move to
`modes/cleanup.md`.

## 6. End of tick

- Print one line per rollout (`references/reporting.md`). Nothing else
  unless something is not clean.
- If this fire says it is the cron job's last run (30-day expiry), create
  the same recurring job again.
- Commit the rollout folders to their local git.
