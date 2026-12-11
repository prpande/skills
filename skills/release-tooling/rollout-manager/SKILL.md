---
name: rollout-manager
description: >
  Use when a backend or app change ships behind a LaunchDarkly boolean flag and needs a
  staged percentage rollout (internal, 1%, 10% ... 100%) with New Relic health checks
  between steps; when taking over a flag rollout someone has been stepping by hand;
  when checking on, pausing, or turning off a rollout in progress; or when a rollout
  is at 100% and the flag needs removing. Triggers: "/rollout-manager", "roll out
  this flag", "ramp the flag", "pick up this rollout", "rollout status", "flag-off".
argument-hint: "plan <flag> [change] [duration] [impact] | adopt <flag> | tick | step <flag> <pct> | off <flag> | status [flag] | cleanup <flag>"
---

# rollout-manager

Runs a staged LaunchDarkly rollout from inside this Claude session, using the
session's context. Several rollouts can run in one session.

**Core principle:** the files are the memory, the scripts are the hands, and the
session is the judgment. All state lives in the rollout folder, so compaction or
a restart loses nothing. Every LaunchDarkly write and every health verdict goes
through a tested script. The session reads the change, writes the gates,
classifies errors and talks to the user. It never steps on thin, capped or
unchecked evidence.

## Route by the first word

| First word | Mode file | What it does |
|---|---|---|
| `plan` | `modes/plan.md` | New rollout: read the change, write plan and gates, get one approval |
| `adopt` | `modes/adopt.md` | Take over a rollout already in flight, from the live flag |
| `tick` | `modes/tick.md` | One scheduled pass over every rollout this session holds |
| `step` | `modes/step.md` | One flag change, automatic or on the user's go |
| `off` | `modes/off.md` | Moving part to 0% (under the grant, or on request) |
| `status` | `modes/status.md` | Read-only summary of every rollout |
| `cleanup` | `modes/cleanup.md` | Hold at 100%, removal PR, archive |
| (none) | `modes/status.md` | Run `status`, then ask what to do |

Read the mode file before acting. Read `references/rollout-folder.md` before
writing or reading any rollout file.

## Where things are

- **Scripts:** `scripts/` next to this file. Run them as
  `python "<this skill folder>/scripts/<name>.py" ...` with absolute paths. Each
  prints JSON on stdout and one line on stderr.
- **Rollout folder:** one per flag, outside any public repo. The default is
  `<docs-root>/<Effort>/rollouts/<flag-key>/`. It holds `plan.md`,
  `config.json`, `state.json`, `checks/`, `decisions.md` and `ld-snapshots/`.
- **Registry:** `~/.claude/rollout-manager/active.json` lists approved
  rollouts, and the watchdog reads it.

## What the skill may do without asking

| Action | Alone? |
|---|---|
| Read the flag, the audit log and New Relic; run checks; write reports | Yes |
| Step up to the plan's `auto_ceiling` (never above 50%) when `policy.py` exits 0 | Yes |
| `off` on a `hard` verdict from a window's own check, when the plan keeps the flag-off grant (a pooled check's `hard` never runs it) | Yes, then report at once |
| Step 0 (`ld_step.py init`), any step above 50%, any step after a trip | Needs the user's go |
| Change a gate, threshold or exclusion after approval | Needs the user's go, then re-approval |
| Turn the flag back on after `off` | Needs the user's go |
| Open the removal PR, archive the flag, install the watchdog | Needs the user's go |

"The user's go" is the user's own message, or a relay that verifies as theirs.
Quote it into the step record.

## Rules every mode obeys

1. **Live state beats any premise.** Read the live flag before you act on a
   percentage, a version or "it's at X%". If what the user said disagrees with
   the flag, say so in one line and use the flag.
2. **Never call thin data clean.** A `thin` verdict, a capped query or an
   uncovered window is not clean, and it never permits a step. A `short`
   window counts as checked, but a step after one needs a clean pooled
   check over the whole step (`references/gates.md`). An `empty` window
   (no flag-path rows at all) counts as checked too, and when it is the
   newest one the step needs the user's go.
3. **The gates are the plan's gates.** A gate is a query whose verdict is
   recorded and decides steps; only the plan's gates are recorded. Adding
   one needs the user's go, and it changes the config hash. Queries that
   help you judge a verdict are not gates. Examples: a per-site breakdown,
   a same-window comparison against the control, or `adopt`'s cohort
   check. Run them freely and report them, but they change a recorded
   verdict only through `--session-verdict` with a reason.
4. **No silent gate edits.** A gate, threshold or exclusion changed after
   approval blocks automatic steps until the user re-approves. When a gate
   trips, report the trip. Do not loosen the gate until it stops tripping.
5. **Name every gap.** Every report names the windows nobody checked.
6. **One question per turn.** Use numbered options, recommendation first, with
   the case against it. Record the answer in `decisions.md`.
7. **No Slack posting.** Draft only when the user asks, and only to their outbox.
8. **Exit codes decide, not output that looks fine.** Read the script's exit
   code before reading its JSON.

## Script exit codes

| Script | 0 | 1 | 2 | 3 | 4 | 5 | 64 | 66 |
|---|---|---|---|---|---|---|---|---|
| `ld_state.py` | ok | — | — | — | — | — | config error | ldcli failed |
| `ld_step.py` | verified | refused, nothing written | **flag may have changed (assert failed, not saved, or unknown): report now** | — | — | — | usage | ldcli failed |
| `ld_served.py` | as expected | not as expected, also when it stopped early after a wrong context (`"complete": false`) | — | — | — | — | config error | CLI failed, rate limited past the retries, or past its 9-minute limit, with every context it got to as expected (JSON still printed, `"complete": false`); run it with a 600000 ms tool timeout |
| `nr_gate.py` | clean | trip | hard | thin | short | empty: no flag-path rows | config error | newrelic failed |
| `rollout_state.py` | ok | refused, or state locked by another process | — | — | — | — | usage, or `validate-config` found problems | — |
| `policy.py` | step allowed | no automatic step (`tick.md` step 4 says what next) | — | — | — | — | config error | — |
| `watchdog.py check` | nothing new | alerted | — | — | — | — | `--registry` not a folder | — |

## Common mistakes

| Mistake | What happens | Instead |
|---|---|---|
| Trusting "it's at 70%" from a message | Steps the wrong platform's rule | `ld_state.py` first; `adopt` when it differs |
| Pooled baseline (all sites, any hour) | False latency trips | Same sites, same weekday and hour last week |
| A query that returns exactly 5,000 rows | Rule silently scores half the data | `nr_gate.py` splits or marks it thin |
| Calling a missed night "clean" | Trip happened unobserved | Catch up from `last_end`; report uncovered windows |
| Reading config but not served values | Go/no-go on a flag that serves something else | `ld_served.py` after every write |
| Archiving the flag before the removal PR deploys | Traffic flips back to the old path | Archive only after merge and deploy, on the go |
