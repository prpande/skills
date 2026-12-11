# The rollout folder

One folder per flag, outside any public repo. Default
`<docs-root>/<Effort>/rollouts/<flag-key>/`, committed to that docs repo's
local git and never pushed. If there is no effort folder, ask where.

| File | Written by | Holds |
|---|---|---|
| `plan.md` | session; the user approves it | ladder, dwell, gates, control, authority, cleanup, in prose |
| `config.json` | session at plan time | everything the scripts read |
| `state.json` | scripts only (`rollout_state.py`, `ld_step.py`) | approval, steps, checks, coverage, trips, lease |
| `checks/<window-end>.md` | session | one report per check (see `reporting.md`) |
| `decisions.md` | session | one row per question to the user |
| `ld-snapshots/<version>.json` | `ld_step.py` | the full flag JSON before each write |
| `state.json.lock` | scripts only | the OS lock that serialises writers; left in place, safe to ignore, never delete while a script runs |

Never edit `state.json` by hand or with an editor tool. Every change goes
through a script, so the record of approvals and steps stays trustworthy.

Both JSON files carry `"schema_version": 1`. The scripts refuse any other
value. Times are epoch milliseconds, UTC. Weights are thousandths, so 1% =
1000 and the total is 100000.

## `config.json`

| Key | Meaning |
|---|---|
| `flag.project`, `flag.environment`, `flag.key` | LaunchDarkly project, environment and flag key |
| `flag.kind` | `backend` or `app` (see `app-read.md`) |
| `flag.new_path_variation` | the variation value that means "new path", usually `true` |
| `flag.moving_part` | `"fallthrough"` or `{"rule_id": "<rule _id>"}`: the only part a step changes. One rule id serves every environment: LaunchDarkly may generate rule ids per environment, so a rule-moving flag whose test environment uses another id cannot run `ld_step.py` there (`--environment`), and step 0 on that environment applies only to a fallthrough moving part |
| `flag.rule_label` | optional, e.g. `"iOS {pct}%"`: a rule step also renames the rule |
| `flag.test_environments` | environment keys `ld_step.py --environment` may target, e.g. `["test"]`; empty or missing means none |
| `flag.context_kind`, `flag.bucket_by` | the rollout's context kind and bucket attribute (`null` = key) |
| `flag.version_ceiling` | share of traffic that can read the flag at all: 1.0 for backend, the wired-build share for app flags |
| `ladder.steps` | ordered percentages, e.g. `[1, 10, 25, 50, 75, 100]` |
| `ladder.dwell_hours` | minimum hours per step, keyed by the step as text (`"10"`) |
| `ladder.auto_ceiling` | highest step the skill may take alone; capped at 50 whatever it says |
| `ladder.step_window_utc` | `"HH:MM-HH:MM"` inside one UTC day; steps land only inside it |
| `ladder.step_days` | e.g. `["Mon", "Tue", "Wed", "Thu"]` |
| `cadence` | `[{"max_pct": 1, "hours": 1}, ...]`: check interval per step band; the first band whose `max_pct` ≥ the step applies |
| `contexts.internal` | contexts that must get the new path: `[{"key", "attributes": {...}}]` |
| `contexts.internal_targets` | keys step 0 adds as individual targets |
| `contexts.excluded` | contexts that must not get the new path |
| `contexts.sample` | `{"fixed": [contexts]}` or `{"nrql": "<query>", "account", "key_field", "attribute_fields": {"<ld attr>": "<nr field>"}}` |
| `contexts.sample_size` | how many ordinary contexts `ld_served.py` evaluates (default 200) |
| `contexts.min_call_interval_seconds` | pause between `ld_served.py` evaluate calls (default 1); a 429 is retried after 2, 4, 8, 16 s (or the CLI's Retry-After), at most 60 s in total |
| `newrelic.accounts` | `{"<name>": "<account id>"}`; gates name an account |
| `newrelic.retention_days` | windows older than this cannot be checked (default 8); `approve` refuses unless it covers the slowest cadence plus the largest baseline `offset_hours`, 5 minutes of settle time and 30 minutes of late cron fire |
| `gates` | the core gate and extras (see `gates.md`) |
| `hard` | `{"min_sites": 2, "max_rate_pct": 0.1, "min_rows_for_rate": 1000, "wrong_host_share": 0.5}`; every key is required; the rate counts toward `hard` only in a window with at least `min_rows_for_rate` flag-path rows |
| `exclusions` | `[{"where": "<NRQL condition>", "reason", "evidence"}]`: 500s that don't count |
| `flag_off_grant` | `true` unless the user struck it at approval |
| `rollback_lag_measured` | app flags: whether a flag-off's time to reach devices has been measured |
| `hold_at_100_days` | default 14 |

Every context in `contexts` must carry the `bucket_by` attribute (when it is
not the key) and every attribute the flag's rules test, or `ld_served.py`
refuses with exit 64. Without them an evaluation tests a context that real
traffic never sends.

`references/config.example.json` is a filled example with placeholder values.

## `state.json`

| Key | Written by | Meaning |
|---|---|---|
| `plan` | `approve` | `{approved_at, quote, plan_sha, config_sha}` |
| `calibrated` | `calibrate` | `{at, quote, check_end}`; accepting calibration re-binds both hashes |
| `flag_version`, `flag_weights` | `ld_step.py`, `adopt-baseline` | the last version the skill wrote or verified, and its moving-part weights |
| `steps[]` | same | `{from, to, version, at, how, quote}`; `how` is `init`, `auto`, `go`, `off` or `adopted` |
| `checks[]` | `record-check` | `{start, end, verdict, session_verdict, reason, report}` |
| `pooled[]` | `record-pooled` | `{start, end, verdict, report, recorded_at}`: checks over a whole step, needed after `short` or `empty` windows; each starts between the flip and the point its evidence starts counting (the flip, or plan approval for an adopted step) and ends after the previous one |
| `uncovered[]` | `windows`, `record-uncovered` | `{start, end, why}` |
| `last_end` | same | end of the last window checked or written off |
| `trips[]` | `record-check`, `record-pooled`, `open-trip` | `{id, opened_at, kind, summary, resolved_at, resolution}`; a trip from a pooled check also carries `source: "pooled"` |
| `lease` | `lease` | `{owner_name, owner_id, heartbeat_at}` |
| `done` | `finish` | the rollout is over |

The current step is the last entry's `to`. Its flip time is that entry's `at`.

## `rollout_state.py` commands

All take `--folder <dir>`.

| Command | Use |
|---|---|
| `init` | create `state.json` (refuses if one exists) |
| `approve --quote "<user's words>"` | record approval and hashes; register for the watchdog |
| `calibrate --quote ... --check-end <ms>` | accept the calibration check; it must start after approval |
| `windows --now <ms>` | due windows from `last_end` as `[start, end, step]`, closed at every flip; records windows past retention as uncovered |
| `record-check --start --end --verdict --report [--session-verdict --reason]` | record a check; the span must fit one cadence window and not cross a flip, so record one check per due window; a script trip or hard opens a trip, whatever the session verdict |
| `record-pooled --start --end --verdict --report` | record a pooled check over the step; it starts between the current flip and the point its evidence starts counting (the flip, or plan approval for an adopted step), ends after the newest pooled check's end, and may span many windows; a trip or hard opens a trip (`source: "pooled"`) unless a pooled check already opened one as bad or worse for the step, open or resolved |
| `record-uncovered --start --end --why` | a window that could not be checked |
| `adopt-baseline --version --new <thousandths> --at <ms> [--quote]` | take over a live flag's state |
| `open-trip --kind --summary` / `resolve-trip --id --resolution` | trips outside checks (e.g. an outside flag change) |
| `lease claim\|refresh\|release --owner-name --owner-id --now [--go-quote]` | one session per rollout; `--now` ahead of the clock is refused |
| `finish --quote` | done; release the lease; unregister |
| `validate-config [--only <keys>] [--allow-placeholders]` | check `config.json` against what the scripts read; prints a JSON list of `{path, problem}` and exits 64 when it is not empty, 0 with `[]`. Needs no `state.json`. `--only schema_version,flag` limits the report to those top-level keys while the file is half-written; `--only schema_version,flag,contexts,newrelic` works the same for an adopted flag; names are stripped and an unknown name exits 64. `--allow-placeholders` accepts `<identifier>` markers (such as `<app-name>`), `REPLACE`/`TODO`/`CHANGEME`, `example-` prefixes and all-zero ids, which are otherwise problems |
