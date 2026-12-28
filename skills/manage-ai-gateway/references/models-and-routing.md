# Model aliases, registrations, and routing

Low-level JSON schemas, update semantics, alias pool routing, and deletion order for `model-provider`, `model`, and `model-alias`.

## Low-level provider JSON schemas

Use `--kind Foundry --foundry @foundry.json --authentication @auth.json` when selecting a user-assigned managed identity, API key authentication, or managing RBAC separately from `--foundry-resource-id "<account-id>"`:

```json
{
  "endpoint": {"url": "https://<account>.openai.azure.com/"},
  "resourceIds": ["/subscriptions/<sub>/resourceGroups/<rg>/providers/Microsoft.CognitiveServices/accounts/<account>"]
}
```

`auth.json` (top-level GA provider authentication):

```json
{"managedIdentity": {"resource": "https://cognitiveservices.azure.com/", "clientId": "<optional-uami-client-id>"}}
```

- Omit `clientId` to use the gateway's system-assigned identity. For header (API key) authentication use `{"headers": [{"name": "api-key", "value": "<secret>"}]}` from a protected file.
- `endpoint` also accepts a plain URL string. Older nested `authentication` inside `--foundry`/`--custom` is still accepted for compatibility; don't combine it with `--authentication`.
- For `--kind Custom --custom @custom.json`, omit `resourceIds` and use header authentication (`Custom` providers do not support `ManagedIdentity` or `model-provider sync`). `--kind` also accepts `GitHub` (ARM API `2026-11-01` only); check `az aigateway model-provider create --help` for its settings.
- `model-provider update --foundry` / `--custom` merges supplied fields into existing configuration without overwriting omitted credentials. Changing the endpoint's scheme, host, or port requires complete replacement `--authentication` in the same command; path-only changes keep saved credentials. Changing authentication kind requires a complete authentication object.

## Low-level model JSON schema and updates

`deployment.json` (`resourceId` and `modelVersion` are optional for `Custom` providers):

```json
{
  "modelName": "<backend-deployment-or-model-name>",
  "modelVersion": "<optional-version>",
  "resourceId": "/subscriptions/<sub>/resourceGroups/<rg>/providers/Microsoft.CognitiveServices/accounts/<account>/deployments/<deployment>"
}
```

- `model create` takes `--deployment-config @deployment.json`; `model update` takes `--deployment @deployment.json` (replaces the full deployment object). `model create --deployment <name>` is different: it names a Foundry deployment for `--foundry-resource-id` onboarding.
- `--supported-endpoints` accepts space-separated paths (for example `/openai/v1/chat/completions /openai/v1/responses` or `/anthropic/v1/messages`) and replaces the endpoint list on update.
- GA API-to-backend path mappings: repeat `--endpoint api=<api> path=<backend-path>` (or pass `--endpoints` JSON) on `model create` or `model update`, for example `--endpoint api=v1/embeddings path=/openai/v1/embeddings`.

## Alias pool

Each `--backend-model` target must be a gateway model registration on the same gateway—a full ARM ID (`$GATEWAY_ID/workspaces/default/modelProviders/$PROVIDER/models/$MODEL`) or the `$PROVIDER/models/$MODEL` shorthand—never a Foundry deployment ID.

| Routing pattern | Target configuration | Behavior |
| --- | --- | --- |
| Single target | `A: priority=0 weight=100` | All traffic routes to `A` |
| Weighted split (active-active / canary) | `A: priority=0 weight=75`, `B: priority=0 weight=25` | 3:1 traffic split across healthy models in priority `0` |
| Primary + fallback | `A: priority=0 weight=100`, `B: priority=1 weight=100` | `A` handles traffic; `B` serves only when priority `0` is unavailable |

- `priority`: integer `0–100` (lower number = higher precedence).
- `weight`: integer `1–100` (relative share within the same priority; does not need to sum to 100; `0` is invalid).
- Passing `--backend-model` (or `--backend-models @pool.json`) **replaces the entire target pool** (1–30 unique models). Read `model-alias show` first to preserve existing targets. For targets whose `resourceId` matches, `set`/`update` keep fields the flags can't express (`when`, `selectorModelName`).
- `model-alias update` and `set` on an existing alias send only the supplied properties with `If-Match`; a stale ETag fails instead of overwriting a concurrent change.

## Routing controls

`model-alias create`, `set`, and `update` (ARM API `2026-11-01`) also accept:

| Flag | Purpose |
| --- | --- |
| `--selection-order` | Ordered selection stages: `priority` (exactly one required), `autoModelSelection`, `sessionBackendPreference` |
| `--session-key` | CEL expression returning the caller session key for session affinity |
| `--auto-model-selection-objective` | `Balanced`, `Cost`, or `Quality`; pair with `selector-model-name=<name>` on each `--backend-model` |
| `--allowed-request-overrides` | Per-request overrides callers may send: `model`, `objective`, `filterModelsForToolCompatibility` |
| `--failure` / `--failures` | Ordered failure rules: `when=@cel(...)` plus optional `retry-attempts=<n>` and `exclude-for=<ISO-8601 duration>` |
| `--max-retry-attempts` | Maximum additional backend attempts after the first request |

A `--backend-model` target can also carry `when=@cel(...)` to control eligibility. Run `az aigateway model-alias create --help` for the current example of automatic selection with failover. With `--api-version 2025-09-01-preview`, these options fail fast instead of being dropped.

## Safe deletion order

1. Retarget or delete aliases referencing the model (`az aigateway model-alias update` or `delete`).
2. Delete the model registration (`az aigateway model delete --subscription "$SUB" -g "$RG" --gateway-name "$GW" --provider-name "$PROVIDER" -n "$MODEL" --yes`).
3. Delete the provider once it has no remaining models (`az aigateway model-provider delete --subscription "$SUB" -g "$RG" --gateway-name "$GW" -n "$PROVIDER" --yes`).


