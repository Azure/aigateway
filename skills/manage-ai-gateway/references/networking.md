# Gateway networking and private connections

Subnet requirements and private endpoint connection subcommands for `az aigateway network`.

## Outbound VNet subnet requirements

- Same subscription and region as the gateway.
- Dedicated subnet `/27` or larger (`/24` recommended), delegated to `Microsoft.App/environments`.
- Outbound TCP 443 allowed to `Storage` and `AzureKeyVault`; do not place private endpoints inside the delegated subnet.
- `network show` returns `properties.backend.subnet.id` under `virtualNetworkConfiguration.subnetResourceId`.
- If `--no-wait` is passed to `network update`, poll with `az aigateway network wait --ids "$GATEWAY_ID" --subscription "$SUB" --updated --timeout 600 --interval 15`.

## Gateway-side private endpoint connections

Private endpoints is in preview and it requires to request access to this feature. To request access, see [Request access to private endpoints](https://aka.ms/aigateway/privateEndpoints).

For a private-only gateway, create it with `--public-network-access Disabled` (or set it later with `network update`) so public inbound traffic is closed before any private endpoint is approved. Before creating the backing `Microsoft.Network/privateEndpoints` resource (outside this skill), read the group ID and required private DNS zones:

```bash
az aigateway network private-link-resource list --subscription "$SUB" -g "$RG" --gateway-name "$GW" -o table
```

The commands below target `$GATEWAY_ID/privateEndpointConnections/<connection-name>` (not the backing private endpoint). `-n` accepts the service-side connection name, the backing private endpoint name, or the full private endpoint ARM ID (a connection name wins over an endpoint name; use the full ID to avoid ambiguity). Callers with only workspace-scoped roles can replace `-g`/`--gateway-name` with `--gateway-id "$GATEWAY_ID"`.

```bash
az aigateway network private-endpoint-connection show --subscription "$SUB" -g "$RG" --gateway-name "$GW" -n "$PEC_NAME" -o json
az aigateway network private-endpoint-connection approve --subscription "$SUB" -g "$RG" --gateway-name "$GW" -n "$PEC_NAME" --description "$REASON"
az aigateway network private-endpoint-connection reject --subscription "$SUB" -g "$RG" --gateway-name "$GW" -n "$PEC_NAME" --description "$REASON"
az aigateway network private-endpoint-connection delete --subscription "$SUB" -g "$RG" --gateway-name "$GW" -n "$PEC_NAME" --yes
az aigateway network private-endpoint-connection wait --subscription "$SUB" -g "$RG" --gateway-name "$GW" -n "$PEC_NAME" --updated --timeout 600 --interval 15
```


