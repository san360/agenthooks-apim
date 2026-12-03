#!/bin/sh
# Preprovision hook: records the NSGs currently associated with the VNet subnets so `azd provision`
# passes them back to Bicep. The subnets are declared inline, so without this a redeploy would
# detach NSGs that were associated outside the template (for example by policy).
# Read-only against Azure; it only writes AZURE_APPS_SUBNET_NSG_ID and
# AZURE_PRIVATE_ENDPOINTS_SUBNET_NSG_ID to the azd environment. It fails (and stops the provision)
# whenever it can't prove there is nothing to preserve: a failed lookup, several candidate VNets,
# a non-empty resource group without the VNet, or a VNet without an expected subnet.
# AZURE_NSG_DISCOVERY_ALLOW_MISSING=true lets the last two cases continue (for example after a
# first provision that failed part-way).
set -eu

: "${AZURE_ENV_NAME:?AZURE_ENV_NAME must be set in the azd environment}"
: "${AZURE_SUBSCRIPTION_ID:?AZURE_SUBSCRIPTION_ID must be set in the azd environment}"
rg="rg-${AZURE_ENV_NAME}"
sub="$AZURE_SUBSCRIPTION_ID"
apps=""
pe=""

confirm_missing() {
  if [ "${AZURE_NSG_DISCOVERY_ALLOW_MISSING:-}" = "true" ]; then
    echo "Warning: $1 Continuing because AZURE_NSG_DISCOVERY_ALLOW_MISSING=true." >&2
    return 0
  fi
  echo "$1 Stopping so the deploy can't drop a subnet NSG association. If this is expected, run 'azd env set AZURE_NSG_DISCOVERY_ALLOW_MISSING true' and provision again." >&2
  exit 1
}

exists="$(az group exists --name "$rg" --subscription "$sub")"
if [ "$exists" = "true" ]; then
  # The resource group belongs to this environment, so match the VNet by name only: a changed tag
  # must not make an existing VNet look absent.
  vnets="$(az network vnet list --resource-group "$rg" --subscription "$sub" \
    --query "[?starts_with(name, 'vnet-')].name" -o tsv)"
  count="$(printf '%s' "$vnets" | grep -c . || true)"
  if [ "$count" -gt 1 ]; then
    echo "Found $count VNets named vnet-* in $rg; expected at most one." >&2
    exit 1
  fi
  if [ "$count" -eq 0 ]; then
    resources="$(az resource list --resource-group "$rg" --subscription "$sub" --query 'length(@)' -o tsv)"
    if [ "$resources" -gt 0 ]; then
      confirm_missing "Resource group $rg has $resources resources but no VNet named vnet-*."
    fi
  else
    subnets="$(az network vnet subnet list --resource-group "$rg" --subscription "$sub" \
      --vnet-name "$vnets" --query "[].name" -o tsv)"
    nsg_of() {
      if ! printf '%s\n' "$subnets" | grep -qx "$1"; then
        confirm_missing "VNet $vnets has no '$1' subnet." >/dev/null
        return 0
      fi
      az network vnet subnet show --resource-group "$rg" --subscription "$sub" \
        --vnet-name "$vnets" --name "$1" --query "networkSecurityGroup.id" -o tsv
    }
    apps="$(nsg_of apps)"
    pe="$(nsg_of private-endpoints)"
  fi
fi

azd env set AZURE_APPS_SUBNET_NSG_ID "$apps"
azd env set AZURE_PRIVATE_ENDPOINTS_SUBNET_NSG_ID "$pe"
kept=0
[ -n "$apps" ] && kept=$((kept + 1))
[ -n "$pe" ] && kept=$((kept + 1))
echo "Subnet NSG associations to preserve: $kept."