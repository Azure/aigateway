# Calls a model through AI Gateway with the OpenAI Chat Completions API and prints the HTTP status, the backend
# model that answered, and the reply. Use it for providers whose models take Chat Completions: OpenAI, AWS Bedrock,
# Vertex AI, the Gemini API, and Hugging Face. For Anthropic Messages models, use call-anthropic.ps1. Requires
# PowerShell 7 or later.
#
# Usage:
#   $env:AI_GATEWAY_URL = "<gateway-url>"
#   $env:AI_GATEWAY_TOKEN = az account get-access-token --scope https://ai.gateway.azure.com/Data.All --query accessToken -o tsv      # a delegated Entra token; never commit it
#   ./call-chat.ps1 -Alias <alias> [-Prompt "Your prompt"]
param(
  [Parameter(Mandatory = $true)][string]$Alias,
  [string]$Prompt = 'In one sentence, what is an AI gateway?'
)
$ErrorActionPreference = 'Stop'
if (-not $env:AI_GATEWAY_URL) { throw 'Set $env:AI_GATEWAY_URL to the gateway runtime URL, for example https://aigw-labs-k3v7qz2m9xw4p.eastus2-01.ai.gateway.azure.com' }
if (-not $env:AI_GATEWAY_TOKEN) { throw 'Set $env:AI_GATEWAY_TOKEN to a delegated Entra token for https://ai.gateway.azure.com/Data.All' }

$uri = "$($env:AI_GATEWAY_URL.TrimEnd('/'))/default/models/openai/v1/chat/completions"
$headers = @{ Authorization = "Bearer $env:AI_GATEWAY_TOKEN" }
$body = @{
  model    = $Alias
  messages = @(@{ role = 'user'; content = $Prompt })
} | ConvertTo-Json -Depth 5

$r = Invoke-WebRequest -Method Post -Uri $uri -Headers $headers -ContentType 'application/json' -Body $body -SkipHttpErrorCheck

"Alias:   $Alias"
"Status:  $($r.StatusCode)"
if ($r.StatusCode -eq 200) {
  $json = $r.Content | ConvertFrom-Json
  "Model:   $($json.model)"
  "Reply:   $($json.choices[0].message.content)"
}
else {
  "Body:    $($r.Content)"
  exit 1
}
