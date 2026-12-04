# Sends chat requests to one alias, with optional request headers, and counts which backend model answered each one.
# Usage: ./infra/count-models.ps1 [-Alias chat] [-Count 10] [-Headers @{ 'x-workload' = 'research' }] [-PauseSeconds 0.3]
# Sign in with az login; this script acquires a delegated token.
param(
  [string]$Alias = 'chat',
  [int]$Count = 10,
  [hashtable]$Headers = @{},
  [double]$PauseSeconds = 0.3
)
$ErrorActionPreference = 'Stop'
if (-not $env:AI_GATEWAY_URL) { throw 'Set $env:AI_GATEWAY_URL to the gateway runtime URL, for example https://aigw-labs-k3v7qz2m9xw4p.eastus2-01.ai.gateway.azure.com' }
function Get-GatewayToken {
  $token = az account get-access-token --scope https://ai.gateway.azure.com/Data.All --query accessToken -o tsv
  if ($LASTEXITCODE -ne 0 -or -not $token) { throw 'Could not acquire a delegated gateway token.' }
  $token
}

$url = "$($env:AI_GATEWAY_URL.TrimEnd('/'))/default/models/openai/v1/chat/completions"
$body = @{
  model                 = $Alias
  max_completion_tokens = 16
  messages              = @(@{ role = 'user'; content = 'Reply with one word.' })
} | ConvertTo-Json -Depth 5 -Compress
$requestHeaders = @{} + $Headers

$shown = ($Headers.GetEnumerator() | ForEach-Object { "$($_.Key): $($_.Value)" }) -join ', '
Write-Host "Sending $Count requests with `"model`": `"$Alias`"$(if ($shown) { " and the headers $shown" })"
$served = for ($i = 1; $i -le $Count; $i++) {
  $requestHeaders.Authorization = "Bearer $(Get-GatewayToken)"
  $r = Invoke-WebRequest -Uri $url -Method Post -Headers $requestHeaders `
    -ContentType 'application/json' -Body $body -SkipHttpErrorCheck
  $name = if ($r.StatusCode -eq 200) { ($r.Content | ConvertFrom-Json).model } else {
    $code = try { ($r.Content | ConvertFrom-Json).error.code } catch { '' }
    "HTTP $($r.StatusCode) $code".Trim()
  }
  Write-Host ('{0,3}  {1}' -f $i, $name)
  $name
  Start-Sleep -Milliseconds ([int]($PauseSeconds * 1000))
}

Write-Host "`nRequests per backend model:"
$served | Group-Object | Sort-Object Count -Descending | Format-Table Count, Name -AutoSize
