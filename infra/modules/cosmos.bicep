// =============================================================================
// Azure Cosmos DB for NoSQL (serverless) – historie konverzací chatbota.
//
// - serverless: platí se jen spotřebované request units (RU) + úložiště, žádná minimální kapacita
// - privátní endpoint; veřejně jen z IP v serviceAllowedIpRanges (jinak vypnuto), jen Entra ID (disableLocalAuth – žádné klíče)
// - kontejner `conversations`, partition key /userId, záznamy se samy mažou po historyTtlDays (TTL)
//
// 📖 Serverless: https://learn.microsoft.com/azure/cosmos-db/serverless
// 📖 Private endpoint: https://learn.microsoft.com/azure/cosmos-db/how-to-configure-private-endpoints
// 📖 RBAC (data plane): https://learn.microsoft.com/azure/cosmos-db/how-to-setup-rbac
// 📖 TTL: https://learn.microsoft.com/azure/cosmos-db/nosql/time-to-live
// =============================================================================

param location string
param prefix string
param tags object
param peSubnetId string
param cosmosDnsZoneId string
param appPrincipalId string
param devGroupObjectId string = ''

@description('Veřejné IP adresy / CIDR (např. notebook správce), ze kterých jdou služby volat přes internet. Prázdné = jen private endpoint (veřejný přístup vypnutý).')
param serviceAllowedIpRanges array = []

@description('Za kolik dní se konverzace automaticky smažou (TTL od poslední změny záznamu).')
@minValue(1)
param historyTtlDays int = 90

var suffix = take(uniqueString(resourceGroup().id), 6)

resource account 'Microsoft.DocumentDB/databaseAccounts@2024-11-15' = {
  name: 'cosmos-${prefix}-${suffix}'
  location: location
  tags: tags
  kind: 'GlobalDocumentDB'
  properties: {
    databaseAccountOfferType: 'Standard'
    capabilities: [ { name: 'EnableServerless' } ]
    locations: [ { locationName: location, failoverPriority: 0, isZoneRedundant: false } ]
    consistencyPolicy: { defaultConsistencyLevel: 'Session' }
    publicNetworkAccess: empty(serviceAllowedIpRanges) ? 'Disabled' : 'Enabled'
    ipRules: [for ip in serviceAllowedIpRanges: { ipAddressOrRange: ip }]
    disableLocalAuth: true                       // jen Entra ID, žádné klíče účtu
    disableKeyBasedMetadataWriteAccess: true
    minimalTlsVersion: 'Tls12'
  }
}

resource db 'Microsoft.DocumentDB/databaseAccounts/sqlDatabases@2024-11-15' = {
  parent: account
  name: 'rag'
  properties: { resource: { id: 'rag' } }
}

// Záznamy: type "conv" (souhrn konverzace pro seznam) a type "turn" (otázka + odpověď + zdroje).
// Velká textová pole se neindexují → zápis stojí méně RU.
resource conversations 'Microsoft.DocumentDB/databaseAccounts/sqlDatabases/containers@2024-11-15' = {
  parent: db
  name: 'conversations'
  properties: {
    resource: {
      id: 'conversations'
      partitionKey: { paths: [ '/userId' ], kind: 'Hash', version: 2 }
      defaultTtl: historyTtlDays * 86400
      indexingPolicy: {
        indexingMode: 'consistent'
        automatic: true
        includedPaths: [ { path: '/*' } ]
        excludedPaths: [
          { path: '/question/?' }
          { path: '/answer/?' }
          { path: '/citations/*' }
          { path: '/check/*' }
          { path: '/"_etag"/?' }
        ]
      }
    }
  }
}

module pe 'privateEndpoint.bicep' = {
  name: 'pe-cosmos'
  params: {
    name: 'pe-${account.name}'
    location: location
    tags: tags
    subnetId: peSubnetId
    targetResourceId: account.id
    groupId: 'Sql'
    privateDnsZoneIds: [ cosmosDnsZoneId ]
  }
}

// Vestavěná role „Cosmos DB Built-in Data Contributor“ (čtení + zápis dat, ne správa účtu)
var dataContributor = '00000000-0000-0000-0000-000000000002'
var principals = [
  { key: 'app', id: appPrincipalId, enabled: true }
  { key: 'dev', id: devGroupObjectId, enabled: !empty(devGroupObjectId) }
]

resource dataRoles 'Microsoft.DocumentDB/databaseAccounts/sqlRoleAssignments@2024-11-15' = [for p in principals: if (p.enabled) {
  parent: account
  name: guid(account.id, p.key, dataContributor)
  properties: {
    roleDefinitionId: '${account.id}/sqlRoleDefinitions/${dataContributor}'
    principalId: p.id
    scope: account.id
  }
}]

output name string = account.name
output endpoint string = account.properties.documentEndpoint
