# Azure AI Gateway CLI

The `az aigateway` Azure CLI extension is in **public preview**. This guide
covers **1.0.0b37**. See [GitHub releases](https://github.com/Azure/aigateway/releases)
for versioned notes and downloads, and the [command reference](command-reference.md)
for commands and options.

## Prerequisites

- [Azure CLI](https://learn.microsoft.com/cli/azure/install-azure-cli) 2.75.0
  or later. Sign in with `az login` and select the subscription you want to use.
- Permission to create a resource group and gateway, assign roles on gateway
  assets, and grant the gateway identity access to a Microsoft Foundry account.
- A Microsoft Foundry account with a deployed chat completions model.
- [jq](https://jqlang.org/download/) for Bash, or PowerShell 7 or later.

## 1. Install the CLI extension

The installers verify the extension before installing it. `az aig` is shorthand
for `az aigateway`.

### Bash

```bash
curl -fsSL https://aka.ms/aigateway-cli-install | bash
az aig version && az aig --help
```

### PowerShell

```powershell
irm https://aka.ms/aigateway-cli-install-ps | iex
az aig version; az aig --help
```

## 2. Create a gateway

Create a resource group and gateway. Set CLI defaults so the remaining
commands use that gateway without repeating its resource group and name.

### Bash

```bash
RG="rg-aigateway-quickstart"
LOCATION="eastus2"
GATEWAY="aigw-quickstart-$RANDOM"

az group create --name "$RG" --location "$LOCATION"
az aigateway create --resource-group "$RG" --name "$GATEWAY" --location "$LOCATION"
az configure --defaults group="$RG" aigateway="$GATEWAY"
```

### PowerShell

```powershell
$RG = "rg-aigateway-quickstart"
$Location = "eastus2"
$Gateway = "aigw-quickstart-$(Get-Random -Maximum 99999)"

az group create --name $RG --location $Location
az aigateway create --resource-group $RG --name $Gateway --location $Location
az configure --defaults group="$RG" aigateway="$Gateway"
```

## 3. Publish models and an MCP server

Replace `<foundry-account-name>` with an account from the list. Import its
deployments, publish their default aliases, and register the Microsoft Learn
MCP server. Import grants the gateway's managed identity **Foundry User** on
the Foundry account.

### Bash

```bash
az resource list --resource-group= --resource-type Microsoft.CognitiveServices/accounts \
  --query "[?kind=='AIServices'].{Name:name, ResourceGroup:resourceGroup, Location:location}" -o table

FOUNDRY_ACCOUNT="<foundry-account-name>"
FOUNDRY_RESOURCE_ID="$(az resource list --resource-group= \
  --resource-type Microsoft.CognitiveServices/accounts \
  --name "$FOUNDRY_ACCOUNT" --query "[0].id" -o tsv)"

az aigateway model-provider import \
  --name foundry-prod \
  --foundry-resource-id "$FOUNDRY_RESOURCE_ID"
az aigateway model list --provider-name foundry-prod -o json | az aigateway model-alias create

az aigateway mcp create \
  --name learn \
  --url https://learn.microsoft.com/api/mcp
```

### PowerShell

```powershell
az resource list --resource-group= --resource-type Microsoft.CognitiveServices/accounts `
  --query "[?kind=='AIServices'].{Name:name, ResourceGroup:resourceGroup, Location:location}" -o table

$FoundryAccount = "<foundry-account-name>"
$FoundryResourceId = az resource list --resource-group= `
  --resource-type Microsoft.CognitiveServices/accounts `
  --name $FoundryAccount --query "[0].id" -o tsv

az aigateway model-provider import `
  --name foundry-prod `
  --foundry-resource-id $FoundryResourceId
az aigateway model list --provider-name foundry-prod -o json | az aigateway model-alias create

az aigateway mcp create `
  --name learn `
  --url https://learn.microsoft.com/api/mcp
```

## 4. Call the gateway

Management permissions don't let you call models or tools. Grant the signed-in
user **AI Gateway Models User** on the first alias that supports chat completions.
Then get a Microsoft Entra token and call that alias through the gateway.

### Bash (cURL)

```bash
set -euo pipefail
GATEWAY_ID="$(az aigateway show --query id -o tsv)"
GATEWAY_HOST="$(az aigateway show --query properties.frontend.defaultHostname -o tsv)"
test -n "$GATEWAY_ID" && test -n "$GATEWAY_HOST" || { echo "The gateway isn't ready." >&2; exit 1; }
AI_GATEWAY_URL="https://$GATEWAY_HOST"
ALIAS="$(az aigateway model-alias list --query "[?not_null(properties.supportedEndpoints) && contains(properties.supportedEndpoints, '/openai/v1/chat/completions')] | [0].{id:id, aliasName:properties.aliasName}" -o json)"
if ! ALIAS_ID="$(printf '%s' "$ALIAS" | jq -er '.id // empty')" ||
   ! MODEL="$(printf '%s' "$ALIAS" | jq -er '.aliasName // empty')" ||
   [ -z "$ALIAS_ID" ] || [ -z "$MODEL" ]; then
  echo "No chat completions model alias was found." >&2
  exit 1
fi
USER_OBJECT_ID="$(az ad signed-in-user show --query id -o tsv)"
test -n "$USER_OBJECT_ID" || { echo "No signed-in user was found." >&2; exit 1; }

az role assignment create \
  --assignee-object-id "$USER_OBJECT_ID" \
  --assignee-principal-type User \
  --role a6b68e3d-a1f0-4c60-8678-237c050cf4ea \
  --scope "$ALIAS_ID" -o none
AI_GATEWAY_TOKEN="$(az account get-access-token \
  --scope https://ai.gateway.azure.com/Data.All --query accessToken -o tsv)"
test -n "$AI_GATEWAY_TOKEN" || { echo "No gateway token was returned." >&2; exit 1; }

curl --fail-with-body --silent --show-error "${AI_GATEWAY_URL%/}/default/models/openai/v1/chat/completions" \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer $AI_GATEWAY_TOKEN" \
  -d '{"model":"'"$MODEL"'","messages":[{"role":"user","content":"Write a one-sentence status update."}]}' \
  | jq -er '.choices[0].message.content'
```

### PowerShell 7+

```powershell
$GatewayId = az aigateway show --query id -o tsv
if ($LASTEXITCODE -ne 0 -or [string]::IsNullOrWhiteSpace($GatewayId)) {
  throw "No gateway resource ID was returned."
}
$GatewayHost = az aigateway show --query properties.frontend.defaultHostname -o tsv
if ($LASTEXITCODE -ne 0 -or [string]::IsNullOrWhiteSpace($GatewayHost)) {
  throw "The gateway isn't ready."
}
$GatewayUrl = "https://$GatewayHost"
$Alias = az aigateway model-alias list --query "[?not_null(properties.supportedEndpoints) && contains(properties.supportedEndpoints, '/openai/v1/chat/completions')] | [0].{id:id, aliasName:properties.aliasName}" -o json | ConvertFrom-Json
if ($LASTEXITCODE -ne 0 -or -not $Alias.id -or -not $Alias.aliasName) {
  throw "No chat completions model alias was found."
}
$Model = $Alias.aliasName
$UserObjectId = az ad signed-in-user show --query id -o tsv
if ($LASTEXITCODE -ne 0 -or [string]::IsNullOrWhiteSpace($UserObjectId)) {
  throw "No signed-in user was found."
}
az role assignment create `
  --assignee-object-id $UserObjectId `
  --assignee-principal-type User `
  --role a6b68e3d-a1f0-4c60-8678-237c050cf4ea `
  --scope $Alias.id -o none
if ($LASTEXITCODE -ne 0) {
  throw "Runtime role assignment failed."
}
$GatewayToken = az account get-access-token `
  --scope https://ai.gateway.azure.com/Data.All --query accessToken -o tsv
if ($LASTEXITCODE -ne 0 -or [string]::IsNullOrWhiteSpace($GatewayToken)) {
  throw "No gateway token was returned."
}

$headers = @{ "Authorization" = "Bearer $GatewayToken" }
$body = @{
  model = $Model
  messages = @(@{ role = "user"; content = "Write a one-sentence status update." })
} | ConvertTo-Json -Depth 4

(Invoke-RestMethod `
  -Method Post `
  -Uri "$GatewayUrl/default/models/openai/v1/chat/completions" `
  -Headers $headers `
  -ContentType "application/json" `
  -Body $body).choices[0].message.content
```

The response should be a one-sentence reply. For `401`, get a fresh token in
the right tenant. For `403`, check the alias role and allow time for a new grant
to propagate. If the backend denies access, check the gateway's Foundry role.

## 5. Set a token rate limit

Set a limit of 10,000 tokens per minute per identity for models in the default
workspace, then list the saved policies.

### Bash

```bash
az aigateway policy set \
  --token-limit 10000 \
  --token-period minute \
  --token-counter-key Identity
az aigateway policy list -o json
```

### PowerShell

```powershell
az aigateway policy set `
  --token-limit 10000 `
  --token-period minute `
  --token-counter-key Identity
az aigateway policy list -o json
```

## 6. Grant access to apps and tools

Grant the signed-in user **AI Gateway Tools User** on the `learn` MCP server.
An MCP client sends the same gateway token as a Bearer token.

### Bash

```bash
az role assignment create \
  --assignee-object-id "$USER_OBJECT_ID" \
  --assignee-principal-type User \
  --role dce03f8d-857f-4e40-a90d-67770fa6ecd2 \
  --scope "$GATEWAY_ID/workspaces/default/toolServers/learn" -o none
```

### PowerShell

```powershell
az role assignment create `
  --assignee-object-id $UserObjectId `
  --assignee-principal-type User `
  --role dce03f8d-857f-4e40-a90d-67770fa6ecd2 `
  --scope "$GatewayId/workspaces/default/toolServers/learn" -o none
if ($LASTEXITCODE -ne 0) {
  throw "Runtime role assignment failed."
}
```

For an app, assign the same roles to its service principal or managed
identity: **AI Gateway Models User** on each alias it calls and **AI Gateway
Tools User** on each MCP server it uses. See the
[runtime authentication examples](command-reference.md#runtime-access-with-microsoft-entra-id),
[caller identity reference](../skills/manage-ai-gateway/references/keys-and-identities.md)
and [MCP client reference](../skills/use-ai-gateway/references/mcp.md).

## Clean up

Delete the quickstart gateway and clear the CLI defaults. This doesn't delete
the Foundry account or its deployments. If you keep the gateway, remove only
the test role assignments you created. Clear the shell token either way.

### Bash

```bash
az aigateway delete --resource-group "$RG" --name "$GATEWAY"
az configure --defaults group= aigateway=
unset AI_GATEWAY_TOKEN
```

### PowerShell

```powershell
az aigateway delete --resource-group $RG --name $Gateway
az configure --defaults group= aigateway=
$GatewayToken = $null
```

To remove the local extension, run `az extension remove --name aigateway`.

## Next steps

See the [Azure AI Gateway docs](https://aka.ms/aigateway/docs) for more deployment
and configuration options, or use the [coding-agent plugin](../README.md#coding-agent-plugin)
to connect an application.
