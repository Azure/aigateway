---
name: manage-ai-gateway
version: "1.0.0"
description: "Create, configure, administer, troubleshoot, and operate Microsoft.ApiManagement/aigateways resources with the official Azure AI Gateway CLI. Manage providers, models, aliases, MCP sources, policies, client keys, managed identities, networking, private endpoint connections, and telemetry. Use for administrator tasks, not application integration or APIM migration."
---

# Manage Azure AI Gateway

Manage `Microsoft.ApiManagement/aigateways` resources (`default` workspace) with `az aigateway` (or `az aig`). Never use `az rest` or target legacy `Microsoft.ApiManagement/service`; migrating an existing APIM workload is outside this skill, so do not read, convert, or replicate source APIM configuration here. External resources must already exist; only RBAC role assignments required for gateway operation may be created via `az role assignment create` after confirmation.

## Prerequisites and target resolution

Discover missing context with Azure CLI before asking the user. Ask only when multiple candidates match or external values (new gateway region, custom URL, or secret) cannot be discovered.

1. **Extension**: Run `az aigateway version`. If missing, ask approval to install via `curl -fsSL https://aka.ms/aigateway-cli-install | bash` (`cli/install.ps1` on Windows).
2. **Subscription**: Resolve `SUB` from user input or `az account show --query id -o tsv`. Pass `--subscription "$SUB"` on every command so name-based commands do not fall back to the default subscription.
3. **Discovery**: Resolve omitted gateways (`az aigateway list --subscription "$SUB" [-g "$RG"] -o json`, filtering `type == "Microsoft.ApiManagement/aigateways"`), Foundry accounts/deployments (`az cognitiveservices account list` / `deployment list`), identities (`az identity list`), subnets (`az network vnet subnet list`), or Application Insights (`az resource show`).

```bash
SUB="<subscription-id>"
RG="<resource-group>"
GW="<gateway-name>"
GATEWAY_ID="/subscriptions/$SUB/resourceGroups/$RG/providers/Microsoft.ApiManagement/aigateways/$GW"
```

| Target resource | Selector flags (always include `--subscription "$SUB"`) |
| --- | --- |
| Gateway (`create`, `show`, `update`, `delete`, `wait`), `identity`, `network` | `-g "$RG" -n "$GW"` (or `--ids "$GATEWAY_ID"`, except on `create` and `identity`) |
| Workspace children (`model-provider`, `model-alias`, `mcp`, `api-key`, `telemetry-exporter`, `network private-endpoint-connection`) | `-g "$RG" --gateway-name "$GW" -n "<child-name>"`, or one exact child ARM ID with `--ids` where `--help` exposes it (including direct `create`) |
| Workspace policies (`policy`) | `-g "$RG" --gateway-name "$GW"` |
| Provider children (`model`, `model policy`) | `-g "$RG" --gateway-name "$GW" --provider-name "$PROVIDER" -n "$MODEL"` |
| MCP sources (`mcp source`) | `-g "$RG" --gateway-name "$GW" --tool-server-name "$MCP_NAME" [--namespace "$NS"]` |
| Child `list` commands, `policy list`, `model policy list`, `network private-link-resource list`, `network private-endpoint-connection` | `--gateway-id "$GATEWAY_ID"` instead of `-g`/`--gateway-name` |

- **Workspace-scoped callers**: When the administrator holds roles on the gateway or workspace but cannot enumerate the resource group, use `--gateway-id` (and `--ids` for direct child creates) rather than asking for broader access. `--gateway-id` cannot be combined with `-g` or `--gateway-name`.
- **API version**: The CLI targets ARM API `2026-11-01` by default. Use `--api-version 2025-09-01-preview` (or `AZURE_AIGATEWAY_API_VERSION` / `az config set aigateway.api_version=...`) only when the user needs the older contract; `2026-11-01`-only options then fail fast without sending a request—report that, don't drop the option.
- Run `az aigateway <group> <command> --help` (or see the [command reference](https://github.com/Azure/aigateway/blob/main/cli/command-reference.md)) for flags this skill doesn't list; don't conclude a capability is missing because it isn't shown here.

## Create a gateway

Check `az aigateway list --subscription "$SUB" -g "$RG" -o json` first to avoid overwriting an existing gateway.

```bash
az aigateway create --subscription "$SUB" -g "$RG" -n "$GW" --location "$LOCATION" \
  [--sku Consumption] [--public-network-access Disabled] \
  [--system-assigned true] [--subnet "$SUBNET_ID"] [--tags env=prod]

az aigateway update --ids "$GATEWAY_ID" --subscription "$SUB" [--tags @tags.json] [--sku Consumption]
az aigateway delete --ids "$GATEWAY_ID" --subscription "$SUB" --yes
```

- Omit `--sku` to let the service choose its default SKU; `Consumption` is the value the CLI accepts explicitly. `--user-assigned` is rejected on `create`; attach UAMIs afterwards with `az aigateway identity assign`.
- `--public-network-access` defaults to `Enabled`. Pass `Disabled` when the user wants a private gateway from day one: clients then need an approved private endpoint (see [references/networking.md](references/networking.md)). `--subnet` (outbound VNet integration) is independent of inbound access.
- Runtime URL: `properties.gatewayUrl` (or `https://` + `properties.frontend.defaultHostname`).
- `--tags` replaces all tags—merge existing tags from `show` first. Deleting a `Microsoft.ApiManagement/aigateways` resource is permanent (no soft-delete record to recover or purge).
- See [references/gateway-lifecycle.md](references/gateway-lifecycle.md) for `--no-wait` polling.

## Configure gateway assets

### 1. Models, providers, and aliases (`model-provider`, `model`, `model-alias`)

Clients call **model aliases** (`properties.aliasName`, set via `--routing-name`), never provider or model registration names.

```bash
# Onboard one Foundry deployment (enables system MI, grants Foundry User on account, creates/reuses provider + model)
az aigateway model create --subscription "$SUB" -g "$RG" --gateway-name "$GW" \
  --foundry-resource-id "$FOUNDRY_ACCOUNT_ID" --deployment "$DEPLOYMENT_NAME"

# Register a Foundry provider only (enables system MI and grants Foundry User by default, without importing deployments)
az aigateway model-provider create --subscription "$SUB" -g "$RG" --gateway-name "$GW" \
  --foundry-resource-id "$FOUNDRY_ACCOUNT_ID"

# Bulk-onboard all deployments in a Foundry account
az aigateway model-provider import --subscription "$SUB" -g "$RG" --gateway-name "$GW" \
  --foundry-resource-id "$FOUNDRY_ACCOUNT_ID"

# Reconcile Foundry provider with current deployments (preview first; apply deletes stale unaliased models)
az aigateway model-provider sync --subscription "$SUB" -g "$RG" --gateway-name "$GW" \
  -n "$PROVIDER" --create-default-aliases --dry-run

# Custom or low-level provider + model
az aigateway model-provider create --subscription "$SUB" -g "$RG" --gateway-name "$GW" -n "$PROVIDER" --kind Custom --custom @custom.json
az aigateway model create --subscription "$SUB" -g "$RG" --gateway-name "$GW" --provider-name "$PROVIDER" -n "$MODEL" \
  --deployment-config '{"modelName":"<backend-model>"}' --api-format OpenAIChatCompletions --supported-endpoints /v1/chat/completions

# Create 1:1 default aliases for all models in a provider
az aigateway model list --subscription "$SUB" -g "$RG" --gateway-name "$GW" --provider-name "$PROVIDER" -o json \
  | az aigateway model-alias create

# Create or update an alias (`set` upserts; `create` fails if the alias exists). Targets accept full model ARM IDs or `<provider>/models/<model>` shorthand
az aigateway model-alias set --subscription "$SUB" -g "$RG" --gateway-name "$GW" -n "$ALIAS" --routing-name "$ROUTING_NAME" \
  --backend-model resource-id="$MODEL_A_ID" priority=0 weight=80 \
  --backend-model resource-id="$MODEL_B_ID" priority=0 weight=20 \
  --backend-model resource-id="$FALLBACK_MODEL_ID" priority=1 weight=100 \
  [--max-retry-attempts 1]
```

Aliases also expose GA routing controls on `create`, `set`, and `update`: `--selection-order`, `--session-key`, `--auto-model-selection-objective`, `--allowed-request-overrides`, `--failure`/`--failures`, and `--max-retry-attempts`. `model create`/`update` accept repeatable `--endpoint api=<api> path=<backend-path>` mappings. See [references/models-and-routing.md](references/models-and-routing.md) for provider authentication, low-level JSON schemas, `--api-format` and update flags, [alias pool routing rules](references/models-and-routing.md#alias-pool) and [routing controls](references/models-and-routing.md#routing-controls), and safe deletion order.

### 2. MCP ToolServers (`mcp`, `mcp source`)

Clients call `<gatewayUrl>/default/toolservers/<mcp-name>/mcp`. Each source's `namespace` prefixes its tools as `<namespace>_<tool>`.

```bash
az aigateway mcp create --subscription "$SUB" -g "$RG" --gateway-name "$GW" -n "$MCP_NAME" \
  --url https://learn.microsoft.com/api/mcp --namespace learn [--allow-list "learn_*"]

az aigateway mcp create --subscription "$SUB" -g "$RG" --gateway-name "$GW" -n "$MCP_NAME" \
  --endpoints '[{"kind":"mcp","namespace":"learn","required":true,"mcp":{"transport":"streamableHttp","url":"https://learn.microsoft.com/api/mcp"},"credentials":{"type":"none"}}]'

az aigateway mcp source add --subscription "$SUB" -g "$RG" --gateway-name "$GW" --tool-server-name "$MCP_NAME" \
  --namespace "$NS" --kind mcp --mcp '{"transport":"streamableHttp","url":"https://tools.example.com/mcp"}' \
  --credentials '{"type":"none"}' --required true

az aigateway mcp source remove --subscription "$SUB" -g "$RG" --gateway-name "$GW" --tool-server-name "$MCP_NAME" --namespace "$NS"
```

See [references/mcp.md](references/mcp.md) for OpenAPI/credential JSON schemas, editing existing sources (`mcp update --endpoints`), OAuth (`mcp authorize`), access state (`--access-state Active|Blocked`), and tool filtering (`--allow-list`, `--blocked`).

### 3. Governance policies (`policy`, `model policy`, `--policies`)

| Host | Read | Write | Supported `type` values |
| --- | --- | --- | --- |
| Workspace (`default`) | `policy list` | `policy set`, `set-token-limit`, `set-cost-limit`, `set-rate-limit`, `set-ip-filter`, `remove` | `tokenLimit`, `costLimit`, `requestRateLimit`, `ipFilter` |
| Model | `model policy list` | `model policy set`, `set-token-limit`, `set-cost-limit`, `remove`, or `model update --policies @file` | `tokenLimit`, `costLimit`, `requestRateLimit`, `ipFilter` |
| Alias | `model-alias show` | `model-alias update --policies @file` | `tokenLimit`, `costLimit`, `requestRateLimit`, `ipFilter` |
| MCP ToolServer | `mcp show` | `mcp update --policies @file` | `requestRateLimit`, `ipFilter`, `toolThreatProtection`, `agentHooks` |

```bash
az aigateway policy set-token-limit --subscription "$SUB" -g "$RG" --gateway-name "$GW" --token-limit 30000 --token-period minute --token-counter-key Identity
az aigateway policy set-cost-limit --subscription "$SUB" -g "$RG" --gateway-name "$GW" --amount 100 --period month --cost-counter-key Identity
az aigateway policy set-rate-limit --subscription "$SUB" -g "$RG" --gateway-name "$GW" --rate-limit 60 --rate-period minute --rate-counter-key Identity
az aigateway policy set-ip-filter --subscription "$SUB" -g "$RG" --gateway-name "$GW" --ip-filter-mode Allow --ip-addresses 203.0.113.0/24
az aigateway policy remove --subscription "$SUB" -g "$RG" --gateway-name "$GW" --remove-token-limit true
```

- **Content safety (`set-content-safety`) is unsupported on `Microsoft.ApiManagement/aigateways`** (legacy `service` only).
- Workspace/model setters update only supplied fields on the first entry of that type and preserve other policies (there is no `policy show`; use `policy list`). `set-ip-filter --ip-addresses` requires CIDR ranges with an explicit prefix length (for example `192.0.2.0/24`).
- `--policies @file` on `model` or `model-alias` **replaces the entire `properties.policies` array**—read existing policies first and preserve other entries and `id` values. On `mcp update`, a nonempty `--policies` replaces only entries with the same `type`/`id` and keeps the rest; `[]` clears all policies, and `--replace-policies` makes it an intentional full-array replacement (confirm before dropping entries).
- See [references/policies.md](references/policies.md) for `counterKey` / `scope` values and JSON schemas (`costLimit` overrides, `toolThreatProtection`, `agentHooks`).

### 4. Identities, RBAC, and caller API keys (`identity`, `api-key`)

```bash
az aigateway identity show --subscription "$SUB" -g "$RG" -n "$GW" -o json
az aigateway identity assign --subscription "$SUB" -g "$RG" -n "$GW" --system-assigned true
az aigateway identity assign --subscription "$SUB" -g "$RG" -n "$GW" --user-assigned "$UAMI_RESOURCE_ID"
az aigateway identity remove --subscription "$SUB" -g "$RG" -n "$GW" --user-assigned "$UAMI_RESOURCE_ID"

az aigateway api-key list --subscription "$SUB" -g "$RG" --gateway-name "$GW" -o json
az aigateway api-key create --subscription "$SUB" -g "$RG" --gateway-name "$GW" -n "$KEY_NAME"
az aigateway api-key update --subscription "$SUB" -g "$RG" --gateway-name "$GW" -n "$KEY_NAME" --state suspended
```

`identity show` exits with not-found if no identity is assigned yet. See [references/keys-and-identities.md](references/keys-and-identities.md) for UAMI identifier mapping (`id` vs `clientId` vs `principalId`), inbound/outbound RBAC role IDs and `az role assignment` commands, secret retrieval (`list-secrets`), and staged key rotation (`regenerate`).

### 5. Networking and private endpoint connections (`network`)

```bash
az aigateway network show --subscription "$SUB" -g "$RG" -n "$GW" -o json
az aigateway network update --subscription "$SUB" -g "$RG" -n "$GW" --public-network-access Disabled
az aigateway network update --subscription "$SUB" -g "$RG" -n "$GW" --subnet "$SUBNET_ID"
az aigateway network update --subscription "$SUB" -g "$RG" -n "$GW" --disable-vnet-integration true
az aigateway network private-link-resource list --subscription "$SUB" -g "$RG" --gateway-name "$GW" -o json
az aigateway network private-endpoint-connection list --subscription "$SUB" -g "$RG" --gateway-name "$GW" -o json
```

`network update` changes only the supplied settings. `--subnet` and `--disable-vnet-integration` are mutually exclusive. `private-link-resource list` returns the private link group ID and required private DNS zones for creating a private endpoint. See [references/networking.md](references/networking.md) for delegated subnet requirements, private-only gateways, and private endpoint connection commands (`show`, `approve`, `reject`, `delete`, `wait`).

### 6. Telemetry export (`telemetry-exporter`)

```bash
az aigateway telemetry-exporter list --subscription "$SUB" -g "$RG" --gateway-name "$GW" -o json
az aigateway telemetry-exporter create --subscription "$SUB" -g "$RG" --gateway-name "$GW" \
  -n "$EXPORTER" --kind OpenTelemetry --open-telemetry @otlp.json \
  [--application-insights "{\"resourceId\":\"$APPINSIGHTS_ID\"}"] --payload-capture false
```

See [references/telemetry-and-troubleshooting.md](references/telemetry-and-troubleshooting.md) for Application Insights OTLP/DCR discovery, `otlp.json` schemas, claim attribute mappings, and troubleshooting (there is no `telemetry-exporter wait`; verify with `telemetry-exporter show`).

## Operate

1. **Confirm only high-impact actions**: Execute requested creates, updates, and `--foundry-resource-id` onboarding directly. Ask confirmation before:
   - Deleting resources (`delete`) or applying `model-provider sync` when `--dry-run` plans deletions.
   - Dropping existing items in full-array updates (`--backend-model`, `--endpoints`, `--policies`, `--tags`, telemetry `attributes`) or weakening security policies.
   - Running standalone `az role assignment create` commands.
   - Rotating/suspending/deleting API keys, reading secrets (`api-key list-secrets`, `mcp authorize`), changing network/private-endpoint access (including `--public-network-access`), blocking an MCP server (`--access-state Blocked`), or enabling `--payload-capture true`.
2. **Protect secrets**: Never print raw keys, backend secrets, or OAuth links. CLI output and `--debug` logs redact credentials, but don't rely on that: pass secrets via environment variables or temporary `0600` JSON files outside source control (`@file.json` does not expand `$ENV_VAR`), and never pass them inline with `--debug`. Never send redacted markers (`***`) in updates; the CLI rejects them. Changing a provider endpoint's scheme, host, or port, or an MCP source's recipient, requires replacement authentication in the same update.
3. **Verify**: Check command output and run `show`/`list` to confirm target fields and preserved sibling settings. The CLI has no subcommands for model inference, MCP `tools/list` / `tools/call`, or KQL log queries; verify runtime traffic separately with an authorized HTTP/MCP client or `az monitor` query.
