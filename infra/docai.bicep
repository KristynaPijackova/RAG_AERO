// =============================================================================
// Přidání Foundry (AIServices) prostředku pro Document Intelligence + Content Understanding
// do UŽ BĚŽÍCÍHO prostředí – bez nového nasazení main.bicep. Spouští deploy-docai.ps1.
//
// Používá existující VNET (snet-pe), Private DNS zóny cognitiveservices/openai, Log Analytics
// a managed identitu aplikace (podle prefixu).
// Nové prostředí od nuly: stejný modul je v main.bicep (parametr deployDocAi).
// =============================================================================
targetScope = 'resourceGroup'

param prefix string
param location string = resourceGroup().location
param tags object = {}
param devGroupObjectId string = ''
@description('Veřejné IP / CIDR (stejné jako v main.bicep). Prázdné = jen PE.')
param serviceAllowedIpRanges array = []
param deployCuModels bool = true
@allowed([ 'Standard', 'DataZoneStandard' ])
param cuModelDeploymentType string = 'DataZoneStandard'

resource vnet 'Microsoft.Network/virtualNetworks@2024-05-01' existing = {
  name: 'vnet-${prefix}'
}
resource uamiApp 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' existing = {
  name: 'id-${prefix}-app'
}
resource zoneCs 'Microsoft.Network/privateDnsZones@2024-06-01' existing = {
  name: 'privatelink.cognitiveservices.azure.com'
}
resource zoneOai 'Microsoft.Network/privateDnsZones@2024-06-01' existing = {
  name: 'privatelink.openai.azure.com'
}
resource law 'Microsoft.OperationalInsights/workspaces@2023-09-01' existing = {
  name: 'log-${prefix}'
}

module docai 'modules/docai.bicep' = {
  name: 'docai'
  params: {
    location: location
    prefix: prefix
    tags: tags
    peSubnetId: '${vnet.id}/subnets/snet-pe'
    dnsZoneIds: { cognitiveservices: zoneCs.id, openai: zoneOai.id }
    logAnalyticsId: law.id
    appPrincipalId: uamiApp.properties.principalId
    devGroupObjectId: devGroupObjectId
    serviceAllowedIpRanges: serviceAllowedIpRanges
    deployCuModels: deployCuModels
    cuModelDeploymentType: cuModelDeploymentType
  }
}

output name string = docai.outputs.name
output endpoint string = docai.outputs.endpoint
output cuCompletionDeployment string = docai.outputs.cuCompletionDeployment
output cuEmbeddingDeployment string = docai.outputs.cuEmbeddingDeployment
