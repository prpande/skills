# bug-filer design

A skill that files an Azure DevOps Bug for a defect, gap, or contract
mismatch found in any team's code, written the way that team's own
engineers write bugs, then drafts a short Slack ask that links it. It also
keeps a local ledger of the bugs it filed and reports their movement on
demand.

## 1. Intent

On 5 Dec 2026 an engineer on another team asked that when we
find an issue in their code, we file an ADO bug with repro steps and impact
first, then post a short Slack ask that links it. A bug is a lasting,
trackable work item; a short human ask lands better than a pasted LLM
bullet list. praty adopted this as standing practice on 6 Dec 2026 (global
memory `file-ado-bug-before-asking-another-domain`).

The skill is generic, not limited to other teams' code. Filing in our own
squad's area is equally valid: it turns issues that would otherwise live in
Slack threads into tracked work. The owner branch is small (section 5.6).

## 2. Goals, non-goals, anti-goals

Goals:

- A filed bug reads like one of the owning area's own engineer-filed bugs:
  same area, iteration habit, and tags, with a consistent ReproSteps layout
  (section 6).
- Every claim in the bug is backed by evidence: permalinks at a commit SHA,
  package versions tested, a repro, or production sightings. What was not
  reproduced says so.
- Nothing goes to ADO until praty has seen the full draft and said go.
- Nothing goes to Slack except praty's outbox.
- One command answers "any movement on the bugs I filed?" across repos.

Non-goals:

- Customer-reported bugs, created by an integration account and carrying a
  customer-case tag, are a different shape. The skill never copies them and
  excludes them from discovery.
- Posting to any team channel or thread. Draft-only.
- A scheduled or background watcher. Status is on demand.
- Setting Priority on another team's bug, or Severity 1 ever.

Anti-goals (failure even if it technically works):

- A bug that reads as an LLM dump: bullet walls, em dashes, inflated
  language, guesses stated as facts.
- A bug that leaks customer PII, studio ids, tokens, or secrets.
- A duplicate of a bug the team already has.
- A bug id in a PR title or body (the Azure Boards integration turns any
  `AB#` there into a link; a PR carries only its PBI's `AB#`).

## 3. Constraints

- `prpande/skills` is a public repo. No team map, Slack channel ids,
  subteam handles, area paths, people's names, real work-item ids, service
  account names, tags, or custom field names in any committed file (skill,
  tests, this spec) or in the PR description. ADO org and project are not
  hardcoded; they come from the ADO links found during discovery, or the
  user is asked.
- Org-specific exclusions (integration account names, customer-case tags)
  live in `BUG_FILER_HOME/config.json`, outside the repo. When the file is
  missing, the skill asks the user once and writes it.
- ADO auth: Basic auth with a PAT from the environment
  (`AZURE_DEVOPS_EXT_PAT`), never printed or logged. The az CLI token is not
  used (it often expires, and az does not take HTML from a file cleanly).
- Slack: send only to praty's outbox per `slack-messages-draft-only-humanized`
  and `outbox-drafts-as-plain-messages` (header message, then the plain
  draft; `@handles` as plain text; human-reply then humanizer first).
- Repo conventions: `SKILL.md` at the skill root in the same PR as its
  subfolders (the validator treats subfolders as roots otherwise);
  `python scripts/validate.py` passes; offline pytest under
  `skill-tests/<skill>/`.
- Comment rules from the global CLAUDE.md apply to the script.

## 4. Approaches considered

Structure (one sensible way, stated in the conversation):

- **Chosen: SKILL.md + references/ + scripts/ado_bug.py + offline pytest.**
  Same layout as `human-reply`; keeps the HTML template and discovery
  queries out of the always-loaded skill body.
- Single SKILL.md with everything inline: loads the template and queries on
  every run.
- Separate `status` skill: duplicates the ADO client.

Decisions praty made, with the alternatives he turned down:

| Point | Chosen | Turned down |
|---|---|---|
| Gate | Full draft shown, wait for go | Create-and-disclose when confident; gate only a team's first bug |
| Team map | None; live discovery every bug | Local map in `~/.claude/`; map in the public repo |
| Evidence | Attempt a repro before drafting | File with what the session has; ask each time |
| Severity / Priority | Default 3, other values only with a stated reason; Priority per the area's habit, unset on another team's bug | Always 3; rubric that also sets Priority |
| Linking | Related link to our PBI; dependent work named in Impact; nothing on the PR | Prose only; Related plus Predecessor |
| Mechanics | `ado_bug.py` with subcommands and read-back | Inline REST recipe; az CLI |
| Slack target | Reply in an existing thread, else new channel post to the subteam handle | Always new post; DM the last filer |
| Follow-up | Ledger plus on-demand `status` | Record only; scheduled watch |
| Dedupe | Wide search, choice at the gate | Area-only title search; auto-comment on a clear match |
| Name | `bug-filer`, generic | `cross-domain-bug`, other-team only |
| Security findings | File in the area as usual with a `security` tag; Slack ask names no mechanism | Stop for a separate security reporting route; no special handling |

## 5. The flow

### 5.1 Trigger

- A session finds a defect, gap, or contract mismatch in code (another
  domain API, a shared client package, an identity service, a messaging
  platform, our own squad's code) and wants it tracked or answered.
- `/bug-filer`, "file a bug", "file a bug for team X".
- `/bug-filer status` runs section 5.10 only.

The description must name the cross-team moment explicitly ("found an issue
in another team's code and want them to look at it") because that is when a
session would otherwise paste a bullet list into the team's channel.

### 5.2 Owner discovery (live, every bug)

1. Identify the owning component from the code (repo, package, service).
2. Find the team's Slack channel and read it for ADO work-item links,
   which give org, project, and candidate area paths, plus the team's
   subteam handle and any thread already about this symptom. Channels also
   link items owned by other teams, so these areas are only candidates.
3. **When the channel is unclear** (no channel found, several candidates,
   or the channel holds no ADO links), stop and ask the user in the session
   to point to the Slack channel or thread for that team. Read what they
   point to for the same data. A thread they point to also becomes the
   candidate reply target for the Slack ask.
4. Run `ado_bug.py recent` for each candidate area: WIQL
   `AreaPath UNDER <area>`, `WorkItemType = Bug`, `CreatedDate >= @today-90`,
   excluding the integration accounts and customer-case tags from
   `config.json`.
5. Accept a candidate area only when at least one of its recent
   engineer-filed bugs names the owning repo, package, or component. The
   gate shows that bug's id as the reason for the area. When no candidate
   passes, or several do, ask the user for the area, as in step 3.
6. From the accepted area's newest two or three bugs, copy: area path, tag
   style, whether Priority is set, whether bugs carry a parent link, and the
   iteration habit, not the literal path. The habit is either the area root
   (or backlog node) or the current sprint; for the current sprint, resolve
   today's iteration from the team iterations API rather than reusing a path
   from a bug that may be 90 days old. When the area has no engineer-filed
   bugs in 90 days, say so at the gate and use the defaults in 5.5.

### 5.3 Repro first

Before drafting, attempt the cheapest repro that fits:

- a stub `HttpMessageHandler` or unit test in a scratch project against the
  exact package versions;
- a NRQL query for production sightings (account, window, attribute names);
- a read-only live probe on a test site.

Record each method and its result. Any mechanism not reproduced is written
as "found by code review, not yet reproduced", as other teams' engineers
do.

### 5.4 Dedupe

`ado_bug.py dupes` searches the owning area and the whole project for the
component tag and the exact symbol names from the evidence (class and
method names), not only title words; open bugs, plus bugs closed in the last
180 days. Separately, the skill (not the script) searches the team's Slack
channel for the symptom with the Slack MCP tools, and merges both results
into the gate message.

- Open match: shown at the gate with a drafted comment that adds our
  evidence and a Related link to our PBI. praty picks comment or file new.
- Closed match: file new, with a Related link to the old bug, framed as a
  possible regression.

### 5.5 Draft

- Title: `<Component>: <what goes wrong> instead of <what should happen>`
  when that shape fits.
- Fields: area and iteration from discovery; Severity `3 - Medium` unless
  a stated reason applies (2 for active production impact or an exploitable
  security gap; 4 for cosmetic or log-only). The reason is shown at the
  gate. The skill never proposes 1. Priority unset on another team's bug;
  on our own squad's area, set only if that area's bugs set it. Tags in the
  area's style, at minimum the component.
- ReproSteps per section 6.
- Links: Related to our PBI when one exists; a parent link only when the
  area's own bugs use one. The PBI comes from the session's context (an
  `AB#` in the branch's PR title or commits, the effort's `.docs`, or the
  conversation); when none is found the gate says "no PBI" and praty can
  supply one. The link goes in the same json-patch as the create.
- Security findings (an auth, permission, or data-exposure gap) follow
  the owning teams' own practice: filed in the area like any bug, plus a
  `security` tag, Severity 2 when the gap is exploitable. The gate labels
  the draft as a security finding.
- Humanizer pass on the ReproSteps prose, then `ado_bug.py lint`.

### 5.6 Owner branch

The behaviors that depend on whose code it is: the Slack ask, and whether
Priority is set (unset on another team's bug). The skill always drafts the
ask and shows it at the gate next to the owning area. When the area is
praty's own squad, he drops the ask at the gate and the bug stands alone.
Area path, iteration, tag style, and link habits follow the owning area's
own practice either way.

### 5.7 Gate

Show, in one message: title; every field to be set; the rendered ReproSteps
(as readable text, plus the HTML available on request); the lint result;
the dedupe result; the repro record; the Slack ask draft and its target.
praty answers file, comment on match N, edit, or drop the ask. Nothing is
created before an explicit go.

### 5.8 Create and verify

`ado_bug.py create` posts the json-patch, reads the item back, and fails
loudly on any difference. The comparison is normalized where ADO rewrites
values: title and severity exact; area and iteration case-insensitive;
tags as a case-insensitive set; relations by target work-item id and link
type; ReproSteps present, carrying every h3 heading and every link URL of
the draft in order (ADO may rewrite the surrounding HTML). On success it
prints the id and URL and appends the ledger entry.

On a read-back mismatch the bug already exists, so the script still prints
the id and URL and writes the ledger entry marked `verify-mismatch` with the
diff, then exits non-zero. The skill corrects that item with an update to
the same id. It never calls `create` again for the same draft.

The comment path (`ado_bug.py comment`) reads back the same way and, on
success, adds a ledger entry for the target bug marked `commented` (unless
one exists). `status` tracks commented and filed bugs alike.

The script pins the api-version per endpoint: `7.1` for work items, WIQL,
and type states; `7.1-preview.4` for comments, which reject a bare `7.1`
(checked live on 6 Dec 2026).

The script is ADO-only. Every subcommand except `lint` and `status` takes `--org` and `--project`;
the skill passes the values it read from the discovery links. The draft
JSON and each ledger entry carry them too, so `status` can call ADO without
rediscovery.

### 5.9 Slack ask

One or two lines plus the bug link ("we found this possible bug, could you
take a look?" in praty's voice), drafted with `human-reply` (Slack), then
`humanizer`. Target: a reply in the existing thread when dedupe or the user
found one, else a new post in the team channel addressed to the subteam
handle (no handle when none was found). Sent to the outbox as two messages:
a header (thread link or channel name, who to tag) and the plain draft.

For a security finding the ask stays vague: "possible security issue, could
you take a look?" plus the link, with no mechanism, endpoint, or exploit
step. The detail lives only in the bug, where ADO permissions apply; the
channel is the wider audience.

### 5.10 Record and status

- Record: the bug id, URL, and title go into the effort's `.docs` folder
  when the work has one, and into the current repo's project memory.
- Ledger: `~/.claude/bug-filer/filed.md` (directory overridable with
  `BUG_FILER_HOME`, which the tests use), one entry per bug: org, project,
  id, kind (filed, commented, or verify-mismatch), owning area, our PBI,
  filed date, last seen state, last seen comment count, last checked. No
  Slack channel ids, people, or subteam handles.
- Ledger writes: every read-modify-write holds an exclusive lock file
  (created with O_EXCL) so a `status` run and a filing in another session
  cannot drop each other's changes. A lock older than a timeout is broken,
  with its age re-measured on every retry rather than against a fixed start
  time. The write itself goes to a temp file then rename, so a crash never
  leaves a half-written ledger.
- `/bug-filer status`: for every entry whose last seen state is not in the
  Completed or Removed state category, fetch state, assignee, and comments;
  report changes since the last check (state moves, assignment, new
  comments with author and first line); update the ledger. State categories
  come from the Bug type's states API, so area-specific state names need no
  list. A Resolved bug stays tracked until it reaches Completed.

## 6. ReproSteps content

Layout, HTML, h3 sections in this order:

1. **Summary**: what fails, who is exposed, versions affected.
2. **Steps to reproduce**: list; exact versions, inputs, statuses.
3. **Actual**: one bullet per mechanism, each with a permalink at a commit
   SHA (never a branch).
4. **Expected**: per mechanism.
5. **Impact**: in caller terms (status codes, user-visible effect), the
   dependent work by name, production sightings (account, window,
   attribute names), and who else is exposed.
6. **Related**: adjacent behavior worth a decision. Omitted when empty.
7. One closing line: how it was found and how it was reproduced, or "found
   by code review, not yet reproduced".

Content rules:

- No customer PII, studio ids, secrets, or tokens.
- No em or en dashes.
- Guesses labeled as such ("likely cause, not confirmed").

`lint` checks mechanically, in two tiers:

- Errors (block the gate until fixed): em or en dash characters;
  `github.com` `blob/` or `tree/` links whose ref is not a 40-character SHA
  (other hosts are not checked for this); a required section (Summary,
  Steps to reproduce, Actual, Expected, Impact) missing, empty, or out of
  order; in any URL, including a `github.com` permalink at a SHA, a
  query-string, fragment or userinfo value whose name or shape reads as a credential
  (token, key, secret, sig, password, pwd, authorization, bearer).
- Flags (shown at the gate for praty to judge): GUID-shaped and long
  token-shaped strings in prose. Correlation and trace ids can be legitimate
  evidence, so these do not block.

## 7. Layout

```
skills/team-tooling/bug-filer/
  SKILL.md                      flow, gate, owner branch
  references/
    discovery.md                Slack and WIQL discovery steps, exclusions
    reprosteps-template.html    section skeleton
    content-rules.md            evidence bar, severity reasons, lint rules
  scripts/
    ado_bug.py                  recent | dupes | get | iteration | lint | create | update | comment | status
skill-tests/bug-filer/tests/
  test_ado_bug.py               offline: patch body, read-back diff, lint, ledger
```

README gains a table row and install lines. The global memory rule
`file-ado-bug-before-asking-another-domain` gains a pointer to the skill,
and its index line names `bug-filer`.

## 8. Verification

- Offline pytest for patch construction, read-back diffing (including the
  mismatch path), lint, and ledger updates, with a test of two interleaved
  ledger writers. No network. Fixtures are synthetic (made-up component,
  area, and links), never copied from a real bug, because the repo is
  public.
- Skill pressure scenarios per superpowers:writing-skills (baseline run
  without the skill first). Run during the build; the scenarios and their
  outcomes go in the PR description, not in committed files.
- A dry run against the reference bug named in the build brief (kept out of
  the repo) that creates nothing: the draft must match its area, iteration
  habit, severity, tag, and section layout. Manual, shown in the session;
  nothing from it is committed.

## 9. Designer's calls (not discussed with praty)

- Script CLI takes `--org` / `--project` on every ADO call except `status`, which reads them from the ledger.
- Read-back uses the normalized comparison in 5.8.
- PBI found from session context, confirmed or supplied at the gate.
- `status` closes out on the Completed or Removed state category.
- Slack reading stays in SKILL.md (MCP tools); the script is ADO-only.
- Lint has blocking errors and non-blocking flags (section 6).
- Ledger home overridable by `BUG_FILER_HOME`; lock file plus atomic writes.
- Org-specific exclusions in a local `config.json`, not the repo.
- Synthetic test fixtures; dry run and pressure scenarios not committed.

## 10. Left to the builder

- WIQL versus the work item search API for `dupes`, as long as it covers
  title, ReproSteps, and tags across the project.
- Exact ledger table format (the script owns all writes to it).
- Draft JSON schema between the skill and `ado_bug.py create`.
