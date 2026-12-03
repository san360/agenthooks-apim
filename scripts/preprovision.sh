#!/bin/sh
# Preprovision hook: records the NSGs currently associated with the VNet subnets so `azd provision`
# passes them back to Bicep. The subnets are declared inline, so without this a redeploy would
# detach NSGs that were associated outside the template (for example by policy).
# Read-only against Azure; it only writes AZURE_APPS_SUBNET_NSG_ID and
# AZURE_PRIVATE_ENDPOINTS_SUBNET_NSG_ID to the azd environment. It fails (and stops the provision)
# when the lookup cannot be completed, instead of letting a deploy drop an association.
set -eu

: "${AZURE_ENV_NAME:?AZURE_ENV_NAME must be set in the azd environment}"
: "${AZURE_SUBSCRIPTION_ID:?AZURE_SUBSCRIPTION_ID must be set in the azd environment}"
rg="rg-${AZURE_ENV_NAME}"
apps=""
pe=""

exists="$(az group exists --name "$rg" --subscription "$AZURE_SUBSCRIPTION_ID")"
if [ "$exists" = "true" ]; then
  vnets="$(az network vnet list --resource-group "$rg" --subscription "$AZURE_SUBSCRIPTION_ID" \
    --query "[?starts_with(name, 'vnet-') && tags.\"azd-env-name\" == '${AZURE_ENV_NAME}'].name" -o tsv)"
  count="$(printf '%s' "$vnets" | grep -c . || true)"
  if [ "$count" -gt 1 ]; then
    echo "Found $count VNets for environment '${AZURE_ENV_NAME}' in $rg; expected at most one." >&2
    exit 1
  fi
  if [ "$count" -eq 1 ]; then
    nsg_of() {
      az network vnet subnet show --resource-group "$rg" --subscription "$AZURE_SUBSCRIPTION_ID" \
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
