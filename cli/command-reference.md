# Azure AI Gateway CLI command reference

This reference covers the Azure AI Gateway CLI extension **1.0.0b37**: 14
command groups and 73 public commands. Start with the [CLI quickstart](README.md)
or browse the [product docs](https://aka.ms/aigateway/docs). The `az aig`
shorthand also works. Square brackets mark optional syntax.

## Global options

| Option | Use |
| --- | --- |
| `--api-version` | Override the ARM API version. |
| `--debug` | Show debug logs. |
| `--help`, `-h` | Show command help. |
| `--only-show-errors` | Suppress warnings. |
| `--output`, `-o` | Choose json, jsonc, none, table, tsv, yaml, or yamlc. |
| `--query` | Select fields using JMESPath. |
| `--subscription` | Use a subscription name or ID instead of the active one. |
| `--verbose` | Show more detail. |

The default ARM API version is `2026-11-01`. Use
`--api-version 2025-09-01-preview` if you need the preview fallback, or set
`AZURE_AIGATEWAY_API_VERSION` or `az config set aigateway.api_version=<version>`.
The CLI targets the `default` workspace. The independent examples below use
an existing resource group named `rg-ai` and a gateway named `gw-01`.
For structured arguments that accept `@file`, give the path to a JSON file
that contains the object or array, not a quoted JSON string.

## Runtime access with Microsoft Entra ID

Assign **AI Gateway Models User** on the model alias and **AI Gateway Tools
User** on the MCP server, not on the whole gateway. Use the caller's Entra
object ID and the asset's ARM ID. The examples assume an existing `chat-prod`
alias and `learn` MCP server and grant access to the signed-in user. For apps,
assign the same roles to the service principal or managed identity.
Gateway-to-backend credentials are separate.

### Bash

```bash
ACTOR=$(az ad signed-in-user show --query id -o tsv)
ALIAS_ID=$(az aigateway model-alias show -g rg-ai --gateway-name gw-01 -n chat-prod --query id -o tsv)
MCP_ID=$(az aigateway mcp show -g rg-ai --gateway-name gw-01 -n learn --query id -o tsv)
az role assignment create --assignee-object-id "$ACTOR" --assignee-principal-type User \
  --role a6b68e3d-a1f0-4c60-8678-237c050cf4ea --scope "$ALIAS_ID" -o none
az role assignment create --assignee-object-id "$ACTOR" --assignee-principal-type User \
  --role dce03f8d-857f-4e40-a90d-67770fa6ecd2 --scope "$MCP_ID" -o none
TOKEN=$(az account get-access-token --scope https://ai.gateway.azure.com/Data.All --query accessToken -o tsv)
```

### PowerShell

```powershell
$Actor = az ad signed-in-user show --query id -o tsv
$AliasId = az aigateway model-alias show -g rg-ai --gateway-name gw-01 -n chat-prod --query id -o tsv
$McpId = az aigateway mcp show -g rg-ai --gateway-name gw-01 -n learn --query id -o tsv
az role assignment create --assignee-object-id $Actor --assignee-principal-type User `
  --role a6b68e3d-a1f0-4c60-8678-237c050cf4ea --scope $AliasId -o none
az role assignment create --assignee-object-id $Actor --assignee-principal-type User `
  --role dce03f8d-857f-4e40-a90d-67770fa6ecd2 --scope $McpId -o none
$Token = az account get-access-token --scope https://ai.gateway.azure.com/Data.All --query accessToken -o tsv
```

Send the token using the `Authorization: Bearer` header. See the
[chat completion test](README.md#4-call-the-gateway) or the
[MCP client reference](../skills/use-ai-gateway/references/mcp.md) for a runtime
request. A management read only confirms configuration.

## Gateway lifecycle

Create, inspect, update, or delete a gateway and check the installed CLI version.

| Command and options | Additional option aliases |
| --- | --- |
| `az aigateway create [--no-wait] --name <value> --resource-group <value> [--system-assigned {false,true}] [--user-assigned <json-or-@file>] --location <value> [--tags <json-or-@file>] [--publisher-email <value>] [--publisher-name <value>] [--sku {Standard}] [--public-network-access {Enabled,Disabled}] [--subnet <value>]` | `--name`: `-n`, `--gateway-name`; `--resource-group`: `-g`; `--system-assigned`: `--mi-system-assigned`; `--user-assigned`: `--mi-user-assigned`; `--location`: `-l` |
| `az aigateway delete [--no-wait] --name <value> --resource-group <value> [--yes]` | `--name`: `-n`, `--gateway-name`; `--resource-group`: `-g`; `--yes`: `-y` |
| `az aigateway list [--next-token <value>] [--max-items <value>] [--resource-group <value>] [--skip-token <value>] [--top <integer>]` | `--resource-group`: `-g` |
| `az aigateway show --name <value> --resource-group <value>` | `--name`: `-n`, `--gateway-name`; `--resource-group`: `-g` |
| `az aigateway update [--no-wait] --name <value> --resource-group <value> [--tags <json-or-@file>] [--sku {Standard}]` | `--name`: `-n`, `--gateway-name`; `--resource-group`: `-g` |
| `az aigateway version` | |
| `az aigateway wait --name <value> --resource-group <value> [--timeout <integer>] [--interval <integer>] [--deleted] [--created] [--updated] [--exists] [--custom <value>]` | `--name`: `-n`, `--gateway-name`; `--resource-group`: `-g` |

`Standard` is the only SKU for Azure AI Gateway. Setting tags replaces the
complete tag set. Public ingress and outbound subnet integration are separate.

**Bash**

```bash
az aigateway create -g rg-ai -n gw-01 \
  --location eastus2 --sku Standard
```

**PowerShell**

```powershell
az aigateway create -g rg-ai -n gw-01 `
  --location eastus2 --sku Standard
```

## `api-key`

Manage named gateway-wide runtime keys.

| Command and options | Additional option aliases |
| --- | --- |
| `az aigateway api-key create [--name <value>] [--gateway-name <value>] [--resource-group <value>] [--display-name <value>] [--state {active,suspended}] [--ids <json-or-@file>]` | `--name`: `-n`, `--api-key-name`; `--resource-group`: `-g` |
| `az aigateway api-key delete --name <value> --gateway-name <value> --resource-group <value> [--yes]` | `--name`: `-n`, `--api-key-name`; `--resource-group`: `-g`; `--yes`: `-y` |
| `az aigateway api-key list [--next-token <value>] [--max-items <value>] [--gateway-name <value>] [--resource-group <value>] [--gateway-id <value>]` | `--resource-group`: `-g` |
| `az aigateway api-key list-secrets --name <value> --gateway-name <value> --resource-group <value>` | `--name`: `-n`, `--api-key-name`; `--resource-group`: `-g` |
| `az aigateway api-key regenerate --name <value> --gateway-name <value> --resource-group <value> --key-type {primary,secondary}` | `--name`: `-n`, `--api-key-name`; `--resource-group`: `-g` |
| `az aigateway api-key show --name <value> --gateway-name <value> --resource-group <value>` | `--name`: `-n`, `--api-key-name`; `--resource-group`: `-g` |
| `az aigateway api-key update --name <value> --gateway-name <value> --resource-group <value> [--state {active,suspended}] [--display-name <value>] [--expiration-date <value>] [--primary-key <value>] [--secondary-key <value>]` | `--name`: `-n`, `--api-key-name`; `--resource-group`: `-g` |

### Clients that need API keys

Use a dedicated named key per workload when it cannot use Entra. Create and
show return metadata only. `list-secrets` returns key values: run it only in
a protected session and store the result securely. Rotate one key at a time.
See [key rotation and identity guidance](../skills/manage-ai-gateway/references/keys-and-identities.md).

**Bash**

```bash
az aigateway api-key create -g rg-ai --gateway-name gw-01 -n batch-client
az aigateway api-key list-secrets -g rg-ai --gateway-name gw-01 -n batch-client
```

**PowerShell**

```powershell
az aigateway api-key create -g rg-ai --gateway-name gw-01 -n batch-client
az aigateway api-key list-secrets -g rg-ai --gateway-name gw-01 -n batch-client
```

## `identity`

Manage the gateway's outbound managed identities.

| Command and options | Additional option aliases |
| --- | --- |
| `az aigateway identity assign [--no-wait] --name <value> --resource-group <value> [--system-assigned {false,true}] [--user-assigned <json-or-@file>]` | `--name`: `-n`, `--gateway-name`; `--resource-group`: `-g`; `--system-assigned`: `--mi-system-assigned`; `--user-assigned`: `--mi-user-assigned` |
| `az aigateway identity remove [--no-wait] --name <value> --resource-group <value> [--system-assigned {false,true}] [--user-assigned <json-or-@file>]` | `--name`: `-n`, `--gateway-name`; `--resource-group`: `-g`; `--system-assigned`: `--mi-system-assigned`; `--user-assigned`: `--mi-user-assigned` |
| `az aigateway identity show --name <value> --resource-group <value>` | `--name`: `-n`, `--gateway-name`; `--resource-group`: `-g` |
| `az aigateway identity wait --name <value> --resource-group <value> [--timeout <integer>] [--interval <integer>] [--deleted] [--created] [--updated] [--exists] [--custom <value>]` | `--name`: `-n`, `--gateway-name`; `--resource-group`: `-g` |

**Bash**

```bash
az aigateway identity assign -g rg-ai -n gw-01 --system-assigned true
az aigateway identity show -g rg-ai -n gw-01
```

**PowerShell**

```powershell
az aigateway identity assign -g rg-ai -n gw-01 --system-assigned true
az aigateway identity show -g rg-ai -n gw-01
```

## `mcp`

Register MCP servers, configure their tools, and initiate backend OAuth.

| Command and options | Additional option aliases |
| --- | --- |
| `az aigateway mcp authorize [--endpoint-id <value>] --gateway-name <value> --resource-group <value> --tool-server-name <value>` | `--resource-group`: `-g` |
| `az aigateway mcp create [--gateway-name <value>] [--resource-group <value>] [--name <value>] [--description <value>] [--display-name <value>] [--endpoints <json-or-@file>] [--failure-mode {failClosed,failOpen}] [--policies <json-or-@file>] [--type {mcp}] [--allow-list <json-or-@file>] [--blocked <json-or-@file>] [--versions <json-or-@file>] [--kind {http,mcp,openApi}] [--namespace <value>] [--url <value>] [--transport {sse,streamableHttp}] [--required {false,true}] [--tools <json-or-@file>] [--mcp <json-or-@file>] [--open-api <json-or-@file>] [--credentials <json-or-@file>] [--ids <json-or-@file>]` | `--resource-group`: `-g`; `--name`: `-n`, `--tool-server-name`; `--blocked`: `--block-list` |
| `az aigateway mcp delete --gateway-name <value> --resource-group <value> --name <value> [--yes]` | `--resource-group`: `-g`; `--name`: `-n`, `--tool-server-name`; `--yes`: `-y` |
| `az aigateway mcp list [--next-token <value>] [--max-items <value>] [--gateway-name <value>] [--resource-group <value>] [--gateway-id <value>]` | `--resource-group`: `-g` |
| `az aigateway mcp show --gateway-name <value> --resource-group <value> --name <value>` | `--resource-group`: `-g`; `--name`: `-n`, `--tool-server-name` |
| `az aigateway mcp update --gateway-name <value> --resource-group <value> --name <value> [--description <value>] [--display-name <value>] [--endpoints <json-or-@file>] [--policies <json-or-@file>] [--type {mcp}] [--access-state {active,blocked}] [--replace-policies {false,true}] [--allow-list <json-or-@file>] [--blocked <json-or-@file>] [--versions <json-or-@file>]` | `--resource-group`: `-g`; `--name`: `-n`, `--tool-server-name`; `--blocked`: `--block-list` |

Use `--url` for one MCP source or `--endpoints` for a source array. Tool
filters match namespace-prefixed names such as `learn_*`. Backend OAuth
is separate from caller authentication.
See [MCP configuration](../skills/manage-ai-gateway/references/mcp.md).

**Bash**

```bash
az aigateway mcp create -g rg-ai --gateway-name gw-01 -n learn \
  --url https://learn.microsoft.com/api/mcp
```

**PowerShell**

```powershell
az aigateway mcp create -g rg-ai --gateway-name gw-01 -n learn `
  --url https://learn.microsoft.com/api/mcp
```

## `model`

Register and inspect existing backend models.

| Command and options | Additional option aliases |
| --- | --- |
| `az aigateway model create [--gateway-name <value>] [--name <value>] [--provider-name <value>] [--resource-group <value>] [--api-format {AnthropicMessages,OpenAIChatCompletions,ResponsesApi}] [--description <value>] [--display-name <value>] [--policies <json-or-@file>] [--supported-endpoints <json-or-@file>] [--deployment-config <json-or-@file>] [--foundry-resource-id <value>] [--deployment <value>] [--endpoints <json-or-@file>] [--ids <json-or-@file>]` | `--name`: `-n`, `--model-name`; `--provider-name`: `--model-provider`; `--resource-group`: `-g`; `--endpoints`: `--endpoint` |
| `az aigateway model delete --gateway-name <value> --name <value> --provider-name <value> --resource-group <value> [--yes]` | `--name`: `-n`, `--model-name`; `--provider-name`: `--model-provider`; `--resource-group`: `-g`; `--yes`: `-y` |
| `az aigateway model get --gateway-name <value> --name <value> --provider-name <value> --resource-group <value>` | `--name`: `-n`, `--model-name`; `--provider-name`: `--model-provider`; `--resource-group`: `-g` |
| `az aigateway model list [--next-token <value>] [--max-items <value>] [--gateway-name <value>] [--resource-group <value>] [--gateway-id <value>] [--model-provider <value>] [--type {Foundry,Custom}]` | `--resource-group`: `-g`; `--model-provider`: `--provider-name` |
| `az aigateway model show --gateway-name <value> --name <value> --provider-name <value> --resource-group <value>` | `--name`: `-n`, `--model-name`; `--provider-name`: `--model-provider`; `--resource-group`: `-g` |
| `az aigateway model update --gateway-name <value> --name <value> --provider-name <value> --resource-group <value> [--api-format {AnthropicMessages,OpenAIChatCompletions,ResponsesApi}] [--deployment <json-or-@file>] [--description <value>] [--display-name <value>] [--policies <json-or-@file>] [--supported-endpoints <json-or-@file>] [--replace-policies {false,true}] [--endpoints <json-or-@file>]` | `--name`: `-n`, `--model-name`; `--provider-name`: `--model-provider`; `--resource-group`: `-g`; `--endpoints`: `--endpoint` |

Register a single existing Foundry deployment with `--foundry-resource-id`
and `--deployment`. For manual registration, `--deployment-config` on
`create` accepts structured deployment metadata; `update` uses `--deployment`.
Use `--endpoint` or `--endpoints` for backend path mappings.

**Bash**

```bash
az aigateway model create -g rg-ai --gateway-name gw-01 \
  --foundry-resource-id "$FOUNDRY_ID" --deployment chat
```

**PowerShell**

```powershell
az aigateway model create -g rg-ai --gateway-name gw-01 `
  --foundry-resource-id $FoundryId --deployment chat
```

## `model-alias`

Publish callable names and control routing to registered models.

| Command and options | Additional option aliases |
| --- | --- |
| `az aigateway model-alias create [--gateway-name <value>] [--resource-group <value>] [--name <value>] [--routing-name <value>] [--backend-models <json-or-@file>] [--description <value>] [--policies <json-or-@file>] [--replace-policies {false,true}] [--selection-order <json-or-@file>] [--session-key <value>] [--auto-model-selection-objective {Balanced,Cost,Quality,,null}] [--allowed-request-overrides <json-or-@file>] [--failures <json-or-@file>] [--max-retry-attempts <integer>] [--ids <json-or-@file>]` | `--resource-group`: `-g`; `--name`: `-n`; `--backend-models`: `--backend-model`; `--auto-model-selection-objective`: `--selection-objective`; `--allowed-request-overrides`: `--request-overrides`; `--failures`: `--failure` |
| `az aigateway model-alias delete --gateway-name <value> --resource-group <value> --name <value> [--yes]` | `--resource-group`: `-g`; `--name`: `-n`; `--yes`: `-y` |
| `az aigateway model-alias list [--next-token <value>] [--max-items <value>] [--gateway-name <value>] [--resource-group <value>] [--gateway-id <value>]` | `--resource-group`: `-g` |
| `az aigateway model-alias set --gateway-name <value> --resource-group <value> --name <value> [--routing-name <value>] [--backend-models <json-or-@file>] [--description <value>] [--policies <json-or-@file>] [--replace-policies {false,true}] [--selection-order <json-or-@file>] [--session-key <value>] [--auto-model-selection-objective {Balanced,Cost,Quality,,null}] [--allowed-request-overrides <json-or-@file>] [--failures <json-or-@file>] [--max-retry-attempts <integer>]` | `--resource-group`: `-g`; `--name`: `-n`; `--backend-models`: `--backend-model`; `--auto-model-selection-objective`: `--selection-objective`; `--allowed-request-overrides`: `--request-overrides`; `--failures`: `--failure` |
| `az aigateway model-alias show --gateway-name <value> --resource-group <value> --name <value>` | `--resource-group`: `-g`; `--name`: `-n` |
| `az aigateway model-alias update --gateway-name <value> --resource-group <value> --name <value> [--routing-name <value>] [--backend-models <json-or-@file>] [--description <value>] [--policies <json-or-@file>] [--replace-policies {false,true}] [--selection-order <json-or-@file>] [--session-key <value>] [--auto-model-selection-objective {Balanced,Cost,Quality,,null}] [--allowed-request-overrides <json-or-@file>] [--failures <json-or-@file>] [--max-retry-attempts <integer>]` | `--resource-group`: `-g`; `--name`: `-n`; `--backend-models`: `--backend-model`; `--auto-model-selection-objective`: `--selection-objective`; `--allowed-request-overrides`: `--request-overrides`; `--failures`: `--failure` |

Clients send the alias's routing name, not the backend deployment name.
`set` creates or updates an alias. Replacing the backend list replaces the
whole routing pool. Lower priority is preferred; weights split traffic
within a priority tier. See [routing and failover](../skills/manage-ai-gateway/references/models-and-routing.md#alias-pool).

**Bash**

```bash
az aigateway model-alias create -g rg-ai --gateway-name gw-01 -n chat-prod \
  --routing-name chat-prod --backend-model resource-id="$MODEL_ID" priority=0 weight=100
```

**PowerShell**

```powershell
az aigateway model-alias create -g rg-ai --gateway-name gw-01 -n chat-prod `
  --routing-name chat-prod --backend-model "resource-id=$ModelId" priority=0 weight=100
```

## `model-provider`

Connect model backends and import or reconcile Foundry deployments.

| Command and options | Additional option aliases |
| --- | --- |
| `az aigateway model-provider create [--gateway-name <value>] [--name <value>] [--resource-group <value>] [--description <value>] [--display-name <value>] [--kind {Custom,Foundry,GitHub,GitHubCopilot}] [--custom <json-or-@file>] [--foundry <json-or-@file>] [--authentication <json-or-@file>] [--foundry-resource-id <value>] [--import-models {false,true}] [--ids <json-or-@file>]` | `--name`: `-n`, `--provider-name`; `--resource-group`: `-g` |
| `az aigateway model-provider delete --gateway-name <value> --name <value> --resource-group <value> [--yes]` | `--name`: `-n`, `--provider-name`; `--resource-group`: `-g`; `--yes`: `-y` |
| `az aigateway model-provider import --gateway-name <value> [--name <value>] --resource-group <value> [--foundry-resource-id <value>]` | `--name`: `-n`, `--provider-name`; `--resource-group`: `-g` |
| `az aigateway model-provider list [--next-token <value>] [--max-items <value>] [--gateway-name <value>] [--resource-group <value>] [--gateway-id <value>]` | `--resource-group`: `-g` |
| `az aigateway model-provider show --gateway-name <value> --name <value> --resource-group <value>` | `--name`: `-n`, `--provider-name`; `--resource-group`: `-g` |
| `az aigateway model-provider sync --gateway-name <value> --name <value> --resource-group <value> [--create-default-aliases {false,true}] [--dry-run {false,true}] [--yes {false,true}]` | `--name`: `-n`, `--provider-name`; `--resource-group`: `-g`; `--yes`: `-y` |
| `az aigateway model-provider update --gateway-name <value> --name <value> --resource-group <value> [--description <value>] [--display-name <value>] [--custom <json-or-@file>] [--foundry <json-or-@file>] [--authentication <json-or-@file>]` | `--name`: `-n`, `--provider-name`; `--resource-group`: `-g` |

Foundry import registers existing deployments and grants the gateway's managed
identity **Foundry User**. It doesn't create deployments. Preview
reconciliation with `sync --dry-run true` before applying changes.

**Bash**

```bash
az aigateway model-provider import -g rg-ai --gateway-name gw-01 \
  -n foundry-prod --foundry-resource-id "$FOUNDRY_ID"
```

**PowerShell**

```powershell
az aigateway model-provider import -g rg-ai --gateway-name gw-01 `
  -n foundry-prod --foundry-resource-id $FoundryId
```

## `network`

Manage public ingress and outbound subnet integration.

| Command and options | Additional option aliases |
| --- | --- |
| `az aigateway network show --name <value> --resource-group <value>` | `--name`: `-n`, `--gateway-name`; `--resource-group`: `-g` |
| `az aigateway network update [--no-wait] --name <value> --resource-group <value> [--public-network-access {Enabled,Disabled}] [--subnet <value>] [--disable-vnet {false,true}]` | `--name`: `-n`, `--gateway-name`; `--resource-group`: `-g`; `--disable-vnet`: `--disable-vnet-integration` |
| `az aigateway network wait --name <value> --resource-group <value> [--timeout <integer>] [--interval <integer>] [--deleted] [--created] [--updated] [--exists] [--custom <value>]` | `--name`: `-n`, `--gateway-name`; `--resource-group`: `-g` |

The outbound subnet ID is in `backend.subnet.id`. Disabling public ingress
doesn't create a private endpoint. See the
[networking reference](../skills/manage-ai-gateway/references/networking.md).

**Bash**

```bash
az aigateway network update -g rg-ai -n gw-01 \
  --subnet "$SUBNET_ID"
```

**PowerShell**

```powershell
az aigateway network update -g rg-ai -n gw-01 `
  --subnet $SubnetId
```

## `policy`

Configure token, cost, request-rate, and IP filter policies on the default workspace.

| Command and options | Additional option aliases |
| --- | --- |
| `az aigateway policy list [--gateway-name <value>] [--resource-group <value>] [--gateway-id <value>]` | `--resource-group`: `-g` |
| `az aigateway policy remove --gateway-name <value> --resource-group <value> [--remove-token-limit {false,true}] [--remove-cost-limit {false,true}] [--remove-rate-limit {false,true}] [--remove-ip-filter {false,true}]` | `--resource-group`: `-g` |
| `az aigateway policy set --gateway-name <value> --resource-group <value> [--token-limit <integer>] [--token-period {minute,hour,day}] [--token-counter-key <json-or-@file>] [--cost-limit <number>] [--cost-period {hour,day,week,month,year}] [--cost-counter-key <json-or-@file>] [--cost-id <value>] [--cost-overrides <json-or-@file>] [--calls-per-period <integer>] [--rate-period {second,minute,hour,day}] [--period-seconds <integer>] [--rate-counter-key <json-or-@file>] [--ip-filter-mode {allow,deny,Allow,Deny}] [--ip-addresses <json-or-@file>]` | `--resource-group`: `-g`; `--calls-per-period`: `--rate-limit`, `--count`; `--ip-filter-mode`: `--ip-filter-action`, `--action`; `--ip-addresses`: `--cidr-ranges`, `--allowed-ips` |
| `az aigateway policy set-cost-limit --gateway-name <value> --resource-group <value> [--amount <number>] [--period {hour,day,week,month,year}] [--counter-key <json-or-@file>] [--id <value>] [--overrides <json-or-@file>]` | `--resource-group`: `-g` |
| `az aigateway policy set-ip-filter --gateway-name <value> --resource-group <value> --ip-filter-mode {allow,deny,Allow,Deny} --ip-addresses <json-or-@file>` | `--resource-group`: `-g`; `--ip-filter-mode`: `--ip-filter-action`, `--action`; `--ip-addresses`: `--cidr-ranges`, `--allowed-ips` |
| `az aigateway policy set-rate-limit --gateway-name <value> --resource-group <value> [--calls-per-period <integer>] [--rate-period {second,minute,hour,day}] [--period-seconds <integer>] [--rate-counter-key <json-or-@file>]` | `--resource-group`: `-g`; `--calls-per-period`: `--rate-limit`, `--count` |
| `az aigateway policy set-token-limit --gateway-name <value> --resource-group <value> [--token-limit <integer>] [--token-period {minute,hour,day}] [--token-counter-key <json-or-@file>]` | `--resource-group`: `-g`; `--token-counter-key`: `--counter-key` |

`Identity` counts usage per caller. Cost controls use estimates and are not
billing caps. IP filters take CIDR ranges such as `192.0.2.0/24`.
Content-safety commands and options are unavailable in this release.

**Bash**

```bash
az aigateway policy set -g rg-ai --gateway-name gw-01 \
  --token-limit 10000 --token-period minute --token-counter-key Identity
```

**PowerShell**

```powershell
az aigateway policy set -g rg-ai --gateway-name gw-01 `
  --token-limit 10000 --token-period minute --token-counter-key Identity
```

### Policy replacement

Omit `--policies` to keep the saved policies.

| Command | Effect of `--policies @file` |
| --- | --- |
| `model update`, `model-alias update` | Replaces the full array. Include any policies and IDs you want to keep. `--replace-policies true` makes replacement explicit. |
| `mcp update` | A nonempty array replaces matching entries by type and ID and keeps unrelated entries. Use `--replace-policies true` to replace the full array. |

On `mcp update`, omitted settings within a matching entry are not restored.
Use `--policies '[]'` to clear all policies. Only explicitly masked secrets
can be recovered, and only for unchanged endpoint origins. Full replacement
rejects masked placeholders. See [policy settings](../skills/manage-ai-gateway/references/policies.md).

## `telemetry-exporter`

Manage telemetry destinations and export settings.

| Command and options | Additional option aliases |
| --- | --- |
| `az aigateway telemetry-exporter create [--gateway-name <value>] [--resource-group <value>] [--name <value>] --kind {OpenTelemetry,ApplicationInsights} [--application-insights <json-or-@file>] [--open-telemetry <json-or-@file>] [--telemetry <json-or-@file>] [--payload-capture {false,true}] [--ids <json-or-@file>]` | `--resource-group`: `-g`; `--name`: `-n`, `--telemetry-exporter-name` |
| `az aigateway telemetry-exporter delete --gateway-name <value> --resource-group <value> --name <value> [--yes]` | `--resource-group`: `-g`; `--name`: `-n`, `--telemetry-exporter-name`; `--yes`: `-y` |
| `az aigateway telemetry-exporter list [--next-token <value>] [--max-items <value>] [--gateway-name <value>] [--resource-group <value>] [--gateway-id <value>]` | `--resource-group`: `-g` |
| `az aigateway telemetry-exporter show --gateway-name <value> --resource-group <value> --name <value>` | `--resource-group`: `-g`; `--name`: `-n`, `--telemetry-exporter-name` |
| `az aigateway telemetry-exporter update --gateway-name <value> --resource-group <value> --name <value> [--kind {OpenTelemetry,ApplicationInsights}] [--application-insights <json-or-@file>] [--open-telemetry <json-or-@file>] [--telemetry <json-or-@file>] [--payload-capture {false,true}]` | `--resource-group`: `-g`; `--name`: `-n`, `--telemetry-exporter-name` |

Updates keep an omitted endpoint; `null` clears it. An exporter keeps its
original kind. Review output for sensitive data before sharing it.

**Bash**

```bash
az aigateway telemetry-exporter show -g rg-ai \
  --gateway-name gw-01 -n app-insights
```

**PowerShell**

```powershell
az aigateway telemetry-exporter show -g rg-ai `
  --gateway-name gw-01 -n app-insights
```

## `mcp source`

Add, inspect, or remove individual sources on an MCP server.

| Command and options | Additional option aliases |
| --- | --- |
| `az aigateway mcp source add --gateway-name <value> --resource-group <value> --name <value> --kind {http,mcp,openApi} --namespace <value> [--url <value>] [--transport {sse,streamableHttp}] [--required {false,true}] [--tools <json-or-@file>] [--mcp <json-or-@file>] [--open-api <json-or-@file>] [--credentials <json-or-@file>]` | `--resource-group`: `-g`; `--name`: `-n`, `--tool-server-name` |
| `az aigateway mcp source list --gateway-name <value> --resource-group <value> --name <value>` | `--resource-group`: `-g`; `--name`: `-n`, `--tool-server-name` |
| `az aigateway mcp source remove --gateway-name <value> --resource-group <value> --name <value> --namespace <value>` | `--resource-group`: `-g`; `--name`: `-n`, `--tool-server-name` |

**Bash**

```bash
az aigateway mcp source list -g rg-ai \
  --gateway-name gw-01 -n learn
```

**PowerShell**

```powershell
az aigateway mcp source list -g rg-ai `
  --gateway-name gw-01 -n learn
```

## `model policy`

Configure token and cost limits on a single model registration.

| Command and options | Additional option aliases |
| --- | --- |
| `az aigateway model policy list [--gateway-name <value>] --name <value> --provider-name <value> [--resource-group <value>] [--gateway-id <value>]` | `--name`: `-n`, `--model-name`; `--provider-name`: `--model-provider`; `--resource-group`: `-g` |
| `az aigateway model policy remove --gateway-name <value> --name <value> --provider-name <value> --resource-group <value> [--remove-token-limit {false,true}] [--remove-cost-limit {false,true}]` | `--name`: `-n`, `--model-name`; `--provider-name`: `--model-provider`; `--resource-group`: `-g` |
| `az aigateway model policy set --gateway-name <value> --name <value> --provider-name <value> --resource-group <value> [--token-limit <integer>] [--token-period {minute,hour,day}] [--token-counter-key <json-or-@file>] [--cost-limit <number>] [--cost-period {hour,day,week,month,year}] [--cost-counter-key <json-or-@file>] [--cost-id <value>] [--cost-overrides <json-or-@file>]` | `--name`: `-n`, `--model-name`; `--provider-name`: `--model-provider`; `--resource-group`: `-g` |
| `az aigateway model policy set-cost-limit --gateway-name <value> --name <value> --provider-name <value> --resource-group <value> [--amount <number>] [--period {hour,day,week,month,year}] [--counter-key <json-or-@file>] [--id <value>] [--overrides <json-or-@file>]` | `--name`: `-n`, `--model-name`; `--provider-name`: `--model-provider`; `--resource-group`: `-g` |
| `az aigateway model policy set-token-limit --gateway-name <value> --name <value> --provider-name <value> --resource-group <value> [--token-limit <integer>] [--token-period {minute,hour,day}] [--token-counter-key <json-or-@file>]` | `--name`: `-n`, `--model-name`; `--provider-name`: `--model-provider`; `--resource-group`: `-g`; `--token-counter-key`: `--counter-key` |

**Bash**

```bash
az aigateway model policy set-token-limit -g rg-ai --gateway-name gw-01 \
  --provider-name foundry-prod -n chat --token-limit 5000 --token-period minute
```

**PowerShell**

```powershell
az aigateway model policy set-token-limit -g rg-ai --gateway-name gw-01 `
  --provider-name foundry-prod -n chat --token-limit 5000 --token-period minute
```

## `network private-endpoint-connection`

Manage the gateway side of an existing private endpoint connection.

| Command and options | Additional option aliases |
| --- | --- |
| `az aigateway network private-endpoint-connection approve [--no-wait] --name <value> [--gateway-name <value>] [--resource-group <value>] [--description <value>] [--gateway-id <value>]` | `--name`: `-n`, `--connection-name`; `--resource-group`: `-g` |
| `az aigateway network private-endpoint-connection delete [--no-wait] --name <value> [--gateway-name <value>] [--resource-group <value>] [--gateway-id <value>] [--yes]` | `--name`: `-n`, `--connection-name`; `--resource-group`: `-g`; `--yes`: `-y` |
| `az aigateway network private-endpoint-connection list [--next-token <value>] [--max-items <value>] [--gateway-name <value>] [--resource-group <value>] [--gateway-id <value>]` | `--resource-group`: `-g` |
| `az aigateway network private-endpoint-connection reject [--no-wait] --name <value> [--gateway-name <value>] [--resource-group <value>] [--description <value>] [--gateway-id <value>]` | `--name`: `-n`, `--connection-name`; `--resource-group`: `-g` |
| `az aigateway network private-endpoint-connection show --name <value> [--gateway-name <value>] [--resource-group <value>] [--gateway-id <value>]` | `--name`: `-n`, `--connection-name`; `--resource-group`: `-g` |
| `az aigateway network private-endpoint-connection wait --name <value> [--gateway-name <value>] [--resource-group <value>] [--gateway-id <value>] [--timeout <integer>] [--interval <integer>] [--deleted] [--created] [--updated] [--exists] [--custom <value>]` | `--name`: `-n`, `--connection-name`; `--resource-group`: `-g` |

This doesn't manage the backing private endpoint or DNS. List connections
to get the gateway-side name before approving or rejecting one.

**Bash**

```bash
az aigateway network private-endpoint-connection list -g rg-ai \
  --gateway-name gw-01
```

**PowerShell**

```powershell
az aigateway network private-endpoint-connection list -g rg-ai `
  --gateway-name gw-01
```

## `network private-link-resource`

Look up private link group IDs and required DNS zones.

| Command and options | Additional option aliases |
| --- | --- |
| `az aigateway network private-link-resource list [--next-token <value>] [--max-items <value>] [--gateway-id <value>] [--gateway-name <value>] [--resource-group <value>]` | `--resource-group`: `-g` |

**Bash**

```bash
az aigateway network private-link-resource list -g rg-ai \
  --gateway-name gw-01
```

**PowerShell**

```powershell
az aigateway network private-link-resource list -g rg-ai `
  --gateway-name gw-01
```

## Deprecated aliases

These aliases remain callable for compatibility. They are not counted as
public commands; use the replacements in new scripts.

| Alias | Replacement |
| --- | --- |
| `az aigateway api-key regenerate-primary-key` | `az aigateway api-key regenerate --key-type primary` |
| `az aigateway api-key regenerate-secondary-key` | `az aigateway api-key regenerate --key-type secondary` |
| `az aigateway mcp oauth` | `az aigateway mcp authorize` |
| `az aigateway mcp oauth get-login-link` | `az aigateway mcp authorize` |
