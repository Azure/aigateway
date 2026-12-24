# Azure AI Gateway CLI command reference

This is the human-readable reference for the published **1.0.0b37** extension.
Start with [installation and quickstart](README.md). Use this page to find a
command, understand its purpose, and copy a configuration example. Use the
installed command's `--help` for all arguments and allowed values; help
supplements this reference rather than replacing it.

[Command groups](#command-groups) | [Resource selectors](#resource-selectors) |
[Gateway updates](#gateway-updates) |
[Models and aliases](#models-and-aliases) | [Policies](#policies) |
[MCP servers](#mcp-servers) | [Authentication](#authentication-and-keys) |
[Output and verification](#output-and-verification)

## Command groups

Prefix every entry below with `az aigateway` (or its `az aig` shorthand). This
table lists the public commands in the reviewed wheel.

| Group | Commands | Purpose |
| --- | --- | --- |
| Top level | `create`, `show`, `list`, `update`, `delete`, `wait`, `version` | Gateway lifecycle (`--sku Standard`, `--public-network-access`), tags, and installed version |
| `model-provider` | `create`, `import`, `show`, `list`, `update`, `delete`, `sync` | Backend connection, Foundry bulk onboarding, and model registration reconciliation |
| `model` | `create`, `show` (`get`), `list`, `update`, `delete` | Register existing backend models, protocol metadata, and GA endpoint mappings |
| `model-alias` | `create`, `set`, `show`, `list`, `update`, `delete` | Publish callable names, priority/weight pools, selection/session rules, and failover |
| `model policy` | `list`, `set`, `set-token-limit`, `set-cost-limit`, `remove` | Model-local token-limit and cost-limit policy configuration |
| `policy` | `list`, `set`, `set-token-limit`, `set-cost-limit`, `set-rate-limit`, `set-ip-filter`, `remove` | Default-workspace token, cost, request-rate, and CIDR IP filter controls |
| `mcp` | `create`, `import`, `show`, `list`, `update`, `delete`, `authorize` | ToolServer registration, bulk import, and configured backend OAuth initiation |
| `mcp source` | `add`, `list`, `remove` | Individual backend source membership |
| `api-key` | `create`, `show`, `list`, `update`, `delete`, `list-secrets`, `regenerate` | Dedicated named client keys for workloads requiring key authentication |
| `identity` | `assign`, `show`, `remove`, `wait` | Outbound gateway managed identities |
| `network` | `show`, `update`, `wait` | Public ingress and outbound subnet integration |
| `network private-link-resource` | `list` | Private link group IDs and required DNS zones |
| `network private-endpoint-connection` | `list`, `show`, `approve`, `reject`, `delete`, `wait` | Gateway-side private endpoint connection lookup and approval |
| `telemetry-exporter` | `create`, `show`, `list`, `update`, `delete` | Telemetry destinations and export configuration |

```bash
az aigateway version
az aig version
az aigateway model-alias create --help
az aigateway mcp source add --help
```

There is no `policy show`, `telemetry-exporter wait`, or
`model-alias create --overwrite` in this release. Use `policy list`,
bounded exporter read-back, and explicit alias `update` respectively.
`model-alias set` is an intentional create-or-update operation, not a
create-only safeguard.

The CLI does not currently expose `az aigateway migration collect-source`,
`validate`, `apply`, or `report`. Do not treat proposed migration commands as
available.

## Resource selectors

Examples use Bash and explicit subscriptions. Replace placeholders before
running them; these are independent examples, not one deployment script.

```bash
SUBSCRIPTION="<subscription-id>"
RG="<existing-resource-group>"
GATEWAY="<gateway-name>"
PROVIDER="<provider-registration-name>"
MODEL="<model-registration-name>"
ALIAS="<alias-resource-name>"
ROUTING_NAME="<callable-model-name>"
```

| Target | Selectors |
| --- | --- |
| Gateway | `--subscription "$SUBSCRIPTION" -g "$RG" -n "$GATEWAY"` |
| Provider, alias, MCP server, or API key | `--subscription "$SUBSCRIPTION" -g "$RG" --gateway-name "$GATEWAY" -n "<child-name>"` |
| Model or model policy | The child selectors above, plus `--provider-name "$PROVIDER"` |
| Workspace-scoped list or private-link inspection | `--gateway-id "<gateway-arm-id>"` (instead of `-g` and `--gateway-name`) |
| Direct child create, show, update, or delete | `--ids "<exact-child-arm-id>"` (where exposed in `--help`) |

`-g` means `--resource-group`; `-n` means `--name`. A child name does not
identify the parent gateway. Workspace-role callers without resource-group
enumeration can pass `--gateway-id` (full `Microsoft.ApiManagement/aigateways`
ARM ID) on child `list` commands (`model-provider list`, `model list`,
`model-alias list`, `model policy list`, `mcp list`, `api-key list`,
`telemetry-exporter list`, `policy list`, `network private-link-resource list`)
and `network private-endpoint-connection` commands. Direct child `create`
commands (`model-provider`, `model`, `model-alias`, `mcp`, `api-key`,
`telemetry-exporter`) accept one exact child ARM ID via `--ids`. On
`network private-endpoint-connection` (`show`, `approve`, `reject`, `delete`,
`wait`), `-n` resolves a service-side connection name first, or matches a
backing private endpoint name or full private endpoint ARM ID.
Verify returned resource IDs/types, especially where a
name can also match a legacy API Management `service`.
This guide targets `Microsoft.ApiManagement/aigateways` and its implicit
`default` workspace using default ARM API version `2026-11-01` (with 1-line
fallback to `2025-09-01-preview` via `--api-version 2025-09-01-preview`,
`AZURE_AIGATEWAY_API_VERSION=2025-09-01-preview`, or
`az config set aigateway.api_version=2025-09-01-preview`).

Use JSON files for structured arguments that support `@file`. The file must
contain the advertised object/array, not a string holding JSON. Files do
not interpolate environment variables. Protect secret-bearing files and
keep them out of source control.

## Gateway updates

**Breaking change in 1.0.0b37:** `create` and `update` accept only
`--sku Standard`, replacing `--sku Consumption`. Omit `--sku` on create to
use Standard by default; omit it on update to keep the current SKU.
SKU and public network access input is case-insensitive, and the CLI sends
the service's required spelling. Legacy API Management `service` gateways
keep their `AIGateway` SKU and do not accept `--sku` on create or update.

```bash
az aigateway update --subscription "$SUBSCRIPTION" \
  -g "$RG" -n "$GATEWAY" --sku Standard
```

`update --tags` replaces the current tag set; include every tag you want to
retain. Updating the gateway SKU or tags does not configure outbound
networking; use `network update` for that.

## Models and aliases

**An alias is required to publish a model route.** The client request's
`model` is the alias's `properties.aliasName`, not the registered model's
deployment name or ARM ID. Providers and models supply the backend
configuration; an alias connects the callable name to one or more models.

### Register a provider and model

For a Foundry provider, prepare existing backend access for the gateway
identity first. `foundry.json`:

```json
{
  "endpoint": {"url": "https://<account>.openai.azure.com/"},
  "resourceIds": ["/subscriptions/<sub>/resourceGroups/<rg>/providers/Microsoft.CognitiveServices/accounts/<account>"]
}
```

`auth.json` configures GA top-level provider authentication:

```json
{
  "managedIdentity": {"resource": "https://cognitiveservices.azure.com/"}
}
```

`deployment.json` describes an existing backend deployment:

```json
{
  "modelName": "<backend-model-name>",
  "resourceId": "/subscriptions/<sub>/resourceGroups/<rg>/providers/Microsoft.CognitiveServices/accounts/<account>/deployments/<deployment>"
}
```

```bash
az aigateway model-provider create --subscription "$SUBSCRIPTION" \
  -g "$RG" --gateway-name "$GATEWAY" -n "$PROVIDER" \
  --kind Foundry --foundry @foundry.json --authentication @auth.json
az aigateway model create --subscription "$SUBSCRIPTION" \
  -g "$RG" --gateway-name "$GATEWAY" --provider-name "$PROVIDER" -n "$MODEL" \
  --deployment-config @deployment.json --api-format OpenAIChatCompletions \
  --supported-endpoints /openai/v1/chat/completions
```

Use the selected backend's actual protocol/operation path (for Foundry / Azure
OpenAI providers, `--supported-endpoints` defaults to `/openai/v1/...` or
`/anthropic/v1/messages` when omitted). Pass repeatable `--endpoint api=<api>
path=<backend-path>` (or `--endpoints`) on `model create` and `model update`
when configuring GA API-to-backend path mappings. Low-level create uses
`--deployment-config`; general `model update` uses `--deployment` with a JSON
object (`modelName` must match the `/deployments/<name>` suffix in
`resourceId` when both are supplied). The reserved
`typesafe/v1/systemone` endpoint path is accepted without a leading slash.
On `model-provider update`, changing the
provider endpoint's scheme, host, or port requires complete replacement
authentication in the same command (`If-Match` protects reads that return an
ETag), while path-only changes preserve saved credentials; pasted `***`
placeholders are rejected.
Provider endpoint input accepts either a URL string or `{"url":"..."}`.
For managed-identity authentication updates, `clientId: null` or a complete
resource-only identity removes a saved user-assigned client ID. Supplying
only a client ID preserves the saved or default token audience.

The convenience `model-provider import --foundry-resource-id "<account-id>"`
imports every deployment, enables gateway identity, and grants **Foundry User**
on that account (`model-provider create --foundry-resource-id "<account-id>"`
registers the Foundry provider without importing deployments unless `--import-models` is passed).
`model create --foundry-resource-id "<account-id>"
--deployment "<deployment-name>"` onboards one deployment with external
access setup. These require additional permission and explicit intent.
Neither creates the underlying deployments. Foundry onboarding waits for
gateway identity updates to finish before assigning roles or creating
providers and models. Synchronous responses that report no ongoing
operation need no wait, and completed operations may omit provisioning state.

### Publish a one-target alias

```bash
MODEL_ID="$(az aigateway model show --subscription "$SUBSCRIPTION" \
  -g "$RG" --gateway-name "$GATEWAY" --provider-name "$PROVIDER" -n "$MODEL" \
  --query id -o tsv)" || exit 1
if [ -z "$MODEL_ID" ] || [ "$MODEL_ID" = "null" ]; then
  printf '%s\n' 'No model registration ID returned; stop before alias creation.' >&2
  exit 1
fi
az aigateway model-alias create --subscription "$SUBSCRIPTION" \
  -g "$RG" --gateway-name "$GATEWAY" -n "$ALIAS" --routing-name "$ROUTING_NAME" \
  --backend-model resource-id="$MODEL_ID" priority=0 weight=100
az aigateway model-alias show --subscription "$SUBSCRIPTION" \
  -g "$RG" --gateway-name "$GATEWAY" -n "$ALIAS" -o json
```

### Share traffic or prefer a fallback

An alias holds one to 30 unique model registration IDs under the same gateway.
For multiple targets, explicitly supply integer priority `0-100` and
weight `1-100` on each target.

| Intent | Example configuration | Meaning |
| --- | --- | --- |
| Active-active or canary | A: priority 0, weight 75; B: priority 0, weight 25 | Same tier, relative 3:1 request share among eligible models |
| Preferred/fallback | A: priority 0, weight 100; B: priority 1, weight 100 | Prefer A's tier; B is not an ordinary weighted share while A can serve |

Weights need not sum to 100. Priority chooses the preferred tier; weights
split traffic within that tier. `model-alias create`, `set`, and `update` also
expose GA routing controls: `--selection-order`, `--session-key`,
`--auto-model-selection-objective` (`Balanced`, `Cost`, `Quality`),
`--allowed-request-overrides`, `--failure` / `--failures`, and
`--max-retry-attempts`. Replacing an alias's backend list replaces the
**whole pool**. Preserve unrelated policies and settings.
`--session-key` requires `sessionBackendPreference` in `--selection-order`.
Pass `null` or an empty string to clear a session key or automatic model
selection objective; `--selection-order priority` removes both stages.
`--failures '[]'` or `null` clears failure rules and their retry budget.
`--max-retry-attempts null` clears just the retry budget; budget-only updates
preserve the existing failure rules, and a non-null budget requires a failure
rule action. Automatic model selection supports the parameter-compatibility
request override and rejects dated selector model names.
See [routing examples and failover verification](../skills/manage-ai-gateway/references/models-and-routing.md#alias-pool).

### Reconcile provider registrations

```bash
az aigateway model-provider sync --subscription "$SUBSCRIPTION" \
  -g "$RG" --gateway-name "$GATEWAY" -n "$PROVIDER" --dry-run
```

Review additions, stale removals, and alias dependencies before applying
without `--dry-run`. Request `--create-default-aliases true` only when
1:1 aliases are intended, and include it in both preview and apply.
Sync is sequential, not transactional. It does not provision backend
deployments; a failed discovery is not evidence that deployments are absent.

## Policies

Workspace policies are shared defaults; model/alias policies attach to those
assets. For a workspace token allowance of 30,000 tokens per minute per caller:

```bash
az aigateway policy set --subscription "$SUBSCRIPTION" \
  -g "$RG" --gateway-name "$GATEWAY" \
  --token-limit 30000 --token-period minute --token-counter-key Identity
az aigateway policy list --subscription "$SUBSCRIPTION" \
  -g "$RG" --gateway-name "$GATEWAY" -o json
```

`Identity` separates counters by authenticated identity or shared API key;
it does not pool a department's users together. Token, request, and cost
limits measure different quantities. Cost limits are estimated controls,
not a hard Azure billing cap.

Use the [policy reference](../skills/manage-ai-gateway/references/policies.md)
for model-local setters, rate/IP controls, accounting dimensions, tool
threat protection, and agent hooks. `policy set-ip-filter --ip-addresses`
requires IPv4 or IPv6 CIDR ranges with an explicit prefix length (for example
`192.0.2.0/24`). Bracketed IPv6 CIDR lists are accepted, and host bits are
normalized to the network range.
On `model` and `model-alias` commands, `--policies @file` replaces the complete
policy array; retain existing IDs and unrelated entries. These commands also accept
`--replace-policies true` to make that intent explicit, but replacement is
already the default. Omitting `--policies` preserves saved policies.
Content-safety policy commands and flags remain disabled in `1.0.0b37` pending
`2026-11-01` alignment; unrecognized server-side policy entries are preserved
unchanged during read-modify-write updates.

## MCP servers

`mcp create --url <endpoint-url>` registers a single MCP source directly, and
`mcp create --endpoints @endpoints.json` registers a multi-source endpoint
array; see the [quickstart](README.md#2-register-a-public-mcp-server) for a
complete example. Use `--allow-list` and `--blocked` with namespace-prefixed
tool names or glob patterns (`<namespace>_<toolName>`, such as `learn_*`);
pass `--allow-list null` on `mcp update` to clear an allow-list and expose all
tools (`"[]"` allows zero tools).
Use `mcp source add/list/remove` to edit individual sources. Changing an MCP
source's recipient requires replacing or removing its authentication in the
same update, and pasted `***` placeholders are rejected. A full endpoint
array update changes complete membership and may involve credentials.
MCP access-state input is case-insensitive.

Unlike model and alias policies, nonempty `mcp update --policies` input
replaces matching type/ID entries and retains unrelated policies, with a
warning when omitted policies are kept. Omitted settings on a matching entry
are not restored. Only explicitly masked secrets can be recovered, and only
when the endpoint origin has not changed. Pass `--policies '[]'` to clear all
policies, or `--replace-policies true --policies @file` to replace the full
array. Full replacement rejects masked secret placeholders.

`mcp authorize` initiates OAuth for a selected persisted backend endpoint.
It is not the caller's gateway login and does not prove authorization
completed. See [MCP configuration and OAuth lifecycle](../skills/manage-ai-gateway/references/mcp.md).
Tool discovery and execution need a separately authorized runtime client,
not just `mcp show`.

## Authentication and keys

Use **Microsoft Entra ID** OAuth tokens as the default runtime caller
authentication, granting **AI Gateway Models User** or **AI Gateway Tools User**
at the target alias, MCP server, workspace, or gateway scope. Configure
gateway-to-backend managed identity separately, with grants on the selected
model or tool target. An ARM management token, gateway runtime token, and
backend token are not interchangeable.

When a client workload requires API key authentication instead of Microsoft
Entra ID, create a dedicated named key per workload with
`az aigateway api-key create -g "$RG" --gateway-name "$GATEWAY" -n "<workload-name>"`.
`api-key create/list/show` return metadata only; run `api-key list-secrets`
explicitly with authorization and protected storage to retrieve generated key
values. Client keys grant gateway-wide runtime access rather than per-asset
roles. Rotate one primary or secondary value at a time using
`api-key regenerate --key-type primary|secondary`, move clients, and confirm
cutover before rotating the other.
See [authentication, key storage, rotation, and identity commands](../skills/manage-ai-gateway/references/keys-and-identities.md).

## Output and verification

Use `-o table` for an overview (for `model-alias list` and `model-alias show`,
`-o table` renders one row per backend target with its `Priority` and
`Weight`), `-o json` for complete metadata, and
`--query ... -o tsv` for a selected nonsecret field. Credential values,
OpenAPI `specContent`, `bearerToken`, `token`, secret-named OAuth parameters,
and source URL user info/queries/fragments are redacted from CLI output and
`--debug` logs:

```bash
az aigateway show --subscription "$SUBSCRIPTION" -g "$RG" -n "$GATEWAY" \
  --query '{id:id,state:properties.provisioningState,hostname:properties.frontend.defaultHostname}' -o json
```

Prefix the returned `hostname` with `https://` to get the gateway runtime
URL. If the hostname is missing, ask the gateway owner for the published
runtime URL rather than deriving it from the gateway name.

For list commands exposing `--max-items` and `--next-token`, retain and
follow continuation tokens before claiming an inventory is complete.
For asynchronous operations, use the matching `wait` and a bounded timeout
where exposed; otherwise use bounded read-back. Acceptance is not completion.

For native gateways, `network show` returns `publicNetworkAccess`, `backend`,
and `provisioningState`. Query `backend.subnet.id` for the outbound subnet,
not the legacy `virtualNetworkConfiguration.subnetResourceId`.
Private endpoint approval preserves the supplied description and waits for
provisioning when needed unless `--no-wait` is supplied. Approval and rejection
also confirm the connection state when the response omits provisioning state.

`telemetry-exporter update` keeps omitted endpoints, accepts explicit null
endpoint clearing, and rejects exporter kind changes. Hidden URL components
are shown as `***`. Policy, model, and alias table columns are corrected in
this release; use JSON when inspecting complete configuration.
Deleting a missing client key now reports a warning.

Management reads establish saved configuration, not successful inference,
MCP tool exposure, policy enforcement, or telemetry ingestion.
Runtime clients use the gateway URL and published alias/MCP endpoint.
Do not bypass the gateway or switch caller identities to hide a failure.

Gateway deletion affects consumers and can retain a soft-delete record.
Deleting a model registration does not delete its external deployment.
Private endpoint connection commands manage the gateway-side connection,
not the backing private endpoint or DNS.
