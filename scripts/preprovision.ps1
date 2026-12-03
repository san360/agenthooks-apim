# Preprovision hook: records the NSGs currently associated with the VNet subnets so `azd provision`
# passes them back to Bicep. The subnets are declared inline, so without this a redeploy would
# detach NSGs that were associated outside the template (for example by policy).
# Read-only against Azure; it only writes AZURE_APPS_SUBNET_NSG_ID and
# AZURE_PRIVATE_ENDPOINTS_SUBNET_NSG_ID to the azd environment. It fails (and stops the provision)
# when the lookup cannot be completed, instead of letting a deploy drop an association.
$ErrorActionPreference = 'Stop'

function Invoke-Az {
    $out = az @args
    if ($LASTEXITCODE -ne 0) { throw "az $($args[0..2] -join ' ') failed (exit $LASTEXITCODE); sign in with az login and retry." }
    return $out
}

$envName = $env:AZURE_ENV_NAME
$sub = $env:AZURE_SUBSCRIPTION_ID
if (-not $envName -or -not $sub) { throw 'AZURE_ENV_NAME and AZURE_SUBSCRIPTION_ID must be set in the azd environment.' }
$rg = "rg-$envName"

$nsg = @{ 'apps' = ''; 'private-endpoints' = '' }
if ((Invoke-Az group exists --name $rg --subscription $sub) -eq 'true') {
    $vnets = @((Invoke-Az network vnet list --resource-group $rg --subscription $sub -o json) -join "`n" | ConvertFrom-Json |
        Where-Object { $_.name -like 'vnet-*' -and $_.tags.'azd-env-name' -eq $envName })
    if ($vnets.Count -gt 1) { throw "Found $($vnets.Count) VNets for environment '$envName' in $rg; expected at most one." }
    if ($vnets.Count -eq 1) {
        foreach ($subnet in $vnets[0].subnets) {
            if ($nsg.ContainsKey($subnet.name) -and $subnet.networkSecurityGroup) { $nsg[$subnet.name] = $subnet.networkSecurityGroup.id }
        }
    }
}

azd env set AZURE_APPS_SUBNET_NSG_ID $nsg['apps']
if ($LASTEXITCODE -ne 0) { throw 'azd env set failed.' }
azd env set AZURE_PRIVATE_ENDPOINTS_SUBNET_NSG_ID $nsg['private-endpoints']
if ($LASTEXITCODE -ne 0) { throw 'azd env set failed.' }
$kept = @($nsg.Values | Where-Object { $_ }).Count
Write-Host "Subnet NSG associations to preserve: $kept."
