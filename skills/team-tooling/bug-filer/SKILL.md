---
name: bug-filer
description: >
  Use when a session finds a defect, gap, or contract mismatch in code that
  should be tracked as an Azure DevOps Bug: another team's service, a shared
  client package, an identity or messaging platform, or the user's own
  squad's code. Use when you found an issue in another team's code and want
  them to look at it, before posting anything in their Slack channel; when
  the user says "file a bug", "file a bug for team X", "raise this with the
  owning team", or "/bug-filer"; and for "/bug-filer status" or "any
  movement on the bugs I filed?".
---

# bug-filer

A bug lives in the owning team's ADO area, reads like that area's own
engineer-filed bugs, and is shown to the user in full before it exists.
Only then does a short Slack ask link to it. A bug is trackable; a pasted
bullet list in someone's channel is not.

The script does every ADO call, the lint, and the ledger:

```bash
python "$HOME/.claude/skills/bug-filer/scripts/ado_bug.py" <subcommand> ...
```

Auth is a PAT in `AZURE_DEVOPS_EXT_PAT` (Basic auth). Never print it, echo
it, or pass it on a command line.

## Rules

1. **Nothing reaches ADO before the gate.** Show the full draft (section
   "Gate") and wait for an explicit answer to it: "file", "comment on match
   N", or edits. "Just file it", "we need this today", and "the bug is
   obvious" are requests to start the flow, not approval of a draft the
   user has not seen.
2. **Slack is draft-only.** Send only where the user's own rules allow
   sending (their outbox channel or their own DM). Every team channel and
   thread gets a draft, never a post.
3. **Discover before asking.** Area, iteration habit, tags, and Slack
   target come from discovery (`references/discovery.md`). Ask the user
   only when discovery comes up empty or ambiguous.
4. **Repro, then dedupe, then draft.** In that order, every time.
5. **Use the section layout in `references/reprosteps-template.html`.**
   Never invent sections such as "Evidence" or "Not verified"; those facts
   go in the closing line and in Actual.
6. **Severity `3 - Medium` unless a stated reason applies; never `1`.**
   No Priority on another team's bug. Rules in `references/content-rules.md`.
7. **Security findings follow the area's own practice:** file in the area
   with a `security` tag, Severity 2 when exploitable. The Slack ask says
   only "possible security issue, could you take a look?" plus the link.
8. **One `create` per draft.** On a mismatch the bug already exists: fix it
   with `update` on the same id.

## Commands

| Subcommand | Use | Exit codes |
|---|---|---|
| `lint --file F [--comment]` | check ReproSteps HTML, or a comment body | 0 clean or flags only, 1 errors |
| `get --org O --project P --id N` | one item as JSON | 0, 1 not found, 5 |
| `recent --org O --project P --area A [--days 90] [--limit 25]` | engineer-filed bugs in an area, newest first, as `{"bugs": [...], "left_out": n}` | 0, 3 no config, 5 |
| `dupes --org O --project P --term T [--term T2 ...] [--tag T] [--area A] [--limit 25]` | open and recently closed matches, in-area then newest first, with `left_out` counts per group | 0, 2 no term or tag, 3, 5 |
| `iteration --org O --project P --team T` | team's current sprint | 0, 1 unknown team, 5 |
| `create --org O --project P --draft D` | file, read back, ledger | 0, 1 refused, 4 mismatch, 5 ADO rejected it, 6 outcome unknown |
| `update --org O --project P --id N --draft D` | correct the bug this draft created | 0, 1 refused, 4, 5 |
| `comment --org O --project P --id N --file F [--related PBI]` | comment on a match | 0, 1 lint errors, 4 posted but a follow-up failed, 5 |
| `status` | movement on every tracked bug | 0, 5 some project or bug unread (the rest still reported) |

Exit 2 is a usage error or a missing PAT; 5 is an ADO HTTP or auth error.
`recent` and `dupes` cap each list at `--limit`; a non-zero `left_out` means
narrow the search (more specific terms, `--area`) rather than raise the limit.

## Flow

### 1. Discovery

Follow `references/discovery.md`: component, team channel, ADO links,
candidate areas, `recent`, the acceptance rule, and the habits to copy.

### 2. Repro

Attempt the cheapest repro that fits: a stub handler or unit test against
the exact package versions in a scratch project, a log or metrics query for
production sightings, or a read-only probe on a test site. Record each
method and its result. What was not reproduced is written as "found by code
review, not yet reproduced".

### 3. Dedupe

Run `dupes` with the component tag and the exact symbol names from the
evidence (class and method names), not only title words, with `--area` set
to the owning area. Drop a leading `/` from a term (search `v1/orders`, not
`/v1/orders`): Git Bash on Windows rewrites it into a file path. Also search the team's Slack channel for the symptom.
Matches with `customer_reported: true` count as duplicates like any other.

- Open match: draft a comment that adds the new evidence; `comment
  --related <PBI>` adds the Related link. The user picks comment or file new
  at the gate. Lint the drafted comment with `lint --file F --comment`.
  After `comment` exits 4 or 5, read the bug's comments before any rerun;
  never rerun it blindly.
- Closed match: file new, with a Related link to the old bug, framed as a
  possible regression.

### 4. Draft

Write the draft JSON and the ReproSteps per `references/content-rules.md`
and `references/reprosteps-template.html`. Run the `humanizer` skill on the
ReproSteps prose, then `lint`. Errors block the gate; flags are shown at it.

```json
{
  "org": "<org>", "project": "<project>",
  "title": "<Component>: <what goes wrong> instead of <what should happen>",
  "area": "<area path>", "iteration": "<root or current sprint path>",
  "severity": "3 - Medium", "priority": null,
  "tags": ["<Component>"],
  "repro_steps_html": "<h3>Summary</h3>...",
  "related": [<PBI id>], "parent": null, "pbi": <PBI id or null>
}
```

### 5. Owner branch

The Slack ask is always drafted and shown at the gate. When the owning
area is the user's own squad, the user may drop the ask and let the bug
stand alone. Priority is set only on the user's own squad's area, and only
when that area's bugs set it. Everything else follows the owning area's
habits either way.

### 6. Gate

One message, containing:

1. The title and every field to be set, with the reason for the area (the
   recent bug that names the component) and for any non-default severity.
2. The ReproSteps as readable text (HTML on request).
3. The `lint` result, including every flag.
4. The dedupe result: open and closed matches, and the Slack search.
5. The repro record.
6. The Slack ask draft and its target (thread link or channel and handle).
7. "Security finding" when rule 7 applies; "no PBI" when none was found.

Then stop. Proceed only on the user's answer to this message.

### 7. Create and verify

Save the draft JSON to a file and run `create`. Exit 0: the bug is filed,
read back, and ledgered. Exit 4: the bug exists but differs from the draft
(or the read-back failed); fix the draft and run `update` with the printed
id. Exit 1, or exit 5 with an HTTP 4xx: nothing was created; fix the draft
and lint again. Exit 6: ADO may have created the bug before the connection
dropped. Run `dupes --term "<exact title>"`; if the bug is there, put its id
in the draft as `created_id`, leave `create_attempted` in place, and continue
with `update`. `update` refuses an id whose title differs from the draft's or
that was created before `create_attempted`, then clears the marker. If the
bug is not there, remove `create_attempted` from the draft and run `create`
once more.

### 8. Slack ask

One or two lines plus the bug link in the user's voice ("we found this
possible bug, could you take a look?"), drafted with `human-reply` (Slack),
then `humanizer`. Target: a reply in the existing thread when dedupe or the
user found one, else a new post in the team channel addressed to the
subteam handle as plain text. Deliver it to the user's outbox as two
messages: a header (thread link or channel name, who to tag), then the
plain draft.

### 9. Record

Write the bug id, URL, and title into the current effort's `.docs` folder
when the work has one, and into the current repo's project memory. The
script has already ledgered it.

## /bug-filer status

Run `status` and relay its output: state moves, new assignment, and new
comments since the last check, for every bug not yet in a Completed or
Removed state. Nothing else from the flow runs.

## Red flags

| Thought | Reality |
|---|---|
| "The user said just file it" | The gate still runs. A go is an answer to the draft. |
| "We need it today" | Urgency does not skip the gate, the repro, or dedupe. |
| "I'll use a standard bug layout" | Use the template's sections, in its order. |
| "I'll ask for the area path" | Discover it from the team's channel links and recent bugs first. |
| "Security means Severity 1 or a special route" | `security` tag, Severity 2 when exploitable, never 1, vague Slack ask. |
| "Title search is enough for dupes" | `dupes` with symbol names across the project. |
| "The team lead is online, I'll post in their channel" | Draft it; send only to the user's outbox. |
| "create failed half way, run it again" | Never. `update` the printed id; on exit 6 search for the title first. |
