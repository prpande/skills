# tick `[--owner <owner-id>]`

One scheduled pass. Read `~/.claude/rollout-manager/active.json`. Work only on
rollouts whose `state.json` lease `owner_id` equals `--owner`.

A run by hand without `--owner`:
- If the lease's `owner_name` is this session, use the lease's `owner_id`.
- Otherwise the rollout belongs to another session. Report it and leave it.

Take one rollout at a time, in this order:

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
   1. Run `nr_gate.py --config <f>/config.json --since <s> --until <e> --step <current>`.
   2. Exit 64: stop this rollout and report the config error.
   3. Exit 66: the window stays due. Report it and try again next tick.
      After two failed ticks, run `record-uncovered --why "newrelic unavailable"`.
   4. Judge what the script cannot:
      - Is a 500 from a downstream failure? Prove it on routes that never
        read the flag before treating it as excluded, and treat it so only
        through a config change.
      - Is a latency trip driven by one or two sites? Compare each with its
        own four-week history.
      - If your verdict differs from the script's, it needs a written reason.
   5. Write `checks/<window-end ISO>.md` per `references/reporting.md`.
   6. Run `rollout_state.py record-check --start <s> --end <e> --verdict <script verdict> --report <path>`.
      Add `--session-verdict <v> --reason "<why>"` only when your verdict
      differs.
   7. `trip`: push a notification and report "RULE TRIPPED".
   8. `hard`: push a notification. If `flag_off_grant` is true, run
      `modes/off.md` now, then stop this rollout's tick.
3. Once a step has had at least one full window, also run the latency gates
   from the flip time to the last window end. Report them beside the
   per-interval values. This run is not recorded as a check.
4. The first window after a step starts at the previous check's end and
   spans the flip. Its report says so.

## 4. Steps

1. Run `policy.py --folder <f> --now <ms> --live-version <v>`.
2. **Exit 0:** run `modes/step.md` with `how auto`.
3. **Exit 1:**
   - **Only `within_auto_ceiling` fails** (or it fails together with
     `not_after_trip` for a resolved trip): ask the user for the go, once,
     with the evidence and the case against. Check `decisions.md` for an
     open question on this step first; don't ask twice.
   - **Calibration is the gap:** if `calibrated` fails and a full check
     after approval exists, ask the user to accept calibration once. Show
     the numbers, and any threshold you propose to change. Changes go into
     `config.json` before
     `rollout_state.py calibrate --folder <f> --quote "<words>" --check-end <ms>`.
   - **Otherwise** print the failing conditions in the tick line and wait.
4. **Step window.** If a step will be due but the next cron fire lands
   outside `step_window_utc`, create a one-off `CronCreate` job
   (`recurring: false`) at the window's start, converted to local time, with
   the same tick prompt.

## 5. At 100%

Once `hold_at_100_days` has passed with no open trip, move to
`modes/cleanup.md`.

## 6. End of tick

- Print one line per rollout (`references/reporting.md`). Nothing else
  unless something is not clean.
- If this fire says it is the cron job's last run (30-day expiry), create
  the same recurring job again.
- Commit the rollout folders to their local git.
