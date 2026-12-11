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

Only the session holding this rollout's lease steps it. A `tick` has just
refreshed the lease. Outside a tick, run `lease refresh` first, and stop if
it exits 1.

1. Run `ld_state.py --config <f>/config.json` and take the live version.
2. Run:
   ```
   python "<skill>/scripts/ld_step.py" step --folder <f> --to <pct> --expect-version <live version>
     --comment "<from>% -> <to>% (<auto: policy clean | go: \"<quote>\"> <date>)" --how auto|go [--quote "<quote>"] --owner-id <owner-id>
   ```
   `ld_step.py` enforces the authority itself:
   - it refuses unless `--owner-id` is the `owner_id` of the lease in `state.json`,
     checked again under the state lock just before the write;
   - `auto` re-runs `policy.py` and goes only to its `next`;
   - `go` needs `--quote`, and a step to the percentage already live sends no write and
     records no step, so the dwell timer, trips and checks are untouched;
   - both refuse when the live version differs from the last verified one.
   A moving part that serves a fixed variation becomes a rollout only
   through `go` or `off`.
3. Act on the exit code:
   - **0:** verified. The version moved by exactly one, only the moving part
     changed, and its weights are the target.
   - **1:** refused, and nothing was written. Report the reason. A version
     or weight mismatch means someone else changed the flag: open an
     `outside-change` trip and ask for `adopt`.
   - **2:** the flag may have changed and something is wrong. The result
     says which:
     - `assert failed`: the check after the write failed;
     - `verified, not saved`: the flag moved but `state.json` did not;
     - `unknown`: the update failed and the re-read failed too.
     For any of these, report the problems at once, push a notification
     and open a trip with `--kind assert-failed`. Make no further change
     until the user decides. The snapshot in `ld-snapshots/` shows the flag
     as it was before.
4. Run `ld_served.py --config <f>/config.json` with a 10-minute tool
   timeout (600000 ms): it paces its calls and stops itself at 9 minutes.
   - **0:** served values are as expected. If the sample saw zero hits,
     `sample.detects_zero` is false and the step is above 0%, the sample
     was too small to tell a step that serves nobody from a correct one:
     report the served share as unconfirmed. The pooled check over the step
     covers it, and a step with no flag-path rows is never clean.
   - **1:** at 0%, this includes a sampled context that individual or context
     targeting still serves the new path and that is not a listed internal
     context (contexts served by another unchanged rule are not counted). Report which contexts got what, open a trip with
     `--kind served-mismatch` and push a notification. With
     `"complete": false` the run stopped early after a wrong context:
     report "N contexts wrong, the rest unchecked" with `evaluated` and
     `incomplete_reason`.
   - **64 or 66:** the served check did not finish: bad usage, `ldcli` or
     the evaluate call failed, an evaluation returned an error or a
     non-Boolean value, LaunchDarkly kept rate limiting it, or it reached
     its time limit. Once evaluations have started, a 66 still prints what
     was evaluated, with `"complete": false`, `evaluated` and
     `incomplete_reason`; every context it got to was as expected, and a
     partial result is never a pass. Report that the served values are
     unchecked, push a notification and open a trip with
     `--kind served-mismatch`.
5. Report one line: flag, from → to, version, time Z, "verified" (add
   "served values unchecked" or the mismatch when step 4 did not exit 0).
   Push a notification.
6. For a `go` step, add a row to `decisions.md` with the quote.
