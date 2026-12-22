# ldcli calls the scripts make

| Script | Call |
|---|---|
| `ld_state.py` | `ldcli flags get --project <p> --flag <k> -o json` |
| `ld_step.py` | `ldcli flags update --project <p> --flag <k> --semantic-patch --data '<json>' -o json` |
| `ld_served.py` | `ldcli contexts evaluate-instance --project <p> --environment <e> --data '<context json>' -o json`, paced and retried on 429 |
| `adopt` mode (by hand) | `ldcli audit-log list --spec "proj/<p>:env/*:flag/<k>" -o json` |

## Semantic patch bodies

```json
{"environmentKey": "production",
 "comment": "10% -> 25% (go 2026-12-08: \"ship 25\")",
 "instructions": [{"kind": "updateFallthroughVariationOrRollout",
                   "rolloutWeights": {"<true _id>": 25000, "<false _id>": 75000},
                   "rolloutContextKind": "user", "rolloutBucketBy": "siteId"}]}
```

- **Rule steps** use `updateRuleVariationOrRollout` with a `ruleId`. When
  `rule_label` is set, add `updateRuleDescription`.
- **Weights** are in thousandths and sum to 100000.
- **Keep the live** `rolloutContextKind` and `rolloutBucketBy`. Changing
  either reshuffles which contexts are in the rollout.
- **Step 0** (`ld_step.py init`) sends, one write each:
  1. the moving part to 0%;
  2. `addTargets` (`variationId`, `values`, `contextKind`);
  3. `turnFlagOn`.

  The order matters. If an off flag's moving part already serves the new
  path, it goes to 100% the moment the flag turns on.

## Gotchas

- `--data` takes the literal JSON string. `@file.json` fails.
- Without `--semantic-patch`, the body is read as a JSON patch.
- `flags get` has no environment flag. Read `.environments.<env>` from the
  full response; the version is `.environments.<env>.version`.
- On an API error ldcli prints JSON and exits 1. The scripts turn that into
  exit 66, or into "refused" when an update failed and the flag is
  unchanged.
- **`evaluate-instance` output** (checked live):
  - It returns `{"items": [{"key", "name", "_value", "reason": {"kind", "ruleID", ...}}], "totalCount"}`.
  - `key` is the flag key, and `name` is its display name.
  - `reason.kind` is `TARGET_MATCH`, `RULE_MATCH`, `FALLTHROUGH` or `OFF`.
- A context with only a key cannot match an attribute rule. Sampled contexts
  carry the attributes the rules test.
- Each flag has its own salt, so 10% on two flags is two different sets of
  sites. Buckets nest within one flag: the 10% sites stay in at 25%.
- Archiving a flag serves its off variation, which is the old path. Archive
  only after the removal PR is merged and deployed.
