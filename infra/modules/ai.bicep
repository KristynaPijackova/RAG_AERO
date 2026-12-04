// =============================================================================
// AI VRSTVA: Azure OpenAI, AI Search, Storage, Key Vault
//  - publicNetworkAccess = Disabled  -> z internetu nedostupné; se serviceAllowedIpRanges
//    jen z vyjmenovaných IP (Selected networks), aplikace dál jde přes private endpoint
//  - disableLocalAuth / allowSharedKeyAccess = false -> žádné klíče, jen Entra ID (RBAC)
//  - každá služba má private endpoint v snet-pe + záznam v Private DNS zóně
// Nasazuje se do RG use casu (spolu se vším ostatním).
// =============================================================================

param location string
param prefix string
param tags object

param peSubnetId string
param dnsZoneIds object
param logAnalyticsId string

param appPrincipalId string

@description('Veřejné IP adresy / CIDR (např. notebook správce), ze kterých jdou služby volat přes internet. Prázdné = jen private endpoint (veřejný přístup vypnutý).')
param serviceAllowedIpRanges array = []

@description('Object ID Entra skupiny vývojářů (Tomáš, Markéta, …). Prázdné = nepřiřazovat.')
param devGroupObjectId string = ''

// --- Modely ------------------------------------------------------------------
// Dostupnost ověř: az cognitiveservices model list -l swedencentral -o table
// https://learn.microsoft.com/azure/foundry/foundry-models/concepts/models-sold-directly-by-azure-region-availability
@description('Chat model – název')
param chatModelName string = 'gpt-5.1'
@description('Chat model – verze')
param chatModelVersion string = '2025-11-13'
@description('Typ nasazení. Standard = zpracování jen ve Sweden Central. DataZoneStandard = v rámci EU. GlobalStandard NEPOUŽÍVAT (data mohou jít mimo EU).')
@allowed([ 'Standard', 'DataZoneStandard' ])
param chatDeploymentType string = 'Standard'
@description('Kapacita v tisících TPM')
param chatCapacity int = 50

param embeddingModelName string = 'text-embedding-3-large'
param embeddingModelVersion string = '1'
@allowed([ 'Standard', 'DataZoneStandard' ])
param embeddingDeploymentType string = 'Standard'
param embeddingCapacity int = 50

@description('Hodnoticí model evaluace; zároveň malý model pro přeformulování otázek a návrhy navazujících otázek. Prázdné = nenasazovat (použije se chat model).')
param judgeModelName string = 'gpt-5-mini'
param judgeModelVersion string = '2025-08-07'
@allowed([ 'Standard', 'DataZoneStandard' ])
param judgeDeploymentType string = 'DataZoneStandard'
param judgeCapacity int = 100

var suffix = take(uniqueString(resourceGroup().id), 6)
var cleanPrefix = toLower(replace(prefix, '-', ''))

// IP allowlist: prázdný = veřejný přístup vypnutý úplně
var publicAccess = !empty(serviceAllowedIpRanges)
var ipRulesValue = [for ip in serviceAllowedIpRanges: { value: ip }]
// Storage nebere masky /31 a /32 – jednotlivá adresa se zadává bez masky
var ipRulesStorage = [for ip in serviceAllowedIpRanges: { value: replace(ip, '/32', ''), action: 'Allow' }]

// --- Azure OpenAI --------------------------------------------------------------
// https://learn.microsoft.com/azure/ai-foundry/openai/how-to/network
resource openai 'Microsoft.CognitiveServices/accounts@2024-10-01' = {
  name: 'oai-${prefix}-${suffix}'
  location: location
  tags: tags
  kind: 'OpenAI'
  sku: { name: 'S0' }
  properties: {
    // Vlastní subdoména je POVINNÁ pro private endpoint i Entra ID autentizaci.
    customSubDomainName: 'oai-${prefix}-${suffix}'
    publicNetworkAccess: publicAccess ? 'Enabled' : 'Disabled'
    disableLocalAuth: true
    networkAcls: {
      defaultAction: 'Deny'
      ipRules: ipRulesValue
    }
  }
}

// Nasazení modelů musí jít postupně (paralelně vrací Conflict).
resource chatDeployment 'Microsoft.CognitiveServices/accounts/deployments@2024-10-01' = {
  parent: openai
  name: chatModelName
  sku: {
    name: chatDeploymentType
    capacity: chatCapacity
  }
  properties: {
    model: {
      format: 'OpenAI'
      name: chatModelName
      version: chatModelVersion
    }
    versionUpgradeOption: 'OnceNewDefaultVersionAvailable'
  }
}

resource embeddingDeployment 'Microsoft.CognitiveServices/accounts/deployments@2024-10-01' = {
  parent: openai
  name: embeddingModelName
  dependsOn: [ chatDeployment ]
  sku: {
    name: embeddingDeploymentType
    capacity: embeddingCapacity
  }
  properties: {
    model: {
      format: 'OpenAI'
      name: embeddingModelName
      version: embeddingModelVersion
    }
  }
}

resource judgeDeployment 'Microsoft.CognitiveServices/accounts/deployments@2024-10-01' = if (!empty(judgeModelName)) {
  parent: openai
  name: empty(judgeModelName) ? 'none' : judgeModelName
  dependsOn: [ embeddingDeployment ]
  sku: {
    name: judgeDeploymentType
    capacity: judgeCapacity
  }
  properties: {
    model: {
      format: 'OpenAI'
      name: judgeModelName
      version: judgeModelVersion
    }
    raiPolicyName: 'Microsoft.DefaultV2'
    versionUpgradeOption: 'OnceNewDefaultVersionAvailable'
  }
}

// --- Azure AI Search (Basic) ---------------------------------------------------
// https://learn.microsoft.com/azure/search/service-create-private-endpoint
resource search 'Microsoft.Search/searchServices@2024-06-01-preview' = {
  name: 'srch-${prefix}-${suffix}'
  location: location
  tags: tags
  sku: { name: 'basic' }
  properties: {
    replicaCount: 1
    partitionCount: 1
    hostingMode: 'default'
    publicNetworkAccess: publicAccess ? 'enabled' : 'disabled'
    networkRuleSet: { ipRules: ipRulesValue }
    // Jen Entra ID (RBAC), žádné API klíče.
    disableLocalAuth: true
    semanticSearch: 'free'
  }
}

// --- Storage -------------------------------------------------------------------
// https://learn.microsoft.com/azure/storage/common/storage-private-endpoints
resource storage 'Microsoft.Storage/storageAccounts@2023-05-01' = {
  name: take('st${cleanPrefix}${suffix}', 24)
  location: location
  tags: tags
  kind: 'StorageV2'
  sku: { name: 'Standard_LRS' }
  properties: {
    minimumTlsVersion: 'TLS1_2'
    allowBlobPublicAccess: false
    allowSharedKeyAccess: false // jen Entra ID
    publicNetworkAccess: publicAccess ? 'Enabled' : 'Disabled'
    supportsHttpsTrafficOnly: true
    networkAcls: {
      defaultAction: 'Deny'
      bypass: 'AzureServices'
      ipRules: ipRulesStorage
    }
  }
}

resource blobService 'Microsoft.Storage/storageAccounts/blobServices@2023-05-01' = {
  parent: storage
  name: 'default'
}

resource docsContainer 'Microsoft.Storage/storageAccounts/blobServices/containers@2023-05-01' = {
  parent: blobService
  name: 'documents'
  properties: { publicAccess: 'None' }
}

// --- Key Vault -----------------------------------------------------------------
// https://learn.microsoft.com/azure/key-vault/general/private-link-service
resource kv 'Microsoft.KeyVault/vaults@2023-07-01' = {
  name: take('kv-${prefix}-${suffix}', 24)
  location: location
  tags: tags
  properties: {
    tenantId: subscription().tenantId
    sku: { family: 'A', name: 'standard' }
    enableRbacAuthorization: true
    enableSoftDelete: true
    softDeleteRetentionInDays: 7
    publicNetworkAccess: publicAccess ? 'Enabled' : 'Disabled'
    networkAcls: {
      defaultAction: 'Deny'
      bypass: 'AzureServices'
      ipRules: ipRulesValue
    }
  }
}

// --- Private endpointy ---------------------------------------------------------
module peOpenai 'privateEndpoint.bicep' = {
  name: 'pe-openai'
  params: {
    name: 'pe-${openai.name}'
    location: location
    tags: tags
    subnetId: peSubnetId
    targetResourceId: openai.id
    groupId: 'account'
    privateDnsZoneIds: [ dnsZoneIds.openai, dnsZoneIds.cognitiveservices ]
  }
}

module peSearch 'privateEndpoint.bicep' = {
  name: 'pe-search'
  params: {
    name: 'pe-${search.name}'
    location: location
    tags: tags
    subnetId: peSubnetId
    targetResourceId: search.id
    groupId: 'searchService'
    privateDnsZoneIds: [ dnsZoneIds.search ]
  }
}

module peBlob 'privateEndpoint.bicep' = {
  name: 'pe-blob'
  params: {
    name: 'pe-${storage.name}-blob'
    location: location
    tags: tags
    subnetId: peSubnetId
    targetResourceId: storage.id
    groupId: 'blob'
    privateDnsZoneIds: [ dnsZoneIds.blob ]
  }
}

module peKv 'privateEndpoint.bicep' = {
  name: 'pe-kv'
  params: {
    name: 'pe-${kv.name}'
    location: location
    tags: tags
    subnetId: peSubnetId
    targetResourceId: kv.id
    groupId: 'vault'
    privateDnsZoneIds: [ dnsZoneIds.vault ]
  }
}

// --- Diagnostika (audit pro bezpečnost) ------------------------------------------
resource diagOpenai 'Microsoft.Insights/diagnosticSettings@2021-05-01-preview' = {
  name: 'to-law'
  scope: openai
  properties: {
    workspaceId: logAnalyticsId
    logs: [ { categoryGroup: 'allLogs', enabled: true } ]
  }
}

resource diagSearch 'Microsoft.Insights/diagnosticSettings@2021-05-01-preview' = {
  name: 'to-law'
  scope: search
  properties: {
    workspaceId: logAnalyticsId
    logs: [ { categoryGroup: 'allLogs', enabled: true } ]
  }
}

resource diagKv 'Microsoft.Insights/diagnosticSettings@2021-05-01-preview' = {
  name: 'to-law'
  scope: kv
  properties: {
    workspaceId: logAnalyticsId
    logs: [ { categoryGroup: 'allLogs', enabled: true } ]
  }
}

// --- RBAC ----------------------------------------------------------------------
// Vestavěné role: https://learn.microsoft.com/azure/role-based-access-control/built-in-roles
var role = {
  openaiUser: '5e0bd9bd-7b93-4f28-af87-19fc36ad61bd'        // Cognitive Services OpenAI User
  openaiContributor: 'a001fd3d-188f-4b5d-821b-7da978bf7442' // Cognitive Services OpenAI Contributor
  searchIndexDataContributor: '8ebe5a00-799e-43f5-93ac-243d3dce84a7'
  searchServiceContributor: '7ca78c08-252a-4471-8644-bb5ff32d4ba0'
  blobDataContributor: 'ba92f5b4-2d11-453d-a403-e96b0029c9fe'
  kvSecretsUser: '4633458b-17de-408a-b874-0445c86b69e6'
  kvSecretsOfficer: 'b86a8fe4-44ce-4948-aee5-eccb2c155cd7'
}

// Kdo dostane role. Počet přiřazení musí být známý PŘED nasazením (jinak to what-if
// neumí vyhodnotit), proto se filtruje podle parametrů, ne podle principalId.
var principals = {
  app: { id: appPrincipalId, type: 'ServicePrincipal', enabled: true }
  dev: { id: devGroupObjectId, type: 'Group', enabled: !empty(devGroupObjectId) }
}

var openaiAssignments = [
  { who: 'app', r: role.openaiUser }
  { who: 'dev', r: role.openaiContributor }
]

var searchAssignments = [
  { who: 'app', r: role.searchIndexDataContributor }
  // Aplikace si v push modelu sama vytváří/čte definice indexů -> potřebuje i Service Contributor
  { who: 'app', r: role.searchServiceContributor }
  { who: 'dev', r: role.searchIndexDataContributor }
  { who: 'dev', r: role.searchServiceContributor }
]

var storageAssignments = [
  { who: 'app', r: role.blobDataContributor }
  { who: 'dev', r: role.blobDataContributor }
]

var kvAssignments = [
  { who: 'app', r: role.kvSecretsUser }
  { who: 'dev', r: role.kvSecretsOfficer }
]

resource raOpenai 'Microsoft.Authorization/roleAssignments@2022-04-01' = [for a in openaiAssignments: if (principals[a.who].enabled) {
  name: guid(openai.id, a.who, a.r)
  scope: openai
  properties: {
    principalId: principals[a.who].id
    principalType: principals[a.who].type
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', a.r)
  }
}]

resource raSearch 'Microsoft.Authorization/roleAssignments@2022-04-01' = [for a in searchAssignments: if (principals[a.who].enabled) {
  name: guid(search.id, a.who, a.r)
  scope: search
  properties: {
    principalId: principals[a.who].id
    principalType: principals[a.who].type
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', a.r)
  }
}]

resource raStorage 'Microsoft.Authorization/roleAssignments@2022-04-01' = [for a in storageAssignments: if (principals[a.who].enabled) {
  name: guid(storage.id, a.who, a.r)
  scope: storage
  properties: {
    principalId: principals[a.who].id
    principalType: principals[a.who].type
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', a.r)
  }
}]

resource raKv 'Microsoft.Authorization/roleAssignments@2022-04-01' = [for a in kvAssignments: if (principals[a.who].enabled) {
  name: guid(kv.id, a.who, a.r)
  scope: kv
  properties: {
    principalId: principals[a.who].id
    principalType: principals[a.who].type
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', a.r)
  }
}]

output openaiEndpoint string = 'https://${openai.properties.customSubDomainName}.openai.azure.com/'
output openaiName string = openai.name
output chatDeploymentName string = chatDeployment.name
output embeddingDeploymentName string = embeddingDeployment.name
output judgeDeploymentName string = empty(judgeModelName) ? '' : judgeDeployment.name
output searchEndpoint string = 'https://${search.name}.search.windows.net'
output searchName string = search.name
output storageBlobEndpoint string = storage.properties.primaryEndpoints.blob
output storageName string = storage.name
output keyVaultUri string = kv.properties.vaultUri
output keyVaultName string = kv.name
