#!/usr/bin/env bash
# Regenerates the single value of a named AI Gateway runtime API key, reads the new value, and
# optionally stores it in Azure Key Vault. Only the last four characters of the key are printed.
#
# A gateway Owner must enable key-based access first. Regeneration invalidates the old value.
# For an overlap during cutover, create a second named key, move clients, then delete the old key.
#
# Usage:
#   export RG="<resource-group>" GATEWAY="<gateway>"
#   export KEY_VAULT="<key-vault-name>"     # optional: store the new value as secret <key-name>-api-key
#   ./rotate-key.sh <key-name>
# Requires the Azure CLI 2.75 or later with the aigateway extension.
set -euo pipefail

NAME="${1:?Usage: rotate-key.sh <key-name>}"
if [[ $# -ne 1 ]]; then
  echo "error: pass one key name; each named key has one value" >&2
  exit 2
fi
: "${RG:?Set RG to the gateway resource group}"
: "${GATEWAY:?Set GATEWAY to the gateway name}"

az aigateway api-key regenerate -g "$RG" --gateway-name "$GATEWAY" -n "$NAME" --key-type primary -o none

VALUE="$(az aigateway api-key list-secrets -g "$RG" --gateway-name "$GATEWAY" -n "$NAME" --query primaryKey -o tsv)"
if [[ -z "$VALUE" ]]; then
  echo "error: couldn't read the new value. You need the apiKeys/listSecrets/action permission." >&2
  exit 1
fi
echo "Regenerated key '$NAME' (ends in ...${VALUE: -4})."

if [[ -n "${KEY_VAULT:-}" ]]; then
  SECRET="${NAME}-api-key"
  az keyvault secret set --vault-name "$KEY_VAULT" --name "$SECRET" --value "$VALUE" \
    --tags "aigateway-key=$NAME" -o none
  echo "Stored it in Key Vault '$KEY_VAULT' as secret '$SECRET'."
else
  echo "Read it with: az aigateway api-key list-secrets -g $RG --gateway-name $GATEWAY -n $NAME --query primaryKey -o tsv"
fi
