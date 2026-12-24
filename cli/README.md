# Azure AI Gateway CLI

Use `az aigateway` (or the `az aig` shorthand) to create gateways and manage
model aliases, providers, MCP servers, policies, identities, networking, and
client keys.
The CLI is in **public preview**. This guide and the
[searchable command reference](command-reference.md) cover release **1.0.0b37**.
The CLI implementation is distributed as a released Azure CLI extension,
not built from this plugin checkout.

## What's changed in 1.0.0b37

**Breaking change:** `az aigateway create` and `az aigateway update` now
accept `--sku Standard`, not `--sku Consumption`. Replace the old explicit
value in scripts. Omitting `--sku` uses Standard on create and preserves the
current SKU on update. SKU, public network access, and MCP access-state
values are accepted case-insensitively and sent in the service's required form.

Foundry imports wait for gateway identity updates to finish before assigning
roles or creating providers and models. Synchronous responses do not wait
unnecessarily, and completed operations no longer require the optional
provisioning state. Provider authentication updates can clear a saved
managed-identity client ID with `clientId: null` or a complete resource-only
identity; client-ID-only updates keep the saved or default token audience.

This release also corrects policy replacement and alias routing resets,
private endpoint approval waits and descriptions, network output, and
telemetry exporter updates. See the [command reference](command-reference.md)
for the affected options and output fields.

## Install

Install [Azure CLI](https://learn.microsoft.com/cli/azure/install-azure-cli)
**2.75.0 or later** first. Then open the
[CLI releases list](https://github.com/Azure/aigateway/releases) and choose
the newest published `cli-v...` release, including previews. GitHub's
`releases/latest` endpoint can omit previews.

Download that release's `aigateway-<version>-py3-none-any.whl` asset and
compare its SHA-256 with the asset's published digest **before installing**, or
use the pinned installer scripts ([`install.sh`](install.sh) /
[`install.ps1`](install.ps1), also published at
`https://aka.ms/aigateway-cli-install` and
`https://aka.ms/aigateway-cli-install-ps`) which verify the SHA-256 digest
automatically before installing.
Both installers enforce HTTPS wheel URLs without embedded credentials before
and after redirects. The PowerShell installer supports Windows PowerShell 5.1
and PowerShell 7, verifies the pinned wheel before running Azure CLI, and
checks command exit codes separately from stderr. Preview warnings remain
visible but do not mean installation failed when Azure CLI exits with code
zero.
If the asset digest and release notes disagree, do not install until the
release owner resolves the mismatch.
The following examples install the reviewed `1.0.0b37` release. If a newer
release is available, use its wheel URL and its own published digest instead;
do not reuse this checksum for another version.
An agent must obtain approval before installing or upgrading a tool.

**Bash**

```bash
WHEEL="aigateway-1.0.0b37-py3-none-any.whl"
curl -fL --output "$WHEEL" \
  "https://github.com/Azure/aigateway/releases/download/cli-v1.0.0b37/$WHEEL" || exit 1
printf '%s  %s\n' \
  '0f368d6fd955d3de36d208af28d6fa3272177c0cfb5b30404f85d58b0e50607a' "$WHEEL" \
  | sha256sum --check || exit 1
az extension add --source "$WHEEL" --upgrade
```

On macOS without `sha256sum`, use `shasum -a 256 --check` instead.

**PowerShell**

```powershell
$wheel = "aigateway-1.0.0b37-py3-none-any.whl"
Invoke-WebRequest -Uri "https://github.com/Azure/aigateway/releases/download/cli-v1.0.0b37/$wheel" `
  -OutFile $wheel -ErrorAction Stop
$expected = "0f368d6fd955d3de36d208af28d6fa3272177c0cfb5b30404f85d58b0e50607a"
if ((Get-FileHash $wheel -Algorithm SHA256).Hash -ne $expected) {
  throw "CLI wheel checksum mismatch; do not install."
}
az extension add --source $wheel --upgrade
if ($LASTEXITCODE -ne 0) { throw "CLI extension installation failed." }
```

Verify the installation without signing in to Azure:

```bash
az aigateway version
az aig version
az aigateway --help
```

For this release, `version` reports extension `aigateway`, version
`1.0.0b37`, and default API `2026-11-01` (with 1-line fallback to
`2025-09-01-preview` via `AZURE_AIGATEWAY_API_VERSION=2025-09-01-preview`,
`az config set aigateway.api_version=2025-09-01-preview`, or
`--api-version 2025-09-01-preview`). Do not substitute legacy
`az ai-gateway`, a source build, or locally patched installed modules.

## Quickstart

### 1. Create a gateway in an existing resource group

You need preview access, a supported region, and permission to create the
gateway in the selected subscription/resource group. Ask the subscription
owner to prepare provider registration and other prerequisites.
Connected services and model calls may incur charges.

These examples use Bash. Replace the placeholders and stop on any error.
Keep the explicit subscription when copying commands.

```bash
az login
SUBSCRIPTION="<subscription-id>"
RG="<existing-resource-group>"
GATEWAY="<globally-unique-gateway-name>"
LOCATION="<supported-region>"

az aigateway create --subscription "$SUBSCRIPTION" \
  -g "$RG" -n "$GATEWAY" --location "$LOCATION"
az aigateway show --subscription "$SUBSCRIPTION" \
  -g "$RG" -n "$GATEWAY" -o json
```

Pass `--sku Standard` to set the gateway SKU explicitly, or
`--public-network-access Disabled` to block public inbound access from
creation and serve traffic only over approved private endpoints. Check the
returned type is `Microsoft.ApiManagement/aigateways` and provisioning has
succeeded before adding assets. This is not a legacy API Management `service`
resource.

### 2. Register a public MCP server

The [Microsoft Learn MCP server](https://learn.microsoft.com/training/support/mcp)
needs no backend credential. Register a single public MCP endpoint directly
with `--url` (or pass `--endpoints @endpoints.json` for multiple sources):

```bash
az aigateway mcp create --subscription "$SUBSCRIPTION" \
  -g "$RG" --gateway-name "$GATEWAY" -n learn \
  --url https://learn.microsoft.com/api/mcp
az aigateway mcp show --subscription "$SUBSCRIPTION" \
  -g "$RG" --gateway-name "$GATEWAY" -n learn -o json
```

Here `--name` identifies the MCP registration; `--gateway-name` identifies
its parent. Registration does not deploy the backend or test a tool call.

### 3. Publish models through aliases

For model traffic, use an existing backend deployment and prepare its access
grants. Register the provider, register the selected model, then create an
alias pointing to that registration. **Clients call the alias name, not the
backend deployment name.** A model registration without an alias is not a
published model route.

Follow the [provider, model, and alias examples](command-reference.md#models-and-aliases).
Those low-level paths keep external role grants separate. The convenience
`model-provider import --foundry-resource-id` path instead imports every
deployment and enables gateway identity/grants **Foundry User** on the
account; use it only when that broader change is intended and authorized.
The import waits for identity updates to complete before proceeding.

### 4. Connect an application

Authenticate runtime callers with **Microsoft Entra ID** and assign
asset-scoped **AI Gateway Models User** or **AI Gateway Tools User** roles to
the calling identity. Gateway managed identity authenticates the separate
**outbound** connection to models and tools; attaching it does not authorize
inbound callers. When a client workload cannot use Microsoft Entra ID, see
[Authentication and keys](command-reference.md#authentication-and-keys) and
[caller authentication and outbound identity](../skills/manage-ai-gateway/references/keys-and-identities.md).

Find the [gateway runtime URL](command-reference.md#output-and-verification),
then use the [coding-agent plugin](../README.md#coding-agent-plugin) to discover
the published aliases or MCP endpoints and integrate the intended protocol.
A successful management read is not a model or tool invocation test.
Authorize any runtime test separately, especially for tools with side effects.

## Next steps

Use [the reference](command-reference.md) to find commands and configuration
examples; use task-specific `--help` to check the installed version's options.
Keep the CLI version stable during an approved change.

## Removal

`az extension remove --name aigateway` removes the local extension only.
To delete a gateway, inspect its consumers first and use
`az aigateway delete --subscription "$SUBSCRIPTION" -g "$RG" -n "$GATEWAY"`
only after confirming the deletion. Do not delete the shared resource group.
Gateway registration removal does not delete external model deployments,
tool backends, or their role assignments.
