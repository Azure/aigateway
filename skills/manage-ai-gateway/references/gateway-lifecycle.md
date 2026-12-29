# Gateway lifecycle

Supplementary details for `az aigateway` root operations (`create`, `show`, `list`, `update`, `delete`, `wait`).

## CLI setup

Ask for approval before installing or upgrading the official `aigateway`
extension. Use the [official installers](../../../cli/README.md#1-install-the-cli-extension)
and keep the CLI version stable during an approved change. Do not substitute
legacy `az ai-gateway`, a source build, or locally patched modules.

## Command availability

Use the [CLI command reference](../../../cli/command-reference.md) for the
published surface. Do not assume that ARM paths have matching CLI commands
or that every command accepts `--ids`. The CLI selects the default workspace;
do not pass `--workspace-name`.

- Do not invent `az aigateway migration collect-source`, `validate`, `apply`,
  or `report`. Use the dedicated migration skill for migration workflows.
- No `telemetry-exporter wait` is available. Use bounded read-back.
- No `model-alias create --overwrite` is available. Use `update` for a known
  alias; use `set` only when create-or-update is intentional.
- Use `mcp create` for server registration and `mcp source` for individual
  sources. Do not assume availability of `mcp import` or `mcp test`.

## Resource changes and verification

Use an existing resource group. Never delete a shared resource group. Before
deleting a gateway, identify its consumers and confirm the deletion with the user.

A management read confirms configuration, not a model or tool invocation.
Get separate approval for runtime tests, especially for tools with side effects.
Do not bypass the gateway or switch caller identities to hide a failed test.
For paged inventories, follow continuation tokens before reporting completeness.

## Async waits (`--no-wait`)

When `--no-wait` is passed to `create`, `update`, or `delete`, poll the same gateway:

```bash
az aigateway wait -g "$RG" -n "$GW" --subscription "$SUB" --created --timeout 1800 --interval 20
az aigateway wait -g "$RG" -n "$GW" --subscription "$SUB" --updated --timeout 1800 --interval 20
az aigateway wait -g "$RG" -n "$GW" --subscription "$SUB" --deleted --timeout 1800 --interval 20
```

- `wait --created` / `--updated` completes when `properties.provisioningState` reaches `Active` or `Succeeded`.
