# cleanup `<flag>`

Runs after `hold_at_100_days` at 100% with no open trip.

## 1. Ask about the removal PR

Ask the user before opening the removal PR. Never open it unasked.

## 2. The PR

It removes:
- the flag read and its code default;
- sample-rate keys and telemetry attributes that exist only for the rollout;
- the old path, when the plan says so.

The PR body lists every removed telemetry attribute, so the dashboards and
alerts that read them get retired too. Afterwards, `git grep` for the flag
key and its constant must come back empty.

## 3. Finish when the PR merges

The PR deletes the telemetry the gates filter on, so a tick after the deploy
reads an empty window and records a false trip. When the removal PR merges,
before it deploys, run:

```
python "<skill>/scripts/rollout_state.py" finish --folder <f> --quote "<the user's words>"
```

This releases the lease and removes the rollout from the watchdog registry, so
no further gate checks run. Quote the user's go to merge. If this session holds
no other rollouts, delete the tick job with `CronDelete`.

## 4. Archive

Archive the flag only after the PR is merged and deployed everywhere, and
only on the user's go. Archiving first serves the off variation, which is the
old path.

Before asking, run
`ldcli flags get-status-across-environments --project <p> --flag <k> -o json`.
A `lastRequested` in any environment within the last 7 days means some client
still evaluates the flag, for example through a key mapper that `git grep`
cannot see. Report it and do not archive until it is older.

## 5. Remove the watchdog task

If `~/.claude/rollout-manager/active.json` has no rollouts left, offer to run
`python "<skill>/scripts/watchdog.py" uninstall`. It removes the OS scheduled
task that runs the watchdog check.
