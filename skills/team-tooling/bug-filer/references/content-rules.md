# Content rules

## Data

Repro steps use synthetic or redacted data only. Never customer
identifiers, site or studio ids, production record contents, tokens, or
secrets. Correlation and trace ids may appear when they are the evidence;
lint flags them for the user to judge.

## Evidence bar

- Code claims link to the line at a 40-character commit SHA, never a branch.
- Package claims name the exact versions tested.
- Each mechanism is either reproduced (say how) or marked "found by code
  review, not yet reproduced".
- Guesses are labeled: "likely cause, not confirmed".

## Sections

Use `reprosteps-template.html`: Summary, Steps to reproduce, Actual,
Expected, Impact, Related (omit when empty), then one closing line on how
it was found and reproduced, set off by an `<hr>` that ends the last section. Actual has one bullet per mechanism with its
permalink; Expected answers each mechanism. Impact is in caller terms
(status codes, what the user sees), names our dependent work, gives
production sightings (where, window, attribute names), and who else is
exposed.

## Title

`<Component>: <what goes wrong> instead of <what should happen>`, when that
shape fits.

## Severity and Priority

- `3 - Medium` by default.
- `2 - High` for active production impact or an exploitable security gap.
- `4 - Low` for cosmetic or log-only issues.
- Never `1 - Critical`. State the reason for any non-default value at the
  gate.
- Priority: unset on another team's bug. On the user's own squad's area,
  set it only if that area's bugs set it.

## Links

- Related to our PBI when one exists. Look for it in this order: an `AB#`
  in the branch's PR title or commits, the effort's `.docs` folder, the
  conversation. None found: the gate says "no PBI" and the user may supply
  one.
- A parent link only when the area's own bugs use one.
- Never put the bug id in a PR title or body; a PR carries only its PBI.

## Security findings

An auth, permission, or data-exposure gap: file in the owning area like any
bug, add a `security` tag, Severity 2 when exploitable. The Slack ask is
"possible security issue, could you take a look?" plus the link, with no
mechanism, endpoint, or exploit step.

## Style

No em or en dashes, no bullet walls, no inflated language. Run the
`humanizer` skill on the prose, then `lint`.

## Lint

`ado_bug.py lint --file <html>`; add `--comment` for a comment body, which has no sections.

Errors (block the gate until fixed):

- em or en dash characters, including `&mdash;` and `&ndash;`;
- `github.com` `blob/` or `tree/` links whose ref is not a 40-character SHA;
- a required section (Summary, Steps to reproduce, Actual, Expected, Impact)
  missing, empty, or out of order;
- in any URL, including a `github.com` permalink, user info, or a query
  parameter or fragment parameter whose name or value reads as a credential
  (token, key, secret, sig, code, password, pwd, authorization, bearer). An Azure Repos link with
  `version=GC<40-character SHA>` passes;
- a URL that does not parse.

Flags (shown at the gate for the user to judge): GUID-shaped and long
token-shaped strings in prose, and secret-shaped assignments such as
`password=...` or `Authorization: ...`.
