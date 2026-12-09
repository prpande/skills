# App-read flags (`flag.kind: "app"`)

The app reads the flag, and the backend never sees the served value. Several
things change.

- **Control.**
  - The split is told by where traffic arrives: old path against new path in
    server and mobile telemetry, or the calling app's identity (for example
    `parent.app`, or the request path).
  - The plan names the attribute or path that marks each side.
  - With no such mark, say so at plan time and propose one.
- **Version ceiling.**
  - Builds older than the first wired version never read the flag.
  - At plan time, measure their share of traffic and set
    `flag.version_ceiling` to the wired share.
  - The expected new-path share is step × ceiling, so 100% on the flag is
    not 100% of traffic.
- **Device-side failures.**
  - DNS, TLS, WAF and auth-header failures never reach the backend.
  - The core gate adds a mobile-telemetry check: request errors by host on
    the new path against the old path. A host failing most new-path calls
    trips `wrong_host`.
- **Moving part.**
  - It is often a platform rule (`platform in [iOS]`), not the fallthrough.
  - The other platforms' rules must stay unchanged, and `ld_step.py`
    asserts it.
  - Do not step the iOS rule because "the rollout is at 70%" when 70% was
    Android's rule.
- **Flag-off is not instant.**
  - Devices pick up a change on their next flag update or on an app restart.
  - The plan states this, and states that the flag-off grant protects little
    until the rollback lag has been measured once on internal contexts.
  - Measuring it is a planned step that needs the user's go. Record the
    measured lag and set `rollback_lag_measured: true`.
- **Leak check.** Cached flag values cause some leakage after each step, so
  the cohort threshold allows for it.
