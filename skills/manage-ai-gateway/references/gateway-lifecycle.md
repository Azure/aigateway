# Gateway lifecycle

Supplementary details for `az aigateway` root operations (`create`, `show`, `list`, `update`, `delete`, `wait`).

## CLI setup

Ask for approval before installing or upgrading the official `aigateway`
extension. Use the [official installers](../../../cli/README.md#1-install-the-cli-extension)
and keep the CLI version stable during an approved change. Do not substitute
legacy `az ai-gateway`, a source build, or locally patched modules.

## Resource changes and verification

Use an existing resource group. Never delete a shared resource group. Before
deleting a gateway, identify its consumers and confirm the deletion with the user.

A management read confirms configuration, not a model or tool invocation.
Get separate approval for runtime tests, especially for tools with side effects.

## Async waits (`--no-wait`)

When `--no-wait` is passed to `create`, `update`, or `delete`, poll the exact resource ID:

```bash
az aigateway wait --ids "$GATEWAY_ID" --subscription "$SUB" --created --timeout 1800 --interval 20
az aigateway wait --ids "$GATEWAY_ID" --subscription "$SUB" --updated --timeout 1800 --interval 20
az aigateway wait --ids "$GATEWAY_ID" --subscription "$SUB" --deleted --timeout 1800 --interval 20
```

- `wait --created` / `--updated` completes when `properties.provisioningState` reaches `Active` or `Succeeded`.
