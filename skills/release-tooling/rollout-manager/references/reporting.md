# Reporting

## Check report: `checks/<window-end epoch ms>.md`

The name is the window end in epoch milliseconds, because ISO times contain
colons, which Windows filenames refuse.

The first line is exactly one of:
- `clean`
- `short`
- `EMPTY: no flag-path traffic` (then `ingest` or `dark`, see `modes/tick.md`)
- `thin`
- `RULE TRIPPED`
- `HARD FAILURE`

Then:

- the flag, the step, and the window (ISO Z start to end);
- per gate: the rule, value, threshold, n per side and result;
- the excluded 500s, each with its reason and count;
- the session verdict and its reason, when it differs from the script's;
- the uncovered windows since the step's flip, or "none";
- for latency gates, the per-interval value beside the cumulative value since
  the flip, both with their n;
- the queries exactly as `nr_gate.py` printed them.

A pooled check's report, `checks/pooled-<end epoch ms>.md`, has the same
shape over the span from the flip.

## In the session

- **One line per rollout per tick**, for example
  `enable-x 10% v14: clean (2 windows), next step 25% Tue 05:00Z (auto)`.
- **Full detail** only when a check is not clean.
- **After a step**, one line: flag, from → to, version, time Z, "verified"
  (or the assert failure).

## Push notifications (`PushNotification`)

Send one, under 200 characters and naming the flag, for:
- a `trip` or `hard` verdict;
- the first `empty` window since the step's flip, or since the last window
  with flag-path rows;
- any flag-off;
- any step;
- an outside change to the flag;
- `ld_step.py` exit 2.

Nothing else.

## `decisions.md`

Add one row per question to the user, whether it is a go, a gate change or an
exclusion:

| # | Item | Recommendation | Case against | Answer (the user's words, date) |
|---|---|---|---|---|

## Questions to the user

- One per turn, with numbered options.
- Put the recommendation first and give the case against it.
- When asking for a go, give the evidence: the checks since the flip, any
  gaps, and what changes at the next step. At 100%, say that the control
  path disappears.

## Slack

Draft only when the user asks, and only to the user's own outbox, handed over
the way the user's outbox rule says (a draft ledger such as `orch outbox add`
when the rule names one). Never post elsewhere.
