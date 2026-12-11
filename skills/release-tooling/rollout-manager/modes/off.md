# off `<flag> [reason]`

Sets the moving part to 0%. The flag stays on, so internal contexts keep the
new path and the off variation is never served by accident.

## When off may run

Only in one of these cases:
- **Under the grant:** a window's own check returned `hard` and `config.json`
  has `"flag_off_grant": true`. Run it as soon as `nr_gate.py` returns exit 2,
  before any diagnostic query, report or check record, then report. A pooled
  check's `hard` never runs `off`; it opens a trip and waits for the user.
- **On request:** the user's own words ask for it. Quote them.

A trip, a latency regression, one site's errors or an extra failing is
report-only. Those never trigger `off` without the user's words.

## Do it

1. Run `ld_state.py` and take the live version. `off` works even after an
   outside change, and even when the moving part serves a fixed variation.
2. Run:
   ```
   python "<skill>/scripts/ld_step.py" step --folder <f> --to 0 --expect-version <live version>
     --comment "flag-off: <hard verdict at <window end Z> | go: \"<quote>\">" --how off [--quote "<quote>"]
   ```
   `--quote` is optional only under the grant; without `"flag_off_grant": true`
   the script refuses `off` unless `--quote` holds the user's words.
3. Act on the exit code the same way as `modes/step.md`.
4. Once the write is verified, run
   `rollout_state.py open-trip --kind flag-off --summary "<reason>"` and push
   a notification, before any further check.
5. Run `ld_served.py` with a 10-minute tool timeout (600000 ms); it stops
   itself at 9 minutes. Ordinary contexts must now get the old path. Exit 1,
   64 or 66 is not a reason to skip step 4: report the contexts that got the
   new path (with `"complete": false`, add that the rest are unchecked) or
   that the served values are unchecked, open a trip with
   `--kind served-mismatch` and push a notification. Then report in one
   line with the evidence.
6. **App flags:** say that devices pick up the change on their next flag
   update or restart. When the rollback lag has been measured, give it.

Turning the flag path back on is a `go` step (`modes/step.md`) to a
percentage the user names. It is never automatic.

At 0% the rollout is paused, not over: ticks and the watchdog keep running.
When the user says the rollout is stopped for good, run
`rollout_state.py finish --folder <f> --quote "<the user's words>"`, which
releases the lease and removes it from the watchdog registry.
