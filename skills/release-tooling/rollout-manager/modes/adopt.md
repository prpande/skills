# adopt `<flag> [notes]`

Takes over a rollout someone has been stepping by hand, from whatever state
it is in. Everything starts from the live flag. What the user says about it
is a premise to check, not a fact.

## 1. Read the live flag and its history

1. Write `config.json` with `schema_version` and the `flag` section, then run
   `rollout_state.py validate-config --folder <folder> --only schema_version,flag`.
   Stop on any problem, fix it and rerun. Then run `ld_state.py --config <folder>/config.json`.
2. Run `ldcli audit-log list --spec "proj/<project>:env/*:flag/<key>" -o json`.
3. Rebuild the step history from the audit entries. For each change, note
   the time, the member, what changed and the comment.
4. State the live state in one line: version, on/off, and the moving part's
   percentage.
5. If the user's premise disagrees ("it's at 70%"), say so in one line, and
   say what the 70% actually is (for example, another platform's rule).

## 2. Identify the moving part

The moving part is the part whose weights moved in the history: the
fallthrough or one rule. If more than one moved, or none did, ask the user
which part to step. Set `flag.moving_part`, and `rule_label` if the rule's
description tracks the percentage.

## 3. Check what is served

`ld_served.py` reads `contexts`, which a first adoption has not built yet.
Write `contexts` and `flag.test_environments` into `config.json` now, as
`modes/plan.md` section 5 describes (internal, excluded, a sample source),
and write the `newrelic` section too.

Run `rollout_state.py validate-config --folder <folder> --only schema_version,flag,contexts,newrelic`
and stop on any problem. The whole-file validation waits for `modes/plan.md`
section 5, once the gates exist. Then run `ld_served.py` on the internal,
excluded and sampled contexts, with a 10-minute tool timeout (600000 ms);
it stops itself at 9 minutes. Read its exit codes as `modes/step.md`
step 4 does: `"complete": false` is never a pass.

Once the gates exist and where traffic allows, run the `new-path-site-share`
gate from `references/config.example.json` over the last day:
`nr_gate.py --config <folder>/config.json --since <s> --until <e> --step <live pct>`.
Read the share from that gate's result value. The gate bounds the share from
above (a ceiling); it does not confirm the split.

## 4. Record the baseline

```
rollout_state.py init --folder <folder>     # only when state.json does not exist yet
rollout_state.py adopt-baseline --folder <folder> --version <live version> --new <live new-path weight> --at <audit time of the last weight change> --quote "<the user's words handing it over>"
```

When the live percentage is off the ladder (37%, say), it becomes the
current rung. The next step is the first ladder step above it. The dwell
for that rung comes from `ladder.dwell_hours` keyed by that percentage,
default 24 h.

When the moving part serves a fixed variation instead of a rollout, record
it as 0% (old path) or 100% (new path). The first step from it must be a
`go` step, because only `go` or `off` turns a fixed variation into a
rollout.

Coverage for the adopted rung counts from the plan's approval. Time before
it is history, not a gap.

## 5. Plan from here

Follow `modes/plan.md` sections 2–6 and 8. Do only item 0 of section 7, the
lease claim, and skip its items 1–4 (the test environment, production init,
served values and the 1% step). Without the lease every auto or go step is
refused and `tick` ignores the rollout:
- The current step is the calibration step.
- Approval covers no step at all.
- The first check that starts after approval is the calibration check.
- Nothing steps automatically until the user accepts calibration
  (`rollout_state.py calibrate`).

When adopt runs because of an outside change to a rollout this skill was
already running, first resolve the open `outside-change` trip, quoting the
user's acceptance of the new state.
