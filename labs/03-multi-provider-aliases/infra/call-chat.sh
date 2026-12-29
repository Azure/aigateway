#!/usr/bin/env bash
# Calls a model through AI Gateway with the OpenAI Chat Completions API and prints the HTTP status, the backend
# model that answered, and the reply. Use it for providers whose models take Chat Completions: OpenAI, AWS Bedrock,
# Vertex AI, the Gemini API, and Hugging Face. For Anthropic Messages models, use call-anthropic.sh.
#
# Usage:
#   export AI_GATEWAY_URL="<gateway-url>"
#   export AI_GATEWAY_TOKEN="$(az account get-access-token --scope https://ai.gateway.azure.com/Data.All --query accessToken -o tsv)"      # a delegated Entra token; never commit it
#   ./call-chat.sh <alias> ["Your prompt"]
# Requires curl and jq.
set -euo pipefail

ALIAS="${1:?Pass the callable alias as the first argument}"
PROMPT="${2:-In one sentence, what is an AI gateway?}"
: "${AI_GATEWAY_URL:?Set AI_GATEWAY_URL to the gateway runtime URL, for example https://aigw-labs-k3v7qz2m9xw4p.eastus2-01.ai.gateway.azure.com}"
: "${AI_GATEWAY_TOKEN:?Set AI_GATEWAY_TOKEN to a delegated Entra token for https://ai.gateway.azure.com/Data.All}"

URL="${AI_GATEWAY_URL%/}/default/models/openai/v1/chat/completions"
BODY="$(jq -cn --arg model "$ALIAS" --arg prompt "$PROMPT" \
  '{model: $model, messages: [{role: "user", content: $prompt}]}')"

RESPONSE="$(curl -sS -w '\n%{http_code}' "$URL" \
  -H "Authorization: Bearer $AI_GATEWAY_TOKEN" \
  -H "Content-Type: application/json" \
  -d "$BODY")"
STATUS="${RESPONSE##*$'\n'}"
CONTENT="${RESPONSE%$'\n'*}"

echo "Alias:   $ALIAS"
echo "Status:  $STATUS"
if [ "$STATUS" = "200" ]; then
  echo "Model:   $(jq -r '.model' <<<"$CONTENT")"
  echo "Reply:   $(jq -r '.choices[0].message.content // ""' <<<"$CONTENT")"
else
  echo "Body:    $CONTENT"
  exit 1
fi
