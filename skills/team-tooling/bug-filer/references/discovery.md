# Owner discovery

Run every step for every bug. There is no saved team map.

## 1. Component

Name the owning component from the code: repo, package id, service name, or
namespace. This name is what the area's recent bugs must mention (step 5)
and what `dupes` searches for.

## 2. Team channel

Find the owning team's Slack channel with the Slack MCP tools:

- `slack_search_channels` for the team, service, or package name;
- `slack_read_channel` on the best match, recent history;
- `slack_search_public_and_private` for the component and the symptom.

From what you read, collect:

- ADO work-item links. Their shape is
  `https://dev.azure.com/<org>/<project>/_workitems/edit/<id>`; org and
  project come from the link, and `get` on each id gives its area path.
  Channels also link items owned by other teams, so these areas are only
  candidates.
- The team's subteam handle (for the Slack ask, as plain text).
- Any thread already about this symptom (the Slack ask replies there).

## 3. When the channel is unclear

No channel found, several candidates, or a channel with no ADO links: stop
and ask the user to point to the Slack channel or thread for that team.
Read what they point to for the same data. A thread they point to becomes
the reply target for the Slack ask.

## 4. Candidate areas

Run `recent` for each candidate area:

```bash
python "$HOME/.claude/skills/bug-filer/scripts/ado_bug.py" recent --org <org> --project <project> --area "<area>"
```

It lists Bugs created in the area in the last 90 days, newest first, minus
those created by integration accounts or carrying customer-case tags. Output
is `{"bugs": [...], "left_out": n}`, capped at 25 bugs (`--limit`). Those exclusions
live in `config.json` in the ledger home (`$BUG_FILER_HOME`, default
`~/.claude/bug-filer/`):

```json
{"exclude_creators": ["<integration account name>"], "exclude_tags": ["<customer-case tag>"]}
```

Exit 3 means the file is missing. Ask the user once which accounts create
customer-reported bugs and which tag marks them, write the file, and rerun.
Customer-reported bugs have a different shape and are never copied.

## 5. Accept an area

Accept a candidate only when at least one of its recent engineer-filed bugs
names the owning repo, package, or component (title or `repro_excerpt`).
That bug's id is the reason for the area at the gate. No candidate passes,
or several do: ask the user for the area, as in step 3.

## 6. Habits to copy

From the accepted area's newest two or three bugs, copy:

- the area path;
- the tag style (component tag spelling, extra tags);
- whether Priority is set;
- whether bugs carry a parent link;
- the iteration habit, not the literal path. Go by where most of the newest
  three sit; a bug in a sprint may have been moved there after triage. Most
  at the area root or a backlog node: use that. Most in sprints: resolve
  today's sprint:

```bash
python "$HOME/.claude/skills/bug-filer/scripts/ado_bug.py" iteration --org <org> --project <project> --team "<team>"
```

The team name is usually the last segment of the area path. Exit 1 means
no such team or no current sprint: ask the user for the iteration.

When the area has no engineer-filed bugs in 90 days, say so at the gate and
use the defaults in `references/content-rules.md`.
