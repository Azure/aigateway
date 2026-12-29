#!/usr/bin/env bash
# Sends chat completions as the authenticated Microsoft Entra principal.
# Requires AI Gateway Models User on the called alias.
#
# Usage:
#   export AI_GATEWAY_URL="<gateway-url>"
#   export AI_GATEWAY_TOKEN="<delegated-token>"      # refresh before expiry; never commit
#   az login
#   ./send-attributed-traffic.sh <model-name> [requests-per-caller]
set -euo pipefail

MODEL="${1:?Pass the callable model alias as the first argument}"
REQUESTS="${2:-5}"
: "${AI_GATEWAY_URL:?Set AI_GATEWAY_URL to the gateway runtime URL, for example https://aigw-labs-k3v7qz2m9xw4p.eastus2-01.ai.gateway.azure.com}"
: "${AI_GATEWAY_TOKEN:?Set AI_GATEWAY_TOKEN to a Microsoft Entra token for https://ai.gateway.azure.com/Data.All}"

URL="${AI_GATEWAY_URL%/}/default/models/openai/v1/chat/completions"
RUN_ID="lab14-$(date +%s)"
BODY=$(printf '{"model":"%s","messages":[{"role":"user","content":"In one sentence, what is a chargeback report?"}]}' "$MODEL")

send() { # <auth-header> <correlation-id>
  curl -sS -o /dev/null -w '%{http_code}' "$URL" \
    -H "$1" -H "Content-Type: application/json" -H "x-correlation-id: $2" -d "$BODY"
}

printf '%-10s %-8s %-7s %s\n' "Caller" "Request" "Status" "x-correlation-id"
for i in $(seq 1 "$REQUESTS"); do
  status=$(send "Authorization: Bearer $AI_GATEWAY_TOKEN" "$RUN_ID-entra-$i")
  printf '%-10s %-8s %-7s %s\n' "entra" "$i" "$status" "$RUN_ID-entra-$i"
  sleep 1
done
