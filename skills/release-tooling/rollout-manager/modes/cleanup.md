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

## 3. Archive

Archive the flag only after the PR is merged and deployed everywhere, and
only on the user's go. Archiving first serves the off variation, which is the
old path.

## 4. Finish

```
python "<skill>/scripts/rollout_state.py" finish --folder <f> --quote "<the user's words>"
```

This releases the lease and removes the rollout from the watchdog registry.
If this session holds no other rollouts, delete the tick job with
`CronDelete`.
