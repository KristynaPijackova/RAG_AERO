// =============================================================================
// Přidání Cosmos DB (historie konverzací) do UŽ BĚŽÍCÍHO prostředí – bez nového nasazení main.bicep
// (to by mimo jiné vrátilo Container App na výchozí image). Spouští deploy-cosmos.ps1.
//
// Používá existující VNET, subnet snet-pe a managed identity aplikace (podle prefixu).
// Vytvoří: Private DNS zónu privatelink.documents.azure.com (+ link na VNET), Cosmos DB účet,
// databázi, kontejner, private endpoint a datové role.
// Nové prostředí od nuly: Cosmos DB je i v main.bicep (parametr deployCosmos).
// =============================================================================
targetScope = 'resourceGroup'

param prefix string
param location string = resourceGroup().location
param tags object = {}
param devGroupObjectId string = ''
@description('Veřejné IP / CIDR, ze kterých jde Cosmos DB volat přes internet (stejné jako v main.bicep). Prázdné = jen PE.')
param serviceAllowedIpRanges array = []
@minValue(1)
param historyTtlDays int = 90

resource vnet 'Microsoft.Network/virtualNetworks@2024-05-01' existing = {
  name: 'vnet-${prefix}'
}
resource uamiApp 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' existing = {
  name: 'id-${prefix}-app'
}

// Stejné pojmenování jako v modules/network.bicep (link-<vnet>) → pozdější nasazení main.bicep zónu jen převezme
resource zone 'Microsoft.Network/privateDnsZones@2024-06-01' = {
  name: 'privatelink.documents.azure.com'
  location: 'global'
  tags: tags
}
resource zoneLink 'Microsoft.Network/privateDnsZones/virtualNetworkLinks@2024-06-01' = {
  parent: zone
  name: 'link-${vnet.name}'
  location: 'global'
  tags: tags
  properties: {
    registrationEnabled: false
    virtualNetwork: { id: vnet.id }
  }
}

module cosmos 'modules/cosmos.bicep' = {
  name: 'cosmos'
  params: {
    location: location
    prefix: prefix
    tags: tags
    peSubnetId: '${vnet.id}/subnets/snet-pe'
    cosmosDnsZoneId: zone.id
    appPrincipalId: uamiApp.properties.principalId
    serviceAllowedIpRanges: serviceAllowedIpRanges
    devGroupObjectId: devGroupObjectId
    historyTtlDays: historyTtlDays
  }
  dependsOn: [ zoneLink ]
}

output cosmosName string = cosmos.outputs.name
output cosmosEndpoint string = cosmos.outputs.endpoint
