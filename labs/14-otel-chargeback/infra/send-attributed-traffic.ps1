# Sends chat completions as the authenticated Microsoft Entra principal.
# Requires AI Gateway Models User on the called alias.
#
# Usage:
#   $env:AI_GATEWAY_URL = "<gateway-url>"
#   $env:AI_GATEWAY_TOKEN = "<delegated-token>"      # refresh before expiry; never commit
#   az login
#   ./send-attributed-traffic.ps1 -Model <model-name> [-Requests 5]
param(
  [Parameter(Mandatory = $true)][string]$Model,
  [int]$Requests = 5
)
$ErrorActionPreference = 'Stop'
if (-not $env:AI_GATEWAY_URL) { throw 'Set $env:AI_GATEWAY_URL to the gateway runtime URL, for example https://aigw-labs-k3v7qz2m9xw4p.eastus2-01.ai.gateway.azure.com' }
if (-not $env:AI_GATEWAY_TOKEN) { throw 'Set $env:AI_GATEWAY_TOKEN to a Microsoft Entra token for https://ai.gateway.azure.com/Data.All' }

$uri = "$($env:AI_GATEWAY_URL.TrimEnd('/'))/default/models/openai/v1/chat/completions"
$runId = "lab14-$([DateTimeOffset]::UtcNow.ToUnixTimeSeconds())"
$body = @{
  model    = $Model
  messages = @(@{ role = 'user'; content = 'In one sentence, what is a chargeback report?' })
} | ConvertTo-Json -Depth 5

function Send-Chat([string]$Caller, [hashtable]$AuthHeader, [string]$CorrelationId) {
  $headers = $AuthHeader + @{ 'x-correlation-id' = $CorrelationId }
  $r = Invoke-WebRequest -Method Post -Uri $uri -Body $body -ContentType 'application/json' -SkipHttpErrorCheck `
    -Headers $headers
  [pscustomobject]@{ Caller = $Caller; Status = $r.StatusCode; 'x-correlation-id' = $CorrelationId }
}

$results = foreach ($i in 1..$Requests) {
  Send-Chat 'entra' @{ Authorization = "Bearer $env:AI_GATEWAY_TOKEN" } "$runId-entra-$i"
  Start-Sleep -Seconds 1
}
$results | Format-Table -AutoSize
