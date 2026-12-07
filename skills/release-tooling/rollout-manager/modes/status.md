# status `[flag]`

Read-only, and works from any session. It changes no state, except for
re-arming this session's own schedule (below).

For each rollout in `~/.claude/rollout-manager/active.json` (or the one
named), print one block:

- **Flag and step:** the flag key, the current step and `state.flag_version`.
  Also the live version from `ld_state.py`, marked when the two differ.
- **Next step:** what it is, and when, from `policy.py`. Include the
  conditions that are not met.
- **Authority:** automatic, or needs the user's go.
- **Last check:** its window and verdict, and the session verdict when there
  is one.
- **Open trips.**
- **Unchecked time since the flip:** the intervals in the `coverage_complete`
  detail from `policy.py`. Mark each one that matches an `uncovered` entry
  with its `why`. Write "none" when there are none.
- **Lease:** the owner name and the heartbeat's age. A heartbeat older than
  two check intervals is called out as **stale: nobody is checking this
  rollout**.
- **Schedule:** whether this session's `CronList` has the tick job.

At the end, one line for the watchdog: installed or not.

## Schedule re-arm

If this session holds the lease on any rollout and no tick job is armed,
re-arm it as `modes/plan.md` section 8 describes, and say so.

A stale lease held under this session's name can be taken over only with the
user's go (`lease claim ... --go-quote`). That happens, for example, after a
restart lost the old owner id.
