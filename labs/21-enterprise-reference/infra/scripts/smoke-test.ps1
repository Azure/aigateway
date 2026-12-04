# Post-deployment smoke test for the enterprise reference gateway. It proves the two runtime paths work end to end:
# Runtime callers use Microsoft Entra ID with asset-scoped roles.
#   2. Tools: the MCP handshake and tools/list on the federated Microsoft Learn MCP server.
# Runtime callers use Microsoft Entra ID with asset-scoped roles.
# Runtime callers use Microsoft Entra ID with asset-scoped roles.
# aigateway extension.
#
# Usage:
#   $env:RG = "<gateway-resource-group>"; $env:GATEWAY = "<gateway-name>"
#   ./smoke-test.ps1 [-Alias chat] [-Server learn]
#
# Exits 0 when both checks pass, 1 otherwise.
param(
  [string]$Alias = 'chat',
  [string]$Server = 'learn'
)
$ErrorActionPreference = 'Stop'
if (-not $env:RG) { throw 'Set $env:RG to the gateway resource group' }
if (-not $env:GATEWAY) { throw 'Set $env:GATEWAY to the gateway name' }
az extension show --name aigateway -o none 2>$null
if ($LASTEXITCODE -ne 0) {
  Write-Error 'This script needs the aigateway CLI extension: irm https://aka.ms/aigateway-cli-install-ps | iex'; exit 1
}

$gatewayHost = az aigateway show -g $env:RG -n $env:GATEWAY --query properties.frontend.defaultHostname -o tsv
if (-not $gatewayHost) { Write-Error "Couldn't read the host name of gateway '$($env:GATEWAY)'."; exit 1 }
$runtimeUrl = "https://$gatewayHost"
function Get-GatewayToken {
  $accountType = az account show --query user.type -o tsv
  if ($LASTEXITCODE -ne 0) { throw 'Could not identify the Azure CLI principal type.' }
  $scope = if ($accountType -eq 'servicePrincipal') {
    'https://ai.gateway.azure.com/.default'
  } else { 'https://ai.gateway.azure.com/Data.All' }
  $token = az account get-access-token --scope $scope --query accessToken -o tsv
  if ($LASTEXITCODE -ne 0 -or -not $token) { throw 'Could not acquire a gateway token.' }
  $token
}

Write-Host "Gateway: $runtimeUrl"

function Get-Body($Response) {
  if ($Response.Content -is [byte[]]) { [Text.Encoding]::UTF8.GetString($Response.Content) } else { [string]$Response.Content }
}

# 1. Model route. New role assignments and new models can take a few minutes to start answering, so retry.
$chatUrl = "$($runtimeUrl.TrimEnd('/'))/default/models/openai/v1/chat/completions"
$chatBody = @{
  model = $Alias
  messages = @(@{ role = 'user'; content = 'Reply with exactly one word: ok' })
  max_completion_tokens = 128
} | ConvertTo-Json -Depth 5 -Compress
$chat = $null
foreach ($attempt in 1..15) {
  try {
    $chat = Invoke-WebRequest -Method Post -Uri $chatUrl -Headers @{ Authorization = "Bearer $(Get-GatewayToken)" } `
      -ContentType 'application/json' -Body $chatBody -TimeoutSec 60 -SkipHttpErrorCheck
  } catch { $chat = $null }
  if ($chat -and $chat.StatusCode -ge 200 -and $chat.StatusCode -le 299) { break }
  if ($attempt -lt 15) {
    Write-Host "Waiting for the model route (attempt $attempt, HTTP $(if ($chat) { $chat.StatusCode } else { 'unavailable' }))..."
    Start-Sleep -Seconds 4
  }
}
if (-not $chat -or $chat.StatusCode -lt 200 -or $chat.StatusCode -gt 299) {
  Write-Host "Model  : FAILED with HTTP $(if ($chat) { $chat.StatusCode } else { 'unavailable' })"
  if ($chat) { Write-Host (Get-Body $chat) }
  exit 1
}
$completion = Get-Body $chat | ConvertFrom-Json
Write-Host ("Model  : HTTP {0}, model={1}, reply={2}, total_tokens={3}" -f $chat.StatusCode, $completion.model, `
  ($completion.choices[0].message.content -replace '\s+', ' '), $completion.usage.total_tokens)

# 2. MCP route: initialize -> notifications/initialized -> tools/list (Streamable HTTP).
$uri = "$($runtimeUrl.TrimEnd('/'))/default/toolservers/$Server/mcp"
$headers = @{ Accept = 'application/json, text/event-stream' }

# Sends one JSON-RPC message and returns the raw HTTP response. Prints the gateway's answer and stops on non-2xx.
function Send-Mcp([hashtable]$Message, [string]$Step) {
  $headers.Authorization = "Bearer $(Get-GatewayToken)"
  $r = Invoke-WebRequest -Method Post -Uri $uri -Headers $headers -ContentType 'application/json' `
    -Body ($Message | ConvertTo-Json -Depth 10 -Compress) -TimeoutSec 60 -SkipHttpErrorCheck
  if ($r.StatusCode -lt 200 -or $r.StatusCode -gt 299) {
    Write-Host "Tools  : FAILED at $Step with HTTP $($r.StatusCode)"
    Write-Host (Get-Body $r)
    exit 1
  }
  $r
}

# Returns the JSON-RPC response with the given id. The body can be JSON or server-sent events.
function Get-RpcResponse($Response, [int]$Id) {
  $text = Get-Body $Response
  $lines = if ($text -match '(?m)^data:') {
    $text -split "`r?`n" | Where-Object { $_ -like 'data:*' } | ForEach-Object { $_.Substring(5).Trim() }
  } else { @($text) }
  foreach ($line in $lines) {
    try { $message = $line | ConvertFrom-Json } catch { continue }
    if ($message.id -eq $Id) { return $message }
  }
  Write-Host "Tools  : FAILED, no JSON-RPC response with id $Id in: $text"
  exit 1
}

$init = Send-Mcp @{ jsonrpc = '2.0'; id = 1; method = 'initialize'; params = @{
    protocolVersion = '2025-03-26'; capabilities = @{}; clientInfo = @{ name = 'aigateway-smoke-test'; version = '1.0' } } } 'initialize'
$initResponse = Get-RpcResponse $init 1
if (-not $initResponse.result) { Write-Host "Tools  : FAILED, initialize returned an error"; exit 1 }
$headers['MCP-Protocol-Version'] = $initResponse.result.protocolVersion
$sessionId = $init.Headers['Mcp-Session-Id'] | Select-Object -First 1
if ($sessionId) { $headers['Mcp-Session-Id'] = $sessionId }

Send-Mcp @{ jsonrpc = '2.0'; method = 'notifications/initialized' } 'notifications/initialized' | Out-Null

$listResponse = Send-Mcp @{ jsonrpc = '2.0'; id = 2; method = 'tools/list'; params = @{} } 'tools/list'
$list = Get-RpcResponse $listResponse 2
if ($list.error) { Write-Host "Tools  : FAILED, tools/list returned an error: $($list.error | ConvertTo-Json -Compress)"; exit 1 }
$tools = @($list.result.tools)
if ($tools.Count -lt 1) { Write-Host 'Tools  : FAILED, tools/list returned no tools'; exit 1 }
Write-Host "Tools  : HTTP $($listResponse.StatusCode), $($tools.Count) tools on $Server"
$tools | ForEach-Object { Write-Host "         $($_.name)" }

$denied = Invoke-WebRequest -Method Post -Uri $chatUrl -ContentType 'application/json' `
  -Body $chatBody -TimeoutSec 60 -SkipHttpErrorCheck
if ($denied.StatusCode -ne 401) { throw "Unauthenticated call: expected 401, got $($denied.StatusCode)." }
Write-Host 'Unauthenticated call: denied with HTTP 401.'
Write-Host 'Smoke test passed.'
