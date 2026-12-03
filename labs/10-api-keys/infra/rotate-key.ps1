<#
.SYNOPSIS
  Regenerates the single value of a named AI Gateway runtime API key, reads the new value, and
  optionally stores it in Azure Key Vault. Only the last four characters of the key are printed.

.DESCRIPTION
  A gateway Owner must enable key-based access first. Regeneration invalidates the old value.
  For an overlap during cutover, create a second named key, move clients, then delete the old key.
  Requires the Azure CLI 2.75 or later with the aigateway extension.

.EXAMPLE
  ./rotate-key.ps1 -ResourceGroup $RG -Gateway $GATEWAY -KeyName support-bot -KeyVault $KEY_VAULT
#>
[CmdletBinding()]
param(
  [Parameter(Mandatory)] [string]$ResourceGroup,
  [Parameter(Mandatory)] [string]$Gateway,
  [Parameter(Mandatory)] [string]$KeyName,
  [string]$KeyVault
)
$ErrorActionPreference = "Stop"

az aigateway api-key regenerate -g $ResourceGroup --gateway-name $Gateway -n $KeyName --key-type primary -o none
if ($LASTEXITCODE -ne 0) { throw "az aigateway api-key regenerate failed." }

$value = az aigateway api-key list-secrets -g $ResourceGroup --gateway-name $Gateway -n $KeyName `
  --query primaryKey -o tsv
if ($LASTEXITCODE -ne 0 -or -not $value) {
  throw "Couldn't read the new value. You need the apiKeys/listSecrets/action permission."
}
Write-Host "Regenerated key '$KeyName' (ends in ...$($value.Substring([Math]::Max(0, $value.Length - 4))))."

if ($KeyVault) {
  $secret = "$KeyName-api-key"
  az keyvault secret set --vault-name $KeyVault --name $secret --value $value `
    --tags "aigateway-key=$KeyName" -o none
  if ($LASTEXITCODE -ne 0) { throw "az keyvault secret set failed." }
  Write-Host "Stored it in Key Vault '$KeyVault' as secret '$secret'."
} else {
  Write-Host "Read it with: az aigateway api-key list-secrets -g $ResourceGroup --gateway-name $Gateway -n $KeyName --query primaryKey -o tsv"
}
