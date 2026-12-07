# step `<flag> <to> [quote]`

One change to the moving part's percentage.

## When a step may run

Only in one of these cases:
- `how auto`: `policy.py` exited 0 in this same tick.
- `how go`: the user's own words, or a relay that verifies as theirs, name
  this step. Quote them.

A step to 75% or 100% is always `go`, and so is any step after a trip. At
100% the control path disappears, so the go request says that in its own
line.

## Do it

1. Run `ld_state.py --config <f>/config.json` and take the live version.
2. Run:
   ```
   python "<skill>/scripts/ld_step.py" step --folder <f> --to <pct> --expect-version <live version>
     --comment "<from>% -> <to>% (<auto: policy clean | go: \"<quote>\"> <date>)" --how auto|go [--quote "<quote>"]
   ```
3. Act on the exit code:
   - **0:** verified. The version moved by exactly one, only the moving part
     changed, and its weights are the target.
   - **1:** refused, and nothing was written. Report the reason. A version
     or weight mismatch means someone else changed the flag: open an
     `outside-change` trip and ask for `adopt`.
   - **2:** written, but the check after the write failed. Report the
     problems at once, push a notification, and open a trip with
     `--kind assert-failed`. Make no further change until the user decides.
     The snapshot in `ld-snapshots/` shows the flag as it was before.
4. Run `ld_served.py --config <f>/config.json`.
   - Exit 1: report which contexts got what.
   - Open a trip with `--kind served-mismatch` and push a notification.
5. Report one line: flag, from → to, version, time Z, "verified". Push a
   notification.
6. For a `go` step, add a row to `decisions.md` with the quote.
