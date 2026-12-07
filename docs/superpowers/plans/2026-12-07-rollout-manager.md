# rollout-manager Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build the `rollout-manager` skill: mode files that run a staged LaunchDarkly rollout from a Claude session, and seven small tested scripts for the parts that must be exact.

**Architecture:** Stdlib Python scripts under `skills/release-tooling/rollout-manager/scripts/`, each with a `main(argv, *, run=..., ...)` entry point. External CLIs (`ldcli`, `newrelic`) and OS calls are injected, so tests use fakes. All rollout state lives in a rollout folder outside the repo (`plan.md`, `config.json`, `state.json`, `checks/`, `ld-snapshots/`). Mode files tell the session when to call which script and what to judge itself.

**Tech Stack:** Python 3.11+ stdlib, `unittest` tests run by `pytest`, `ldcli`, `newrelic` CLI.

**Spec:** `docs/superpowers/specs/2026-12-07-rollout-manager-design.md`

## Global Constraints

- Stdlib only. UTF-8 for every file read and write and every subprocess (`encoding="utf-8"`).
- Network access only through the `ldcli` and `newrelic` CLIs. Every path comes in as an argument.
- Each script prints JSON on stdout and one short human line on stderr.
- Exit codes: 64 for a config or usage error, 66 when the CLI or account is unavailable. Per-script codes are given in each task.
- `config.json` and `state.json` carry `"schema_version": 1`, and scripts refuse any other value with exit 64.
- Every timestamp is epoch milliseconds (UTC). Every LaunchDarkly weight is in thousandths: 1% = 1000, and the weights sum to 100000.
- Nothing org-specific goes in the repo: no account ids, app ids, service names, segment keys or site ids, including in fixtures and examples.
- On Windows, subprocesses start with `creationflags=subprocess.CREATE_NO_WINDOW` and `stdin=subprocess.DEVNULL`.
- File writes are atomic: write a temp file in the same folder, then `os.replace`. On `PermissionError`, retry 5 times with 0.2 s sleeps.
- Code comments follow the global rule: none unless they carry a non-obvious why.

## Review Focus

1. **An off-ladder or 0-weight moving part on adopt** (e.g. a hand-set 37%, or a rule with a fixed variation instead of a rollout). Expected: `ld_state` reports it, and the next rung is the first ladder step above it. Pinned in Task 2 and Task 7.
2. **A `newrelic` query that errors or returns non-JSON in the middle of a gate run.** Expected: the gate exits 66 or `thin`, never `clean`, and partial results are never scored. Pinned in Task 5.
3. **A clock or window edge.** A window that ends exactly at `now`, a check due while the step window wraps midnight (rejected as a config error), a DST-free UTC weekday at 23:59. Expected: no window is checked twice and none is skipped. Pinned in Task 4 and Task 7.
4. **`state.json` written by two processes at once** (a tick and a manual `step` from another terminal). Expected: the lease stops the second process, and the atomic write never leaves half a file. Pinned in Task 4.
5. **A flag JSON with no `fallthrough.rollout`** (fixed variation) or **a rule id that no longer exists.** Expected: `ld_step` exits 1 with the reason and writes nothing. Pinned in Task 3.

---

## File structure

```
skills/release-tooling/rollout-manager/
  SKILL.md
  modes/plan.md adopt.md tick.md step.md off.md status.md cleanup.md
  references/rollout-folder.md gates.md app-read.md reporting.md ldcli.md
  references/config.example.json
  scripts/rm_common.py ld_state.py ld_step.py ld_served.py nr_gate.py
          rollout_state.py policy.py watchdog.py
skill-tests/rollout-manager/tests/
  __init__.py fakes.py test_rm_common.py test_ld_state.py test_ld_step.py
  test_ld_served.py test_nr_gate.py test_rollout_state.py test_policy.py
  test_watchdog.py
README.md                      (row, install lines, design-doc links)
```

`skills/release-tooling/` is a new category folder. The validator treats category folders as transparent.

## Data shapes (all tasks use these)

`config.json`:

```json
{
  "schema_version": 1,
  "flag": {"project": "proj", "environment": "production", "key": "enable-x",
           "kind": "backend", "new_path_variation": true,
           "moving_part": "fallthrough", "rule_label": null,
           "context_kind": "user", "bucket_by": null, "version_ceiling": 1.0},
  "ladder": {"steps": [1, 10, 25, 50, 75, 100],
             "dwell_hours": {"1": 24, "10": 24, "25": 24, "50": 48, "75": 24, "100": 336},
             "auto_ceiling": 50, "step_window_utc": "04:00-06:00",
             "step_days": ["Mon", "Tue", "Wed", "Thu"]},
  "cadence": [{"max_pct": 1, "hours": 1}, {"max_pct": 25, "hours": 2},
              {"max_pct": 75, "hours": 6}, {"max_pct": 100, "hours": 24}],
  "contexts": {"internal": [{"key": "i-1"}], "internal_targets": ["i-1"],
               "excluded": [{"key": "x-1"}],
               "sample": {"fixed": [{"key": "s-1", "attributes": {}}]},
               "sample_size": 200},
  "newrelic": {"accounts": {"main": "0"}, "retention_days": 8},
  "gates": [],
  "hard": {"min_sites": 2, "max_rate_pct": 0.1, "wrong_host_share": 0.5},
  "exclusions": [{"where": "error.message LIKE '%downstream%'", "reason": "…", "evidence": "…"}],
  "flag_off_grant": true, "rollback_lag_measured": false,
  "hold_at_100_days": 14
}
```

- `moving_part` is `"fallthrough"` or `{"rule_id": "<id>"}`.
- When `rule_label` is set (e.g. `"iOS {pct}%"`), a rule step also renames the rule.
- `contexts.sample` is either `{"fixed": [...]}` or `{"nrql": "<query with SINCE {since} UNTIL {until}>", "account": "main", "key_field": "site", "attribute_fields": {"attr": "nrField"}}`.

A gate entry:

```json
{"name": "p95-vs-baseline", "role": "latency", "rule": "max_ratio_vs_baseline",
 "threshold": 1.5, "min_n": 50, "account": "main",
 "source":   {"kind": "raw", "query": "SELECT duration, site FROM T WHERE … SINCE {since} UNTIL {until} LIMIT MAX",
              "value_field": "duration", "stat": "p95", "sites_field": "site"},
 "baseline": {"kind": "raw", "query": "SELECT duration FROM T WHERE site IN ({sites}) … SINCE {since} UNTIL {until} LIMIT MAX",
              "value_field": "duration", "stat": "p95", "offset_hours": 168}}
```

**Roles:** `errors`, `wrong_host`, `latency`, `volume`, `cohort`, `extra`.

**Rules:** `max_count`, `max_rate` (with `per`, default 1000), `max_ratio_vs_baseline`, `max_ratio_vs_control` (with a `control` source), `min_share` and `max_share` (with `threshold`, or `threshold_factor` × expected share).

**Source kinds:**
- `aggregate`: one row with `value` and `n`.
- `facet`: rows with `facet`, `value` and optional `n`.
- `raw`: rows, scored with `stat` ∈ `p50|p95|p99|mean|count`.

**Placeholders:** `{since}`, `{until}`, `{sites}` (raw only, filled in chunks of 250 quoted ids) and `{exclusions}`.

`state.json`:

```json
{"schema_version": 1,
 "plan": null,            "calibrated": null,
 "flag_version": null,    "flag_weights": null,
 "steps": [],  "checks": [],  "uncovered": [],  "last_end": null,
 "trips": [],  "lease": null, "done": false}
```

- `plan` = `{"approved_at", "quote", "plan_sha", "config_sha"}`
- `calibrated` = `{"at", "quote", "check_end"}`
- `flag_weights` = `{"new": int, "old": int}`
- `steps[]` = `{"from", "to", "version", "at", "how", "quote"}`, where `how` ∈ `auto|go|init|adopted`
- `checks[]` = `{"start", "end", "verdict", "session_verdict", "reason", "report"}`
- `uncovered[]` = `{"start", "end", "why"}`
- `trips[]` = `{"id", "opened_at", "kind", "summary", "resolved_at", "resolution"}`
- `lease` = `{"owner_name", "owner_id", "heartbeat_at"}`

The current step is `steps[-1]["to"]`, and the flip time is `steps[-1]["at"]`.

---

### Task 1: Shared helpers and test fakes

**Files:**
- Create: `skills/release-tooling/rollout-manager/scripts/rm_common.py`
- Create: `skill-tests/rollout-manager/tests/__init__.py`, `fakes.py`, `test_rm_common.py`

**Interfaces:**
- Produces, in `rm_common`:
  - `SCHEMA_VERSION = 1`.
  - Exception classes: `UsageError` (exit 64), `Unavailable` (exit 66), `CliError(Exception)` (carries `.stdout`, `.stderr`).
  - File helpers:
    - `read_json(path) -> dict`
    - `write_json_atomic(path, obj, *, sleep=time.sleep) -> None`
    - `load_doc(path, kind: str) -> dict`, which checks the schema and raises `UsageError`
    - `file_sha(path) -> str` (sha256 hex)
  - Paths: `folder_paths(folder) -> dict` with keys `plan`, `config`, `state`, `checks`, `snapshots`.
  - Time:
    - `now_ms() -> int`
    - `iso_z(ms) -> str`
    - `parse_window(text) -> tuple[int, int]`, minutes from midnight; raises `UsageError` if end ≤ start
    - `weekday(ms) -> str` (`Mon`…`Sun`)
  - Rollout config:
    - `cadence_hours(config, pct) -> float`, from the first band with `pct <= max_pct`
    - `current_step(state) -> float | None`
  - CLI:
    - `find_cli(name, which=shutil.which) -> str`, which raises `Unavailable`
    - `run_json(argv, *, run=subprocess.run, timeout=120) -> object`. A nonzero exit or non-JSON stdout raises `CliError`; `FileNotFoundError` or `subprocess.TimeoutExpired` raises `Unavailable`.
  - `exit_for(exc) -> int`
- Produces, in `fakes.py` (the sys.path insert of the scripts folder, like `skill-tests/pr-watch/tests/fakes.py`):
  - `flag_json(...)` builds an LD flag document with:
    - variations `[{"_id": "v-true", "value": True}, {"_id": "v-false", "value": False}]`
    - `environments.<env>` = `{on, version, fallthrough, rules, targets, contextTargets, prerequisites, offVariation}`
  - `FakeLd` is a callable matching `subprocess.run(argv, **kw)`:
    - It answers `flags get`, `flags update --semantic-patch --data`, `contexts evaluate-instance` and `audit-log list`.
    - It applies `updateFallthroughVariationOrRollout`, `updateRuleVariationOrRollout`, `updateRuleDescription`, `addTargets` and `turnFlagOn`, and bumps the env version by 1 per update call.
    - Hooks: `.before_update` is a callable run before applying, used to simulate a concurrent writer. `.mutate_other` changes an unrelated rule during the update.
    - `.calls` records every argv.
  - `FakeNr` is a callable answering `nrql query`:
    - It looks up rows with a function `(query, since, until) -> list[dict]`, where `since` and `until` are parsed from the query.
    - `.fail_on` holds a substring that makes it return exit 1.
    - `.calls` records every argv.

- [ ] **Step 1: Write failing tests** `test_rm_common.py`:
  - `test_write_json_atomic_retries_permission_error`: patch `os.replace` to raise `PermissionError` twice. The file ends with the new content, and `sleep` was called twice.
  - `test_load_doc_rejects_unknown_schema`: `{"schema_version": 2}` raises `UsageError`.
  - `test_parse_window`: `"04:00-06:00"` gives `(240, 360)`; `"23:00-01:00"` raises `UsageError`.
  - `test_cadence_hours_bands`: the example config gives pct 1 → 1, 10 → 2, 50 → 6, 100 → 24.
  - `test_run_json_errors`: exit 1 raises `CliError`, stdout `"oops"` raises `CliError`, and `FileNotFoundError` raises `Unavailable`.
  - `test_weekday`: `weekday(1765152000000)` (2025-12-08T00:00Z) is `"Mon"`.
- [ ] **Step 2: Run** `python -m pytest skill-tests/rollout-manager/tests/test_rm_common.py -q`. Expected: FAIL (module missing).
- [ ] **Step 3: Implement `rm_common.py`** per the Interfaces block, plus `fakes.py`.
- [ ] **Step 4: Run** the same command. Expected: PASS.
- [ ] **Step 5: Commit** `git add skills/release-tooling skill-tests/rollout-manager` then `git commit -m "rollout-manager: shared helpers and test fakes"`.

### Task 2: `ld_state.py` (read and normalise)

**Files:** Create `scripts/ld_state.py` and `tests/test_ld_state.py`.

**Interfaces:**
- Consumes: `rm_common.run_json`, `find_cli`, `load_doc`.
- Produces:
  - `get_flag(config, *, run, ldcli="ldcli") -> dict` runs argv `[ldcli, "flags", "get", "--project", p, "--flag", k, "-o", "json"]`.
  - `normalise(flag: dict, env: str) -> dict` returns these keys:
    - `on`, `version`
    - `variations`: `[{"id", "value"}]`
    - `fallthrough`: a serve
    - `rules`: `[{"id", "description", "clauses", "serve"}]`
    - `targets`: `[{"value", "values", "context_kind"}]`, merging `targets` and `contextTargets`
    - `prerequisites`, `off_value`

    A serve is `{"value": v}` or `{"rollout": {"<json value>": weight}, "context_kind", "bucket_by"}`.
  - `moving_serve(norm, moving_part) -> dict` raises `UsageError` when the rule id is absent.
  - `moving_weights(norm, moving_part, new_value) -> {"new": int, "old": int}`. A fixed `{"value": v}` gives 100000 or 0.
  - `pct_of(weights) -> float` is `new / 1000`.
  - `diff_outside(before, after, moving_part, *, label_rule: bool) -> list[str]` returns a human line per difference outside the moving part. `version` is ignored. When `label_rule` is set, the moving rule's `description` is ignored too.
  - `main(argv, *, run, which)`: `--config <c>` prints `{"state": norm, "moving_weights": …, "pct": …}`. Exit 0, 64 or 66.

- [ ] **Step 1: Failing tests:**
  - `test_normalise_fallthrough_rollout`: the 10% fallthrough gives `moving_weights == {"new": 10000, "old": 90000}` and `pct_of == 10.0`.
  - `test_normalise_rule_rollout_and_unknown_rule`: rule `r-ios` at 25% reads correctly; `{"rule_id": "nope"}` raises `UsageError`.
  - `test_fixed_variation_moving_part`: a fallthrough `{"variation": 1}` (false) gives `{"new": 0, "old": 100000}`.
  - `test_off_ladder_weight_reported`: a 37% fallthrough gives `pct_of == 37.0`.
  - `test_diff_outside_detects_other_rule_and_target_changes`: a changed second rule gives one line naming its id; an added target gives one line. The moving part's weights changing gives `[]`.
  - `test_diff_outside_label_rule`: the moving rule's description changing is ignored only when `label_rule=True`.
  - `test_main_prints_json`: runs with `FakeLd`. The stdout JSON has `pct`, and the argv has no `--environment`.
- [ ] **Step 2: Run** `python -m pytest skill-tests/rollout-manager/tests/test_ld_state.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement `ld_state.py`.**
- [ ] **Step 4: Run** it again. Expected: PASS.
- [ ] **Step 5: Commit** with the message `rollout-manager: ld_state normalises flag state`.

### Task 3: `ld_step.py` (guarded write, then assert; init sequence)

**Files:** Create `scripts/ld_step.py` and `tests/test_ld_step.py`.

**Interfaces:**
- Consumes: `ld_state.get_flag`, `normalise`, `moving_weights`, `diff_outside`, and `rm_common` I/O.
- Produces:
  - `build_instruction(norm, flag_cfg, pct) -> list[dict]`:
    - It returns `updateFallthroughVariationOrRollout`, or `updateRuleVariationOrRollout` with `ruleId`.
    - `rolloutWeights` is `{new_id: round(pct * 1000), old_id: 100000 - that}`, plus `rolloutContextKind` (live value, else `flag.context_kind`) and `rolloutBucketBy` when present.
    - When `rule_label` is set, it appends `updateRuleDescription`.
  - `step(folder, to_pct, *, expect_version, comment, how, quote, env_override=None, run, ldcli, clock) -> tuple[int, dict]`:
    1. Read the live flag.
    2. Refuse (exit 1) if the version ≠ `expect_version`, the live moving weights ≠ `state.flag_weights` (when set), or the comment is empty. With `how == "off"` (only allowed with `to_pct == 0`), skip the stored-weights comparison, so flag-off works after an outside change; the version guard still applies, against the live version the caller read.
    3. Write `ld-snapshots/<version>.json`.
    4. Send `{"environmentKey", "comment", "instructions"}` via `flags update --semantic-patch --data <json>`.
    5. Re-read. Exit 2 if the version ≠ expected + 1, the moving weights ≠ target, or `diff_outside` is non-empty.
    6. On 0, update `state.json`: `flag_version`, `flag_weights`, and a `steps` entry (`at = clock()`).

    With `env_override`, it writes that env and leaves `state.json` untouched.
  - `init(folder, *, quote, run, ldcli, clock, env_override=None) -> tuple[int, dict]` runs, in order and skipping steps already satisfied:
    1. Moving part to 0%.
    2. `addTargets` with `variationId` = new, `values` = `contexts.internal_targets`, and `contextKind`.
    3. `turnFlagOn`.

    Each write is guarded and asserted like `step`, and only those changes may appear. It records a `steps` entry `{"from": null, "to": 0, "how": "init"}`.
  - `main(argv, ...)` takes the subcommand `step --folder --to --expect-version --comment --how auto|go|off [--quote] [--environment]`, or `init --folder --quote [--environment]`. Exit 0, 1, 2, 64 or 66.

- [ ] **Step 1: Failing tests:**
  - `test_fallthrough_step_weights_and_state`: 10 → 25 sends `rolloutWeights {"v-true": 25000, "v-false": 75000}` and keeps `rolloutBucketBy`. The state gets `flag_version` +1 and `flag_weights {"new": 25000, "old": 75000}`. The snapshot file exists.
  - `test_rule_step_with_label`: sends `updateRuleVariationOrRollout` with `ruleId`, plus `updateRuleDescription` `"iOS 25%"`. Exit 0.
  - `test_refuses_version_mismatch` and `test_refuses_weight_mismatch`: exit 1, no `flags update` call, and `state.json` unchanged.
  - `test_refuses_missing_rule_and_fixed_variation`: exit 1 with the reason and no write.
  - `test_other_rule_changed_exits_2`: with `FakeLd.mutate_other`, exit 2 and the state is not advanced.
  - `test_concurrent_writer_between_read_and_write_exits_2`: `before_update` bumps the version, so the post-write version is expected + 2. Exit 2.
  - `test_init_order_and_skip`: on a flag that is off with fallthrough 100% true, the update calls happen in order (weights 0 → addTargets → turnFlagOn). On a flag already at 0% and on, only addTargets is sent.
  - `test_env_override_leaves_state`: `--environment test` writes the test env, and `state.json` is unchanged.
  - `test_off_works_after_outside_change`: live weights differ from `flag_weights`. `--how off --to 0` with the live version → exit 0. `--how off --to 10` → exit 64.
- [ ] **Step 2: Run.** Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run.** Expected: PASS.
- [ ] **Step 5: Commit** with the message `rollout-manager: ld_step guarded writes and init`.

### Task 4: `rollout_state.py` (state, approval, windows, lease, trips, registry)

**Files:** Create `scripts/rollout_state.py` and `tests/test_rollout_state.py`.

**Interfaces:**
- Consumes: `rm_common`.
- Produces:
  - `registry_dir(env=os.environ) -> pathlib.Path` is `$ROLLOUT_MANAGER_HOME`, else `~/.claude/rollout-manager`.
  - Pure functions used by later tasks:
    - `due_windows(state, config, now_ms) -> dict` returns `{"due": [[s, e]], "expired": [[s, e]]}`. Windows run from `last_end` (else the current flip time) in cadence-sized pieces. Only whole windows count, and a window ending exactly at `now` is due. Windows older than `retention_days` are `expired`.
    - `gaps(state, since_ms, until_ms) -> list[[s, e]]` returns the parts of `[since, until)` not covered by `checks` and also listed in `uncovered`.
    - `open_trips(state) -> list`.
    - `lease_age_ms(state, now_ms) -> int | None`.
  - Subcommands, all `--folder <dir>`, all atomic writes:
    - `init`: refuses if `state.json` exists.
    - `approve --quote`: sets `plan` with the shas of `plan.md` and `config.json` and adds the folder to `registry_dir()/active.json` `{"rollouts": [{"path", "flag"}]}`.
    - `calibrate --quote --check-end <ms>`: refuses unless `plan` is set and a check with that `end` has `start >= plan.approved_at`. It sets `calibrated` and re-binds both shas in the same write.
    - `windows --now <ms>`: records the expired windows into `uncovered` with `why: "past retention"`, advances `last_end` past them, and prints `due`.
    - `record-check --start --end --verdict clean|trip|hard|thin --report <path> [--session-verdict --reason]`: refuses a session verdict without a reason, and refuses session `clean` over a script `thin`. It sets `last_end = max`. When the effective verdict is `trip` or `hard`, it opens a trip.
    - `record-uncovered --start --end --why`.
    - `adopt-baseline --version --new <thousandths> --at <ms> [--quote]`: sets `flag_version` and `flag_weights`, and appends a step with `how: "adopted"` and `to = new / 1000`.
    - `open-trip --kind --summary` and `resolve-trip --id --resolution`.
    - `lease claim|refresh|release --owner-name --owner-id [--go-quote] --now`. `claim`:
      - succeeds when there is no lease, or the owner is the same;
      - refuses (exit 1) when another owner's heartbeat is fresh (≤ 2 × the current cadence);
      - with a stale heartbeat, refuses unless `--go-quote` is given.
    - `finish --quote`: sets `done`, clears the lease, removes the folder from the registry.
  - Exit 0 ok, 1 refused, 64 usage.

- [ ] **Step 1: Failing tests:**
  - `test_init_refuses_existing`.
  - `test_approve_binds_hashes_and_registers`.
  - `test_calibrate_requires_post_approval_check_and_rebinds`: a check starting before `approved_at` is refused. After editing `config.json`, calibrate succeeds, and `plan.config_sha` equals the new sha.
  - `test_windows_split_and_catch_up`:
    - `last_end` = T and cadence 2 h. At now = T + 5 h, `due` is `[[T, T+2h], [T+2h, T+4h]]`.
    - At now = T + 4 h exactly, there are 2 windows.
    - A second call after both are recorded returns `[]`.
  - `test_windows_past_retention_recorded_uncovered`: a 9-day-old `last_end` with retention 8 records an uncovered entry, and the due windows start inside retention.
  - `test_record_check_rules`:
    - A session verdict without a reason is refused.
    - `thin` → session `clean` is refused.
    - A `trip` opens a trip.
    - `last_end` never moves backwards.
  - `test_gaps_reports_unchecked_interval`.
  - `test_lease_claim_fresh_stale_same_owner`.
  - `test_atomic_write_survives_replace_failure`: patch `os.replace` to raise `PermissionError` 6 times. Exit nonzero, and the old `state.json` is unchanged and parses.
  - `test_finish_unregisters`.
- [ ] **Step 2: Run.** Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run.** Expected: PASS.
- [ ] **Step 5: Commit** with the message `rollout-manager: rollout_state`.

### Task 5: `nr_gate.py` (queries, cap handling, rules, verdict)

**Files:** Create `scripts/nr_gate.py` and `tests/test_nr_gate.py`.

**Interfaces:**
- Consumes: `rm_common.run_json`, `find_cli`, `load_doc`.
- Produces:
  - `nrql(account_id, query, *, run, cli) -> list[dict]` runs argv `[cli, "nrql", "query", "--accountId", id, "--query", q]`. `CliError` raises `Unavailable` (exit 66).
  - `render(template, since, until, *, sites=None, exclusions="") -> str`:
    - Plain `str.replace` on the four placeholders.
    - It raises `UsageError` when the template lacks `SINCE {since}` or `UNTIL {until}`, or has `TIMESERIES` together with `FACET`.
  - `pull_raw(query_fn, template, since, until, *, cap=5000, min_span_ms=60000) -> tuple[list, bool]`. When a pull returns exactly `cap` rows, it halves the window recursively. The bool is True when a window at `min_span_ms` still hits the cap.
  - `facet_capped(rows, template) -> bool`: true when `len(rows)` equals the `LIMIT n` (MAX = 5000).
  - `stat(values, name) -> float`, with nearest-rank percentiles.
  - `run_source(src, since, until, *, query_fn, sites=None) -> dict` returns `{"value", "n", "rows", "capped"}`. Raw sources with `{sites}` run once per chunk of 250 and concatenate the rows.
  - `evaluate(gate, since, until, *, step_pct, config, query_fn) -> dict` returns `{"name", "role", "rule", "value", "threshold", "n", "result": "pass"|"fail"|"thin", "detail"}`:
    - Below `min_n` on any side, or a capped side (except `ranking: true`), gives `thin`.
    - A baseline shifts `since` and `until` back by `offset_hours`.
    - Expected share is `step_pct / 100 × version_ceiling`.
  - `errors_check(gate, …) -> dict`:
    - It runs `source` (facet by site) with `{exclusions}` = `AND NOT (w1) AND NOT (w2)…` and `n_source` (aggregate).
    - `hard` is true when sites with value > 0 ≥ `hard.min_sites`, or when the summed value / n × 100 > `hard.max_rate_pct`.
    - `excluded` lists one `{"reason", "count"}` per exclusion; for each, the source is run with `{exclusions}` = `AND (wi)`.
  - `wrong_host_check(gate, …) -> dict`: `hard` when any host row with n ≥ `min_n` has value / n > `hard.wrong_host_share`.
  - `verdict(results) -> str`: any hard → `hard`, else any fail → `trip`, else any thin → `thin`, else `clean`. `EXIT = {"clean": 0, "trip": 1, "hard": 2, "thin": 3}`.
  - `main(argv, *, run, which)`: `--config <c> --since <ms> --until <ms> --step <pct>` prints `{"verdict", "results", "excluded", "queries": [rendered]}`. Exit per `EXIT`, 64 or 66. It never calls `ldcli` (assert in tests).

- [ ] **Step 1: Failing tests:**
  - `test_render_requires_epoch_bounds_and_rejects_facet_timeseries`.
  - `test_pull_raw_splits_at_cap`: `FakeNr` returns 5000 rows for the whole window and 3000 for each half. The result is 6000 rows, not capped, from 3 calls.
  - `test_pull_raw_capped_at_min_span`: always 5000 rows, so `capped` is True and the gate result is `thin`.
  - `test_facet_at_limit_is_thin_unless_ranking`.
  - `test_rules_at_below_above_threshold`: for each rule type, the cases value == threshold → pass, above → fail (below for `min_share`), and n < `min_n` → thin.
  - `test_share_threshold_factor_uses_step_and_ceiling`: step 25 and ceiling 0.8 give an expected share of 0.2. With factor 0.8, a share of 0.15 fails and 0.17 passes.
  - `test_baseline_offset_and_site_chunks`: 600 sites → 3 baseline calls, and each baseline query has `since - 168h`.
  - `test_errors_one_site_trip_two_sites_hard`: one site with count 1 and `threshold` 0 → trip. Two sites → hard. 0.2% of n at one site → hard.
  - `test_exclusions_listed_with_counts`.
  - `test_wrong_host_hard`: host share 0.6 with n ≥ `min_n` → hard. Share 0.6 below `min_n` → thin.
  - `test_cli_error_mid_run_exits_66_not_clean`: `FakeNr.fail_on` matches the second gate. Exit 66, and stdout has no `"verdict": "clean"`.
  - `test_verdict_precedence`.
  - `test_never_calls_ldcli`.
- [ ] **Step 2: Run.** Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run.** Expected: PASS.
- [ ] **Step 5: Live shape check** (only if `newrelic` is on PATH with a profile): run `newrelic nrql query --accountId <id> --query "SELECT count(*) AS value FROM Transaction SINCE 1 hour ago"` and a `FACET appName LIMIT 2` query. Confirm the fake's row shape (`value`, `facet`) matches. If it differs, fix `FakeNr` and `run_source`. Record the shape in `references/gates.md` (Task 9).
- [ ] **Step 6: Commit** with the message `rollout-manager: nr_gate`.

### Task 6: `ld_served.py` (what is actually served)

**Files:** Create `scripts/ld_served.py` and `tests/test_ld_served.py`.

**Interfaces:**
- Consumes: `ld_state.get_flag`, `normalise`, `moving_weights`, `pct_of`, and `nr_gate.nrql` and `pull_raw` (same skill folder, so importing is fine).
- Produces:
  - `clause_attributes(norm) -> set[str]` gathers every clause `attribute` in every rule, except `key` and `segmentMatch` ops.
  - `build_context(entry, config, needed: set[str]) -> dict` returns `{"kind": context_kind, "key": entry["key"], **entry["attributes"]}`. It raises `UsageError` when `bucket_by` (if set and not `key`) or any needed attribute is missing.
  - `evaluate(config, context, *, run, ldcli) -> dict` returns `{"value", "reason_kind", "rule_id"}`. It runs argv `[ldcli, "contexts", "evaluate-instance", "--project", p, "--environment", e, "--data", json, "-o", "json"]` and picks the item for the flag key.
  - `share_ok(hits, n, pct, z=3.0) -> bool`: at `pct` 0 it needs hits == 0, and at 100 it needs hits == n. Otherwise it passes when `abs(hits/n - p) <= z * sqrt(p*(1-p)/n)`.
  - `sample_entries(config, *, run, which, now_ms) -> list[dict]` comes from `fixed`, or from the `nrql` source over the last 24 h, deduped by key, first `sample_size`.
  - `main(argv, ...)`: `--config <c> [--sample <n>]` prints each context's served value and reason, and the share. Exit 0 when internal contexts all get new, excluded all get old, and `share_ok`. Exit 1 otherwise; 64 or 66 on errors.

- [ ] **Step 1: Failing tests:**
  - `test_build_context_requires_bucket_and_clause_attrs`.
  - `test_internal_and_excluded_expectations`.
  - `test_share_ok_edges`: `share_ok(0, 200, 0)` is True; `share_ok(1, 200, 0)` is False; `share_ok(200, 200, 100)` is True; for 10% of 200, hits 20 → True and hits 45 → False.
  - `test_main_exit_1_when_share_off`.
  - `test_sample_from_nrql_dedupes`.
  - `test_evaluate_reads_reason_and_rule`.
- [ ] **Step 2: Run.** Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run.** Expected: PASS.
- [ ] **Step 5: Live shape check** (if `ldcli` is logged in): run `evaluate-instance` for one throwaway key on any flag in the test environment. It is read-only. Confirm the item fields the fake uses. If they differ, fix both.
- [ ] **Step 6: Commit** with the message `rollout-manager: ld_served`.

### Task 7: `policy.py` (may the skill step now?)

**Files:** Create `scripts/policy.py` and `tests/test_policy.py`.

**Interfaces:**
- Consumes: `rm_common`, `rollout_state.gaps`, `open_trips`, `ld_state.pct_of`.
- Produces:
  - `next_step(config, state) -> float | None` returns the first `ladder.steps` value > the current step, so an off-ladder current step goes to the next rung above.
  - `decide(folder, *, now_ms, live_version) -> dict` returns `{"allowed": bool, "next": pct, "conditions": [{"name", "ok", "detail"}]}`. The conditions, in this order:
    1. `approved_and_unchanged`
    2. `calibrated`
    3. `version_matches`
    4. `within_auto_ceiling` (next ≤ min(`auto_ceiling`, 50))
    5. `not_after_trip` (no trip opened at or after the current flip time)
    6. `no_open_trip`
    7. `dwell_passed` (`dwell_hours[str(current)]`, falling back to 24)
    8. `coverage_complete` (no `gaps` since the flip)
    9. `last_check_clean` (the latest check covering ≥ one full cadence is `clean`, using the session verdict when present)
    10. `last_check_fresh` (it ended within 2 × cadence of now)
    11. `in_step_window` (now in `step_window_utc` on a `step_days` day)
  - `main(argv)`: `--folder <dir> --now <ms> --live-version <v>`. Exit 0 allowed, 1 not allowed, 64 usage.

- [ ] **Step 1: Failing tests:**
  - `test_all_conditions_true_allows`: a fixture rollout at 10%, all conditions met, now on a Tuesday at 04:30Z.
  - `test_each_condition_failing_alone`: one subTest per condition. It mutates exactly one input, asserts `allowed` is False, and asserts that only that condition is `ok: False`.
  - `test_config_edit_blocks_until_reapproved`.
  - `test_next_step_off_ladder`: at 37, the next step is 50; at 100, it is None.
  - `test_auto_ceiling_cannot_exceed_50`: config `auto_ceiling` 75 and next 75 → not allowed.
  - `test_step_window_edges`: window `04:00-06:00`. 04:00Z → in; 06:00Z → out (end exclusive); Sunday 04:30Z → out; Thursday 23:59Z → out.
- [ ] **Step 2: Run.** Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run.** Expected: PASS.
- [ ] **Step 5: Commit** with the message `rollout-manager: policy`.

### Task 8: `watchdog.py` (notify-only stale-heartbeat alert)

**Files:** Create `scripts/watchdog.py` and `tests/test_watchdog.py`.

**Interfaces:**
- Consumes: `rollout_state.registry_dir`, `lease_age_ms`, `rm_common.cadence_hours`, `current_step`, `read_json`, `write_json_atomic`.
- Produces:
  - `check(registry, now_ms, notify) -> list[dict]`:
    - It reads `active.json` and each rollout's `state.json` and `config.json` (read-only).
    - A rollout is stale when the lease age > 2 × the cadence hours of the current step, or there is no lease.
    - Its memory lives in `registry/watchdog-state.json` as `{path: {"status": "stale"|"ok"}}`. It calls `notify(title, body)` once on the transition to stale and once on the transition back to ok.
    - An unreadable `state.json` counts as stale, with body "state unreadable".
    - The body names the flag, the heartbeat age in hours and the last check verdict.
  - `notify_os(title, body, *, platform=sys.platform, run=subprocess.run)`:
    - Windows: `powershell -NoProfile -NonInteractive -Command <WinRT toast script>` with `CREATE_NO_WINDOW`.
    - macOS: `osascript -e 'display notification …'`.
    - Elsewhere: `notify-send`.
    - A failing notifier prints to stderr and returns. It never raises.
  - `install(*, platform, run, python_exe, script_path)`:
    - Windows: `schtasks /Create /F /SC MINUTE /MO 15 /TN rollout-manager-watchdog /TR "\"<pythonw>\" \"<script>\" check"`, where `pythonw` is `python_exe` with the name swapped to `pythonw.exe`.
    - Other platforms: print the crontab line `*/15 * * * * <python> <script> check` for the user to add, and exit 0. It never edits crontab (my call).
  - `uninstall` runs `schtasks /Delete /F /TN rollout-manager-watchdog`.
  - `main(argv, *, run, notify, now)`: `check [--registry <dir>] [--now <ms>]` exits 0 with nothing newly alerted, 1 when it alerted. `install` and `uninstall` exit 0, or 1 when the scheduler call failed.

- [ ] **Step 1: Failing tests:**
  - `test_alerts_once_per_stale_episode_and_on_recovery`: three checks while stale give one notify. A fresh heartbeat gives one recovery notify.
  - `test_cadence_scales_staleness`: at 100%, a 30 h heartbeat age is fresh (2 × 24 h); at 1%, 3 h is stale.
  - `test_unreadable_state_alerts`.
  - `test_never_writes_rollout_folder`: snapshot the mtimes and bytes of every file in the rollout folder before and after `check`. They are equal.
  - `test_install_windows_command`: the argv has `pythonw.exe`, `/SC MINUTE /MO 15` and the task name.
  - `test_install_posix_prints_cron_line`.
  - `test_notifier_failure_does_not_raise`.
- [ ] **Step 2: Run.** Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run.** Expected: PASS.
- [ ] **Step 5: Live check on this machine:** `python watchdog.py check --registry <scratch dir with one fake stale rollout>` shows one toast. Then run `install` and `uninstall` once against a scratch task name. Take the name from `ROLLOUT_MANAGER_TASK_NAME`, add that env override, and confirm in `schtasks /Query`.
- [ ] **Step 6: Commit** with the message `rollout-manager: watchdog`.

### Task 9: SKILL.md, mode files, references, README

**Files:**
- Create: `SKILL.md`, `modes/{plan,adopt,tick,step,off,status,cleanup}.md`, `references/{rollout-folder,gates,app-read,reporting,ldcli}.md`, `references/config.example.json`
- Modify: `README.md`

**Interfaces:** Consumes every script's CLI exactly as defined in Tasks 1–8.

- [ ] **Step 1: Invoke `superpowers:writing-skills`** and follow it for `SKILL.md`. The `description` starts with "Use when", names the triggers (a backend change behind a LaunchDarkly flag needs a staged rollout; take over a rollout in flight; check on a rollout; flag-off), and stays under 500 characters.
- [ ] **Step 2: Write `SKILL.md`.** It routes on the first word (`plan|adopt|tick|step|off|status|cleanup`; with none it runs `status`). It holds the rules every mode obeys:
  - state lives only in files;
  - one question per turn, numbered options, a recommendation and a case against;
  - never post to Slack;
  - a verified relay counts as the user's words;
  - never upgrade `thin`;
  - no checks the plan doesn't list;
  - scripts are run with absolute paths to this skill's `scripts/`.
- [ ] **Step 3: Write the mode files** from spec sections 5.1–5.7, 7, 8, 8.1, 9 and 10. Each names the exact script calls with their arguments and exit-code handling:
  - **`plan.md`:** Covers spec 5.1 steps 1–7, the ladder from 5.8, the watchdog offer, and arming the cron schedule. It verifies the cron tool's API live first, re-arms before expiry, and arms a one-off fire at the step window's start. With no cron tool, it falls back to a manual `tick`.
  - **`adopt.md`:** Reads the audit log with `ldcli audit-log list --spec "proj/<p>:env/*:flag/<k>"`, rebuilds the history, then runs `adopt-baseline`.
  - **`tick.md`:** Follows spec 5.3. A version mismatch opens a trip and keeps checking; a `hard` verdict under the grant goes to `off`.
  - **`step.md`, `off.md`, `status.md`, `cleanup.md`:** Each follows its spec section. `off` reads the live version with `ld_state.py`, then sets the moving part to 0 through `ld_step.py step --to 0 --how off`. It runs without asking only under the grant on a `hard` verdict.
  - **Latency reporting in `tick.md`:** besides each interval's `nr_gate.py` run, run the latency gates once from the flip time to now and report both, with n, so a late regression isn't diluted (spec 6.6).
- [ ] **Step 4: Write the references:**
  - `rollout-folder.md`: the data shapes above, every key explained.
  - `gates.md`: spec 6, the source kinds, placeholders and roles, and the live CLI output shape from Task 5.
  - `app-read.md`: spec 11.
  - `reporting.md`: spec 10, report first lines, the notification list, the decision-row format.
  - `ldcli.md`: every argv the scripts use and the gotchas (`--data` literal JSON; `--semantic-patch` required; `flags get` has no env flag; errors are JSON with exit 1).
  - `config.example.json`: placeholder values only.
- [ ] **Step 5: README:**
  - Add a table row: `rollout-manager` | `./skills/release-tooling/rollout-manager/SKILL.md` | "Run a staged LaunchDarkly rollout from a Claude session: plan the ladder from a duration, check New Relic gates between steps, step within approved limits, verify served values, adopt rollouts in flight; a notify-only watchdog flags an unwatched rollout."
  - Add the `ln -s` and `cp -r` install lines.
  - Add the spec and plan links under Design docs.
- [ ] **Step 6: Run** `python scripts/validate.py`. Expected: `OK`.
- [ ] **Step 7: Public-repo scan:** `git grep -nE "<your org and app names>|[0-9]{6,}" -- skills/release-tooling skill-tests/rollout-manager`. Expected: no account ids, org names or site ids. Example epoch numbers in tests are fine; review each hit.
- [ ] **Step 8: Commit** with the message `rollout-manager: skill, modes, references, README`.

### Task 10: Full verification

- [ ] **Step 1:** `python -m pytest skill-tests/rollout-manager -q`. Expected: all pass, 0 failures.
- [ ] **Step 2:** `python -m pytest skill-tests -q`. Expected: all pass. Nothing else in the repo broke.
- [ ] **Step 3:** `python scripts/validate.py`. Expected: `OK`.
- [ ] **Step 4:** Dry run against a scratch rollout folder:
  - `rollout_state.py init`, `approve`, and `windows` on a 7-hour-old `last_end`.
  - `policy.py` prints every condition.
  - `watchdog.py check` with a scratch registry.

  Confirm the outputs read correctly to a person.
