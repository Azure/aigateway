# Azure AI Gateway CLI

Use `az aigateway` (or the `az aig` shorthand) to create gateways and manage
model aliases, providers, MCP servers, policies, identities, networking, and
client keys.
The CLI is in **public preview**. This guide and the
[searchable command reference](command-reference.md) cover release **1.0.0b34**.
The CLI implementation is distributed as a released Azure CLI extension,
not built from this plugin checkout.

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
The PowerShell installer supports Windows PowerShell 5.1 and PowerShell 7.
It follows GitHub's release redirects only over HTTPS, verifies the pinned
wheel before running Azure CLI, and checks command exit codes separately
from stderr. Preview warnings remain visible but do not mean installation
failed when Azure CLI exits with code zero.
If the asset digest and release notes disagree, do not install until the
release owner resolves the mismatch.
The following examples install the reviewed `1.0.0b34` release. If a newer
release is available, use its wheel URL and its own published digest instead;
do not reuse this checksum for another version.
An agent must obtain approval before installing or upgrading a tool.

**Bash**

```bash
WHEEL="aigateway-1.0.0b34-py3-none-any.whl"
curl -fL --output "$WHEEL" \
  "https://github.com/Azure/aigateway/releases/download/cli-v1.0.0b34/$WHEEL" || exit 1
printf '%s  %s\n' \
  'f4f1c509ccf0e8c5f135604f318bc60077eb14b4cef9036456f266874b9c5c86' "$WHEEL" \
  | sha256sum --check || exit 1
az extension add --source "$WHEEL" --upgrade
```

On macOS without `sha256sum`, use `shasum -a 256 --check` instead.

**PowerShell**

```powershell
$wheel = "aigateway-1.0.0b34-py3-none-any.whl"
Invoke-WebRequest -Uri "https://github.com/Azure/aigateway/releases/download/cli-v1.0.0b34/$wheel" `
  -OutFile $wheel -ErrorAction Stop
$expected = "f4f1c509ccf0e8c5f135604f318bc60077eb14b4cef9036456f266874b9c5c86"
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
`1.0.0b34`, and default API `2026-11-01` (with 1-line fallback to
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

Check the returned type is `Microsoft.ApiManagement/aigateways` and
provisioning has succeeded before adding assets. This is not a legacy
API Management `service` resource.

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

### 4. Connect an application

Prefer inbound **Microsoft Entra ID** with a gateway data-plane role for the
caller. Gateway managed identity authenticates the separate **outbound**
connection to models/tools; attaching it does not authorize the caller.
Optional gateway API keys grant broad runtime access and need protected
storage and staged rotation.
See [caller authentication and outbound identity](../skills/manage-ai-gateway/references/keys-and-identities.md).

Use the [coding-agent plugin](../README.md#coding-agent-plugin) to discover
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

## Installer validation

Run `python3 -m unittest discover -s cli/tests -v` from the repository root
with Bash and PowerShell 7 (`pwsh`) on PATH. The suite checks both installers,
including a live public PowerShell download and SHA-256 verification.
It also models Windows PowerShell 5.1's redirect error and redirected native
stderr records on PowerShell 7. These compatibility tests do not replace
running the installer on Windows PowerShell 5.1.

Set `CLI_TEST_REAL_AZ=1` to also test clean installation, upgrade, and
same-version replacement with the real Azure CLI in temporary, isolated
configuration and extension directories. No Azure login is required.
`CLI_TEST_WHEEL` and `CLI_TEST_OLD_WHEEL` can point to local copies of the
pinned wheel and the older upgrade-test wheel; their checksums are still
verified.
