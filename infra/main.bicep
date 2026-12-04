// =============================================================================
// RAG chatbot – hackathon, uzavřená VNET + private endpointy
//
// Vše se nasazuje do JEDNÉ resource group (ostatní RG v subscription slouží
// jiným use casům):
//   síť     : VNET, subnety, NSG, Private DNS zóny
//   AI      : Azure OpenAI, AI Search, Storage, Key Vault (+ PE)
//   aplikace: identity, ACR (+ PE), Log Analytics, App Insights, Container Apps
//   data    : Cosmos DB (+ PE) – historie konverzací (parametr deployCosmos)
//
// Přístup z notebooku (skripty, build image): serviceAllowedIpRanges = IP allowlist na službách.
// Bez něj jsou datové služby dostupné jen z VNET; do ACR si IP dočasně přidává DevOps pipeline.
//
// Stačí role Owner (nebo Contributor + RBAC Administrator) na této RG –
// oprávnění na úrovni subscription NENÍ potřeba.
// =============================================================================
targetScope = 'resourceGroup'

@description('Krátký prefix názvů, malá písmena a pomlčky, např. "lp-rag"')
@maxLength(12)
param prefix string

param location string = 'swedencentral'

param tags object = {
  project: 'hackathon-rag'
  environment: 'hackathon'
}

// --- Síť ---
param vnetAddressPrefix string = '10.96.43.0/24'
param acaSubnetPrefix string = '10.96.43.0/26'
param peSubnetPrefix string = '10.96.43.128/26'

// --- Přístup ---
@description('Veřejné IP / CIDR (např. notebook), ze kterých jdou OpenAI, Search, Storage, Key Vault, Cosmos DB a ACR volat přes internet. Prázdné = jen private endpointy.')
param serviceAllowedIpRanges array = []

@description('Object ID Entra skupiny vývojářů (dostanou datové role na OpenAI/Search/Storage/ACR/KV)')
param devGroupObjectId string = ''

// --- Modely ---
param chatModelName string = 'gpt-5.1'
param chatModelVersion string = '2025-11-13'
@allowed([ 'Standard', 'DataZoneStandard' ])
param chatDeploymentType string = 'Standard'
param chatCapacity int = 50
param embeddingModelName string = 'text-embedding-3-large'
param embeddingModelVersion string = '1'
@allowed([ 'Standard', 'DataZoneStandard' ])
param embeddingDeploymentType string = 'Standard'
param embeddingCapacity int = 50
@description('Hodnoticí model evaluace (a malý model pro přeformulování otázek). Prázdné = nenasazovat.')
param judgeModelName string = 'gpt-5-mini'
param judgeModelVersion string = '2025-08-07'
@allowed([ 'Standard', 'DataZoneStandard' ])
param judgeDeploymentType string = 'DataZoneStandard'
param judgeCapacity int = 100

// --- Aplikace ---
@description('Container Apps Job pro evaluaci (dlouhé běhy mimo webovou aplikaci). false = evaluace běží ve vlákně aplikace.')
param deployEvalJob bool = true
param webImage string = 'mcr.microsoft.com/k8se/quickstart:latest'
param webTargetPort int = 80
param deployApi bool = false
param apiImage string = 'mcr.microsoft.com/k8se/quickstart:latest'
param apiTargetPort int = 80
param entraClientId string = ''
@description('Název secretu v Key Vaultu s client ID app registrace (přednost před entraClientId).')
param entraClientIdKvName string = ''
@description('Tenant ID app registrace. Prázdné = tenant, do kterého se nasazuje.')
param entraTenantId string = ''
@description('Název secretu v Key Vaultu s tenant ID (přednost před entraTenantId).')
param entraTenantIdKvName string = ''
@description('URI Key Vaultu se secrety přihlášení. Prázdné = Key Vault tohoto prostředí.')
param ssoKeyVaultUri string = ''
@secure()
param entraClientSecret string = ''
@description('Název secretu v Key Vaultu s client secretem app registrace (doporučeno místo entraClientSecret).')
#disable-next-line secure-secrets-in-params // je to jen název secretu, ne hodnota
param entraClientSecretKvName string = ''
@description('SharePoint scraper: client ID app registrace (Graph Sites.Selected). Prázdné = vypnuto.')
param spClientId string = ''
@description('SharePoint scraper: tenant ID. Prázdné = tenant nasazení.')
param spTenantId string = ''
@secure()
param spClientSecret string = ''
@description('SharePoint scraper: název secretu v Key Vaultu s client secretem (doporučeno místo spClientSecret).')
#disable-next-line secure-secrets-in-params // je to jen název secretu, ne hodnota
param spClientSecretKvName string = ''
@description('Role Admin: názvy app rolí nebo object ID skupin z tokenu, oddělené čárkou.')
param authAdmin string = 'Admin'
@description('Role Uživatel (vše kromě změn indexu): názvy app rolí nebo object ID skupin.')
param authUser string = 'Uzivatel'
@description('Název secretu v Key Vaultu s hodnotou AUTH_ADMIN (přednost před authAdmin).')
param authAdminKvName string = ''
@description('Název secretu v Key Vaultu s hodnotou AUTH_USER (přednost před authUser).')
param authUserKvName string = ''
param allowedIpRanges array = []

@description('Cosmos DB (serverless) pro historii konverzací')
param deployCosmos bool = true
@description('Za kolik dní se historie konverzací automaticky maže')
param historyTtlDays int = 90

@description('Foundry (AIServices) prostředek pro Document Intelligence + Content Understanding (extrakce PDF s tabulkami a obrázky)')
param deployDocAi bool = true
@description('Modely pro CU prebuilt-documentSearch (gpt-4.1-mini + text-embedding-3-large)')
param deployCuModels bool = true
@allowed([ 'Standard', 'DataZoneStandard' ])
param cuModelDeploymentType string = 'DataZoneStandard'

module identity 'modules/identity.bicep' = {
  name: 'identity'
  params: {
    location: location
    prefix: prefix
    tags: tags
  }
}

module network 'modules/network.bicep' = {
  name: 'network'
  params: {
    location: location
    prefix: prefix
    tags: tags
    vnetAddressPrefix: vnetAddressPrefix
    acaSubnetPrefix: acaSubnetPrefix
    peSubnetPrefix: peSubnetPrefix
  }
}

module monitoring 'modules/monitoring.bicep' = {
  name: 'monitoring'
  params: {
    location: location
    prefix: prefix
    tags: tags
  }
}

module ai 'modules/ai.bicep' = {
  name: 'ai'
  params: {
    location: location
    prefix: prefix
    tags: tags
    peSubnetId: network.outputs.peSubnetId
    dnsZoneIds: network.outputs.dnsZoneIds
    logAnalyticsId: monitoring.outputs.logAnalyticsId
    appPrincipalId: identity.outputs.appPrincipalId
    devGroupObjectId: devGroupObjectId
    serviceAllowedIpRanges: serviceAllowedIpRanges
    chatModelName: chatModelName
    chatModelVersion: chatModelVersion
    chatDeploymentType: chatDeploymentType
    chatCapacity: chatCapacity
    embeddingModelName: embeddingModelName
    embeddingModelVersion: embeddingModelVersion
    embeddingDeploymentType: embeddingDeploymentType
    embeddingCapacity: embeddingCapacity
    judgeModelName: judgeModelName
    judgeModelVersion: judgeModelVersion
    judgeDeploymentType: judgeDeploymentType
    judgeCapacity: judgeCapacity
  }
}

module cosmos 'modules/cosmos.bicep' = if (deployCosmos) {
  name: 'cosmos'
  params: {
    location: location
    prefix: prefix
    tags: tags
    peSubnetId: network.outputs.peSubnetId
    cosmosDnsZoneId: network.outputs.dnsZoneIds.cosmos
    appPrincipalId: identity.outputs.appPrincipalId
    devGroupObjectId: devGroupObjectId
    serviceAllowedIpRanges: serviceAllowedIpRanges
    historyTtlDays: historyTtlDays
  }
}

module docai 'modules/docai.bicep' = if (deployDocAi) {
  name: 'docai'
  params: {
    location: location
    prefix: prefix
    tags: tags
    peSubnetId: network.outputs.peSubnetId
    dnsZoneIds: network.outputs.dnsZoneIds
    logAnalyticsId: monitoring.outputs.logAnalyticsId
    appPrincipalId: identity.outputs.appPrincipalId
    devGroupObjectId: devGroupObjectId
    serviceAllowedIpRanges: serviceAllowedIpRanges
    deployCuModels: deployCuModels
    cuModelDeploymentType: cuModelDeploymentType
  }
}

module app 'modules/app.bicep' = {
  name: 'app'
  params: {
    location: location
    prefix: prefix
    tags: tags
    acaSubnetId: network.outputs.acaSubnetId
    peSubnetId: network.outputs.peSubnetId
    acrDnsZoneId: network.outputs.dnsZoneIds.acr
    logAnalyticsName: monitoring.outputs.logAnalyticsName
    appInsightsConnectionString: monitoring.outputs.appInsightsConnectionString
    appIdentityId: identity.outputs.appIdentityId
    appPrincipalId: identity.outputs.appPrincipalId
    appClientId: identity.outputs.appClientId
    devGroupObjectId: devGroupObjectId
    serviceAllowedIpRanges: serviceAllowedIpRanges
    openaiEndpoint: ai.outputs.openaiEndpoint
    chatDeploymentName: ai.outputs.chatDeploymentName
    embeddingDeploymentName: ai.outputs.embeddingDeploymentName
    judgeDeploymentName: ai.outputs.judgeDeploymentName
    deployEvalJob: deployEvalJob
    searchEndpoint: ai.outputs.searchEndpoint
    storageBlobEndpoint: ai.outputs.storageBlobEndpoint
    keyVaultUri: ai.outputs.keyVaultUri
    cosmosEndpoint: deployCosmos ? cosmos!.outputs.endpoint : ''
    docIntelEndpoint: deployDocAi ? docai!.outputs.endpoint : ''
    webImage: webImage
    webTargetPort: webTargetPort
    deployApi: deployApi
    apiImage: apiImage
    apiTargetPort: apiTargetPort
    entraClientId: entraClientId
    entraClientIdKvName: entraClientIdKvName
    entraTenantId: entraTenantId
    entraTenantIdKvName: entraTenantIdKvName
    ssoKeyVaultUri: ssoKeyVaultUri
    entraClientSecret: entraClientSecret
    entraClientSecretKvName: entraClientSecretKvName
    authAdmin: authAdmin
    authUser: authUser
    authAdminKvName: authAdminKvName
    authUserKvName: authUserKvName
    allowedIpRanges: allowedIpRanges
    spClientId: spClientId
    spTenantId: spTenantId
    spClientSecret: spClientSecret
    spClientSecretKvName: spClientSecretKvName
  }
}

output webUrl string = 'https://${app.outputs.webFqdn}'
output webFqdn string = app.outputs.webFqdn
output webAppName string = app.outputs.webAppName
output acrName string = app.outputs.acrName
output acrLoginServer string = app.outputs.acrLoginServer
output openaiEndpoint string = ai.outputs.openaiEndpoint
output searchEndpoint string = ai.outputs.searchEndpoint
output storageName string = ai.outputs.storageName
output keyVaultName string = ai.outputs.keyVaultName
output docAiEndpoint string = deployDocAi ? docai!.outputs.endpoint : ''
output evalJobName string = app.outputs.evalJobName
output cosmosEndpoint string = deployCosmos ? cosmos!.outputs.endpoint : ''
