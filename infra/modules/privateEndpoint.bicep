// =============================================================================
// Znovupoužitelný private endpoint + registrace do Private DNS zóny.
// DNS zone group zajistí, že se A záznam (např. mojeoai.privatelink.openai.azure.com)
// vytvoří automaticky a ukazuje na privátní IP z subnetu snet-pe.
// https://learn.microsoft.com/azure/private-link/private-endpoint-dns
// =============================================================================

param name string
param location string
param tags object
param subnetId string
param targetResourceId string

@description('Sub-resource (groupId): account | searchService | blob | vault | registry')
param groupId string

param privateDnsZoneIds array

resource pe 'Microsoft.Network/privateEndpoints@2024-05-01' = {
  name: name
  location: location
  tags: tags
  properties: {
    subnet: { id: subnetId }
    customNetworkInterfaceName: 'nic-${name}'
    privateLinkServiceConnections: [
      {
        name: name
        properties: {
          privateLinkServiceId: targetResourceId
          groupIds: [ groupId ]
        }
      }
    ]
  }
}

resource zoneGroup 'Microsoft.Network/privateEndpoints/privateDnsZoneGroups@2024-05-01' = {
  parent: pe
  name: 'default'
  properties: {
    privateDnsZoneConfigs: [for (zoneId, i) in privateDnsZoneIds: {
      name: 'zone-${i}'
      properties: { privateDnsZoneId: zoneId }
    }]
  }
}
