// =============================================================================
// SÍŤ: VNET, subnety, NSG, Private DNS zóny (+ link na VNET)
// Nasazuje se do RG use casu (spolu se vším ostatním).
// =============================================================================

param location string
param prefix string
param tags object

@description('Adresní prostor VNET. Musí se nepřekrývat s landing zone, pokud se bude peerovat!')
param vnetAddressPrefix string = '10.96.43.0/24'

@description('Subnet pro Container Apps Environment (workload profiles: min /27, delegace Microsoft.App/environments). Velikost NELZE později změnit.')
param acaSubnetPrefix string = '10.96.43.0/26'

@description('Subnet pro private endpointy (bez delegace).')
param peSubnetPrefix string = '10.96.43.128/26'

// Zbytek rozsahu 10.96.43.0/24 je rezerva:
//   10.96.43.64/26  – např. Application Gateway (WAF) před internal Container Apps (produkční ingress)
//   10.96.43.192/26 – volné

// Zóny pro private endpointy používaných služeb.
// https://learn.microsoft.com/azure/private-link/private-endpoint-dns
var privateDnsZoneNames = [
  'privatelink.openai.azure.com'
  'privatelink.cognitiveservices.azure.com'
  'privatelink.search.windows.net'
  #disable-next-line no-hardcoded-env-urls
  'privatelink.blob.core.windows.net'
  'privatelink.vaultcore.azure.net'
  'privatelink.azurecr.io'
  'privatelink.documents.azure.com'   // Cosmos DB (NoSQL)
]

// --- NSG -------------------------------------------------------------------
// ACA (external workload profile env): příchozí provoz z internetu jde přes
// veřejnou IP v managed RG, ne přes subnet – NSG tady řeší provoz uvnitř VNET.
// https://learn.microsoft.com/azure/container-apps/firewall-integration
resource nsgAca 'Microsoft.Network/networkSecurityGroups@2024-05-01' = {
  name: 'nsg-${prefix}-aca'
  location: location
  tags: tags
  properties: {
    securityRules: [
      {
        name: 'Allow-AzureLoadBalancer-Probes'
        properties: {
          priority: 100
          direction: 'Inbound'
          access: 'Allow'
          protocol: 'Tcp'
          sourceAddressPrefix: 'AzureLoadBalancer'
          sourcePortRange: '*'
          destinationAddressPrefix: acaSubnetPrefix
          destinationPortRange: '30000-32767'
        }
      }
      {
        name: 'Allow-VNet-HTTPS'
        properties: {
          priority: 110
          direction: 'Inbound'
          access: 'Allow'
          protocol: 'Tcp'
          sourceAddressPrefix: 'VirtualNetwork'
          sourcePortRange: '*'
          destinationAddressPrefix: acaSubnetPrefix
          destinationPortRanges: [ '80', '443', '31080', '31443' ]
        }
      }
    ]
  }
}

resource nsgPe 'Microsoft.Network/networkSecurityGroups@2024-05-01' = {
  name: 'nsg-${prefix}-pe'
  location: location
  tags: tags
  properties: {
    securityRules: [
      {
        name: 'Allow-VNet-HTTPS'
        properties: {
          priority: 100
          direction: 'Inbound'
          access: 'Allow'
          protocol: 'Tcp'
          sourceAddressPrefix: 'VirtualNetwork'
          sourcePortRange: '*'
          destinationAddressPrefix: peSubnetPrefix
          destinationPortRange: '443'
        }
      }
      {
        name: 'Deny-All-Inbound'
        properties: {
          priority: 4000
          direction: 'Inbound'
          access: 'Deny'
          protocol: '*'
          sourceAddressPrefix: '*'
          sourcePortRange: '*'
          destinationAddressPrefix: '*'
          destinationPortRange: '*'
        }
      }
    ]
  }
}

// --- VNET --------------------------------------------------------------------
var subnets = [
  {
    name: 'snet-aca'
    properties: {
      addressPrefix: acaSubnetPrefix
      networkSecurityGroup: { id: nsgAca.id }
      delegations: [
        {
          name: 'aca-delegation'
          properties: { serviceName: 'Microsoft.App/environments' }
        }
      ]
    }
  }
  {
    name: 'snet-pe'
    properties: {
      addressPrefix: peSubnetPrefix
      networkSecurityGroup: { id: nsgPe.id }
      // Aby NSG platila i pro private endpointy:
      // https://learn.microsoft.com/azure/private-link/disable-private-endpoint-network-policy
      privateEndpointNetworkPolicies: 'Enabled'
    }
  }
]

resource vnet 'Microsoft.Network/virtualNetworks@2024-05-01' = {
  name: 'vnet-${prefix}'
  location: location
  tags: tags
  properties: {
    addressSpace: { addressPrefixes: [ vnetAddressPrefix ] }
    subnets: subnets
  }
}

// --- Private DNS zóny + link na VNET --------------------------------------------
resource dnsZones 'Microsoft.Network/privateDnsZones@2024-06-01' = [for zone in privateDnsZoneNames: {
  name: zone
  location: 'global'
  tags: tags
}]

resource dnsLinks 'Microsoft.Network/privateDnsZones/virtualNetworkLinks@2024-06-01' = [for (zone, i) in privateDnsZoneNames: {
  parent: dnsZones[i]
  name: 'link-${vnet.name}'
  location: 'global'
  tags: tags
  properties: {
    registrationEnabled: false
    virtualNetwork: { id: vnet.id }
  }
}]

output vnetId string = vnet.id
output vnetName string = vnet.name
output acaSubnetId string = '${vnet.id}/subnets/snet-aca'
output peSubnetId string = '${vnet.id}/subnets/snet-pe'

output dnsZoneIds object = {
  openai: dnsZones[0].id
  cognitiveservices: dnsZones[1].id
  search: dnsZones[2].id
  blob: dnsZones[3].id
  vault: dnsZones[4].id
  acr: dnsZones[5].id
  cosmos: dnsZones[6].id
}
