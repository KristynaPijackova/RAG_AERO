// =============================================================================
// EXTRAKCE DOKUMENTŮ: Foundry (AIServices) prostředek pro Document Intelligence i Content Understanding
//  - jeden endpoint https://<název>.cognitiveservices.azure.com pro obojí:
//      Document Intelligence  …/documentintelligence/documentModels/prebuilt-layout:analyze
//      Content Understanding  …/contentunderstanding/analyzers/prebuilt-layout:analyzeBinary
//  - publicNetworkAccess = Disabled (se serviceAllowedIpRanges jen z vyjmenovaných IP), jen Entra ID
//  - private endpoint v snet-pe (zóny privatelink.cognitiveservices + privatelink.openai)
//  - volitelně deploymenty modelů pro CU prebuilt-documentSearch (popisy obrázků, Mermaid diagramy):
//    gpt-4.1-mini + text-embedding-3-large jako DataZoneStandard (zpracování jen v EU Data Boundary).
//    Výchozí mapování modelů pro CU (PATCH /contentunderstanding/defaults) nastaví deploy-docai.ps1 –
//    je to data-plane volání, Bicep ho neumí.
//
// 📖 https://learn.microsoft.com/azure/ai-services/content-understanding/concepts/models-deployments
// 📖 https://learn.microsoft.com/azure/ai-services/document-intelligence/prebuilt/layout
// =============================================================================

param location string
param prefix string
param tags object
param peSubnetId string
param dnsZoneIds object          // { cognitiveservices, openai }
param logAnalyticsId string = ''
param appPrincipalId string
param devGroupObjectId string = ''

@description('Veřejné IP adresy / CIDR, ze kterých jde služba volat přes internet. Prázdné = jen private endpoint.')
param serviceAllowedIpRanges array = []

@description('Nasadit modely pro CU prebuilt-documentSearch (bez nich funguje DI layout i CU prebuilt-layout).')
param deployCuModels bool = true
@description('Typ nasazení modelů. DataZoneStandard = zpracování v EU, Standard = jen Sweden Central. GlobalStandard NEPOUŽÍVAT.')
@allowed([ 'Standard', 'DataZoneStandard' ])
param cuModelDeploymentType string = 'DataZoneStandard'
param cuCompletionModel string = 'gpt-4.1-mini'
param cuCompletionVersion string = '2025-04-14'
@description('Kapacita v tisících TPM')
param cuCompletionCapacity int = 30
param cuEmbeddingModel string = 'text-embedding-3-large'
param cuEmbeddingVersion string = '1'
param cuEmbeddingCapacity int = 30

var suffix = take(uniqueString(resourceGroup().id), 6)
var publicAccess = !empty(serviceAllowedIpRanges)
// Cognitive Services nebere masku /32 u jednotlivé adresy → zadává se bez ní
var ipRulesValue = [for ip in serviceAllowedIpRanges: { value: replace(ip, '/32', '') }]

resource ais 'Microsoft.CognitiveServices/accounts@2024-10-01' = {
  name: 'ais-${prefix}-${suffix}'
  location: location
  tags: tags
  kind: 'AIServices'
  sku: { name: 'S0' }
  identity: { type: 'SystemAssigned' }
  properties: {
    customSubDomainName: 'ais-${prefix}-${suffix}'   // povinné pro PE i Entra ID
    publicNetworkAccess: publicAccess ? 'Enabled' : 'Disabled'
    disableLocalAuth: true
    networkAcls: {
      defaultAction: 'Deny'
      ipRules: ipRulesValue
    }
  }
}

// Deploymenty postupně (paralelně vrací Conflict)
resource cuCompletion 'Microsoft.CognitiveServices/accounts/deployments@2024-10-01' = if (deployCuModels) {
  parent: ais
  name: cuCompletionModel
  sku: { name: cuModelDeploymentType, capacity: cuCompletionCapacity }
  properties: {
    model: { format: 'OpenAI', name: cuCompletionModel, version: cuCompletionVersion }
    versionUpgradeOption: 'OnceNewDefaultVersionAvailable'
  }
}

resource cuEmbedding 'Microsoft.CognitiveServices/accounts/deployments@2024-10-01' = if (deployCuModels) {
  parent: ais
  name: cuEmbeddingModel
  dependsOn: [ cuCompletion ]
  sku: { name: cuModelDeploymentType, capacity: cuEmbeddingCapacity }
  properties: {
    model: { format: 'OpenAI', name: cuEmbeddingModel, version: cuEmbeddingVersion }
  }
}

// PE až po deploymentech modelů – dokud účet zpracovává deployment, je ve stavu Accepted a PE selže
// (AccountProvisioningStateInvalid)
module pe 'privateEndpoint.bicep' = {
  name: 'pe-docai'
  dependsOn: [ cuCompletion, cuEmbedding ]
  params: {
    name: 'pe-${ais.name}'
    location: location
    tags: tags
    subnetId: peSubnetId
    targetResourceId: ais.id
    groupId: 'account'
    privateDnsZoneIds: [ dnsZoneIds.cognitiveservices, dnsZoneIds.openai ]
  }
}

resource diag 'Microsoft.Insights/diagnosticSettings@2021-05-01-preview' = if (!empty(logAnalyticsId)) {
  name: 'to-law'
  scope: ais
  properties: {
    workspaceId: logAnalyticsId
    logs: [ { categoryGroup: 'allLogs', enabled: true } ]
  }
}

// Role:
//  - Cognitive Services User                       = Document Intelligence (+ obecné Foundry data-plane)
//  - Cognitive Services Content Understanding Reader = CU analýza (analyzeBinary, výsledky, čtení defaults)
//  - Cognitive Services Content Understanding Contributor = navíc zápis (PATCH /defaults, vlastní analyzátory)
// Aplikace jen analyzuje → Reader; vývojáři nastavují modely → Contributor.
var role = {
  csUser: 'a97b65f3-24c7-4388-baec-2e87135dc908'
  cuReader: '379c52cb-64de-498c-8b5b-c6170d6c49d4'
  cuContributor: '59a2dba3-6303-4fd8-9a2e-8cbb4bdda972'
}
var principals = {
  app: { id: appPrincipalId, type: 'ServicePrincipal', enabled: true }
  dev: { id: devGroupObjectId, type: 'Group', enabled: !empty(devGroupObjectId) }
}
var assignments = [
  { who: 'app', r: role.csUser }
  { who: 'app', r: role.cuReader }
  { who: 'dev', r: role.csUser }
  { who: 'dev', r: role.cuContributor }
]

resource ra 'Microsoft.Authorization/roleAssignments@2022-04-01' = [for a in assignments: if (principals[a.who].enabled) {
  name: guid(ais.id, a.who, a.r)
  scope: ais
  properties: {
    principalId: principals[a.who].id
    principalType: principals[a.who].type
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', a.r)
  }
}]

output name string = ais.name
output endpoint string = 'https://${ais.properties.customSubDomainName}.cognitiveservices.azure.com/'
output cuCompletionDeployment string = deployCuModels ? cuCompletion.name : ''
output cuEmbeddingDeployment string = deployCuModels ? cuEmbedding.name : ''
