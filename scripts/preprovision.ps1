# Preprovision hook: records the NSGs currently associated with the VNet subnets so `azd provision`
# passes them back to Bicep. The subnets are declared inline, so without this a redeploy would
# detach NSGs that were associated outside the template (for example by policy).
# Read-only against Azure; it only writes AZURE_APPS_SUBNET_NSG_ID and
# AZURE_PRIVATE_ENDPOINTS_SUBNET_NSG_ID to the azd environment. It fails (and stops the provision)
# whenever it can't prove there is nothing to preserve: a failed lookup, several candidate VNets,
# a non-empty resource group without the VNet, or a VNet without an expected subnet.
# AZURE_NSG_DISCOVERY_ALLOW_MISSING=true lets the last two cases continue (for example after a
# first provision that failed part-way).
$ErrorActionPreference = 'Stop'

function Invoke-Az {
    $out = az @args
    if ($LASTEXITCODE -ne 0) { throw "az $($args[0..2] -join ' ') failed (exit $LASTEXITCODE); sign in with az login and retry." }
    return $out
}

function Confirm-Missing([string]$why) {
    if ($env:AZURE_NSG_DISCOVERY_ALLOW_MISSING -eq 'true') {
        Write-Warning "$why Continuing because AZURE_NSG_DISCOVERY_ALLOW_MISSING=true."
        return
    }
    throw "$why Stopping so the deploy can't drop a subnet NSG association. If this is expected, run 'azd env set AZURE_NSG_DISCOVERY_ALLOW_MISSING true' and provision again."
}

$envName = $env:AZURE_ENV_NAME
$sub = $env:AZURE_SUBSCRIPTION_ID
if (-not $envName -or -not $sub) { throw 'AZURE_ENV_NAME and AZURE_SUBSCRIPTION_ID must be set in the azd environment.' }
$rg = "rg-$envName"

$nsg = [ordered]@{ 'apps' = ''; 'private-endpoints' = '' }
if ((Invoke-Az group exists --name $rg --subscription $sub) -eq 'true') {
    # The resource group belongs to this environment, so match the VNet by name only: a changed tag
    # must not make an existing VNet look absent.
    $vnets = @((Invoke-Az network vnet list --resource-group $rg --subscription $sub -o json) -join "`n" | ConvertFrom-Json |
        Where-Object { $_.name -like 'vnet-*' })
    if ($vnets.Count -gt 1) { throw "Found $($vnets.Count) VNets named vnet-* in $rg; expected at most one." }
    if ($vnets.Count -eq 0) {
        $resources = [int](Invoke-Az resource list --resource-group $rg --subscription $sub --query 'length(@)' -o tsv)
        if ($resources -gt 0) { Confirm-Missing "Resource group $rg has $resources resources but no VNet named vnet-*." }
    } else {
        foreach ($name in @($nsg.Keys)) {
            $subnet = @($vnets[0].subnets | Where-Object { $_.name -eq $name })
            if ($subnet.Count -eq 0) { Confirm-Missing "VNet $($vnets[0].name) has no '$name' subnet."; continue }
            if ($subnet[0].networkSecurityGroup) { $nsg[$name] = $subnet[0].networkSecurityGroup.id }
        }
    }
}

azd env set AZURE_APPS_SUBNET_NSG_ID $nsg['apps']
if ($LASTEXITCODE -ne 0) { throw 'azd env set failed.' }
azd env set AZURE_PRIVATE_ENDPOINTS_SUBNET_NSG_ID $nsg['private-endpoints']
if ($LASTEXITCODE -ne 0) { throw 'azd env set failed.' }
$kept = @($nsg.Values | Where-Object { $_ }).Count
Write-Host "Subnet NSG associations to preserve: $kept."