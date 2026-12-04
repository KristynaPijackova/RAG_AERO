// =============================================================================
// APLIKAČNÍ VRSTVA: ACR (Premium + PE), Container Apps Environment ve VNET,
// web (jediná služba z internetu, přihlášení Entra ID přímo v aplikaci) a volitelně interní API.
// Nasazuje se do RG use casu (spolu se vším ostatním).
// =============================================================================

param location string
param prefix string
param tags object

param acaSubnetId string
param peSubnetId string
param acrDnsZoneId string
param logAnalyticsName string
param appInsightsConnectionString string

param appIdentityId string
param appPrincipalId string
param appClientId string
param devGroupObjectId string = ''

@description('Veřejné IP adresy / CIDR (např. notebook správce), ze kterých jdou služby volat přes internet. Prázdné = jen private endpoint (veřejný přístup vypnutý).')
param serviceAllowedIpRanges array = []

// Konfigurace pro aplikaci (env proměnné)
param openaiEndpoint string
param chatDeploymentName string
param embeddingDeploymentName string
param searchEndpoint string
param storageBlobEndpoint string
param keyVaultUri string
@description('Endpoint Cosmos DB pro historii konverzací (prázdné = historie jen v paměti aplikace).')
param cosmosEndpoint string = ''
@description('Foundry/AIServices endpoint pro Document Intelligence a Content Understanding (prázdné = bez nich)')
param docIntelEndpoint string = ''
@description('Deployment hodnoticího modelu (AZURE_OPENAI_JUDGE_DEPLOYMENT). Prázdné = hodnotí chat model.')
param judgeDeploymentName string = ''
@description('Container Apps Job pro evaluaci (RAG_EVAL_JOB_ID). false = evaluace běží ve vlákně webové aplikace.')
param deployEvalJob bool = true

@description('Image webu. Napoprvé placeholder z MCR (ACR je zatím prázdné), pak <acr>.azurecr.io/web:tag')
param webImage string = 'mcr.microsoft.com/k8se/quickstart:latest'
param webTargetPort int = 80

@description('Nasadit i interní backend (ingress jen uvnitř environmentu).')
param deployApi bool = false
param apiImage string = 'mcr.microsoft.com/k8se/quickstart:latest'
param apiTargetPort int = 80

// Přihlášení přes Entra ID dělá aplikace sama (MSAL, app/auth.py) – env SSO_CLIENT_ID, SSO_TENANT_ID,
// SSO_CLIENT_SECRET. Každou hodnotu jde zadat přímo, nebo jako název secretu v Key Vaultu (ssoKeyVaultUri,
// výchozí = Key Vault tohoto prostředí). Container App ji pak čte managed identitou (Key Vault Secrets User).
// Přihlášení je zapnuté, když je zadané client ID (hodnota nebo název secretu).
@description('Client ID app registrace. Prázdné (a prázdné entraClientIdKvName) = bez přihlášení (NEDOPORUČENO).')
param entraClientId string = ''
@description('Název secretu v Key Vaultu s client ID app registrace (přednost před entraClientId).')
param entraClientIdKvName string = ''
@description('Tenant ID app registrace. Prázdné = tenant, do kterého se nasazuje.')
param entraTenantId string = ''
@description('Název secretu v Key Vaultu s tenant ID (přednost před entraTenantId).')
param entraTenantIdKvName string = ''
@secure()
param entraClientSecret string = ''
@description('Název secretu v Key Vaultu s client secretem app registrace. Vyplněné = Container App si secret čte z KV (managed identitou) a entraClientSecret se nepoužije.')
#disable-next-line secure-secrets-in-params // je to jen název secretu, ne hodnota
param entraClientSecretKvName string = ''
@description('URI Key Vaultu se secrety přihlášení (https://<kv>.vault.azure.net/). Prázdné = Key Vault tohoto prostředí. Jiný Key Vault musí být z VNET dostupný a identita aplikace na něm potřebuje roli Key Vault Secrets User.')
param ssoKeyVaultUri string = ''
@description('Hodnoty claimů roles/groups pro roli Admin (název app role nebo object ID skupiny, oddělené čárkou).')
param authAdmin string = 'Admin'
@description('Hodnoty claimů roles/groups pro roli Uživatel (bez nahrávání do indexu).')
param authUser string = 'Uzivatel'
@description('Název secretu v Key Vaultu s hodnotou AUTH_ADMIN. Vyplněné = přednost před authAdmin.')
param authAdminKvName string = ''
@description('Název secretu v Key Vaultu s hodnotou AUTH_USER. Vyplněné = přednost před authUser.')
param authUserKvName string = ''

// SharePoint scraper (app/sharepoint.py): app registrace s client secretem, Microsoft Graph Sites.Selected.
// Secret se čte z Key Vaultu (stejný jako u přihlášení: ssoKeyVaultUri, výchozí Key Vault prostředí).
@description('Client ID app registrace pro čtení SharePointu. Prázdné = scraper vypnutý.')
param spClientId string = ''
@description('Tenant ID app registrace pro SharePoint. Prázdné = tenant, do kterého se nasazuje.')
param spTenantId string = ''
@secure()
param spClientSecret string = ''
@description('Název secretu v Key Vaultu s client secretem pro SharePoint (přednost před spClientSecret).')
#disable-next-line secure-secrets-in-params // je to jen název secretu, ne hodnota
param spClientSecretKvName string = ''

@description('Volitelně omezit web jen na tyto IP rozsahy (např. firemní egress). Prázdné = bez omezení, ochrana jen Entra ID.')
param allowedIpRanges array = []

var suffix = take(uniqueString(resourceGroup().id), 6)
var cleanPrefix = toLower(replace(prefix, '-', ''))
var authEnabled = !empty(entraClientId) || !empty(entraClientIdKvName)
var ssoKvUrl = '${empty(ssoKeyVaultUri) ? keyVaultUri : (endsWith(ssoKeyVaultUri, '/') ? ssoKeyVaultUri : '${ssoKeyVaultUri}/')}secrets/'
var ssoSecrets = concat(
  [ empty(entraClientSecretKvName)
    ? { name: 'sso-client-secret', value: entraClientSecret }
    : { name: 'sso-client-secret', keyVaultUrl: '${ssoKvUrl}${entraClientSecretKvName}', identity: appIdentityId } ],
  empty(entraClientIdKvName) ? [] : [ { name: 'sso-client-id', keyVaultUrl: '${ssoKvUrl}${entraClientIdKvName}', identity: appIdentityId } ],
  empty(entraTenantIdKvName) ? [] : [ { name: 'sso-tenant-id', keyVaultUrl: '${ssoKvUrl}${entraTenantIdKvName}', identity: appIdentityId } ])
var ssoEnv = [
  empty(entraClientIdKvName) ? { name: 'SSO_CLIENT_ID', value: entraClientId } : { name: 'SSO_CLIENT_ID', secretRef: 'sso-client-id' }
  empty(entraTenantIdKvName)
    ? { name: 'SSO_TENANT_ID', value: empty(entraTenantId) ? tenant().tenantId : entraTenantId }
    : { name: 'SSO_TENANT_ID', secretRef: 'sso-tenant-id' }
  { name: 'SSO_CLIENT_SECRET', secretRef: 'sso-client-secret' }
]
var spEnabled = !empty(spClientId)
var spSecrets = spEnabled ? [ empty(spClientSecretKvName)
    ? { name: 'sp-client-secret', value: spClientSecret }
    : { name: 'sp-client-secret', keyVaultUrl: '${ssoKvUrl}${spClientSecretKvName}', identity: appIdentityId } ] : []
var spEnv = spEnabled ? [
  { name: 'SP_CLIENT_ID', value: spClientId }
  { name: 'SP_TENANT_ID', value: empty(spTenantId) ? tenant().tenantId : spTenantId }
  { name: 'SP_CLIENT_SECRET', secretRef: 'sp-client-secret' }
] : []
// Role (AUTH_ADMIN / AUTH_USER) buď přímo, nebo z Key Vaultu: Container App secret s keyVaultUrl → env secretRef.
// Hodnotu čte managed identita aplikace (Key Vault Secrets User). Bez verze v URL se změna v KV načte
// do ~30 min, do aplikace se dostane až po restartu revize (env se čte při startu kontejneru).
var kvUrl = '${keyVaultUri}secrets/'
var roleSecrets = concat(
  empty(authAdminKvName) ? [] : [ { name: 'auth-admin', keyVaultUrl: '${kvUrl}${authAdminKvName}', identity: appIdentityId } ],
  empty(authUserKvName) ? [] : [ { name: 'auth-user', keyVaultUrl: '${kvUrl}${authUserKvName}', identity: appIdentityId } ])
var authEnv = authEnabled ? concat([
  { name: 'AUTH_MODE', value: 'entra' }
  empty(authAdminKvName) ? { name: 'AUTH_ADMIN', value: authAdmin } : { name: 'AUTH_ADMIN', secretRef: 'auth-admin' }
  empty(authUserKvName) ? { name: 'AUTH_USER', value: authUser } : { name: 'AUTH_USER', secretRef: 'auth-user' }
], ssoEnv) : []

// --- Azure Container Registry (Premium = jediný tier s private endpointy) ---------
// https://learn.microsoft.com/azure/container-registry/container-registry-private-link
resource acr 'Microsoft.ContainerRegistry/registries@2023-07-01' = {
  name: take('acr${cleanPrefix}${suffix}', 50)
  location: location
  tags: tags
  sku: { name: 'Premium' }
  properties: {
    adminUserEnabled: false
    // Selected networks: bez povolených IP je ACR z internetu nedostupný (Container App tahá image přes PE).
    // DevOps pipeline a deploy-app.ps1 si IP přidávají jen dočasně na dobu pushe – při úplném
    // vypnutí (Disabled) by to nešlo. Redeploy dočasná pravidla smaže, to je v pořádku.
    publicNetworkAccess: 'Enabled'
    networkRuleSet: {
      defaultAction: 'Deny'
      ipRules: [for ip in serviceAllowedIpRanges: { action: 'Allow', value: ip }]
    }
    networkRuleBypassOptions: 'AzureServices'
  }
}

module peAcr 'privateEndpoint.bicep' = {
  name: 'pe-acr'
  params: {
    name: 'pe-${acr.name}'
    location: location
    tags: tags
    subnetId: peSubnetId
    targetResourceId: acr.id
    groupId: 'registry'
    privateDnsZoneIds: [ acrDnsZoneId ]
  }
}

var acrPull = '7f951dda-4ed3-4680-a7ca-43fe172d538d'
var acrPush = '8311e382-0749-4cb8-b61a-304f252e45ec'

var acrPrincipals = {
  app: { id: appPrincipalId, type: 'ServicePrincipal', enabled: true }
  dev: { id: devGroupObjectId, type: 'Group', enabled: !empty(devGroupObjectId) }
}

var acrAssignments = [
  { who: 'app', r: acrPull }
  { who: 'dev', r: acrPush }
]

resource raAcr 'Microsoft.Authorization/roleAssignments@2022-04-01' = [for a in acrAssignments: if (acrPrincipals[a.who].enabled) {
  name: guid(acr.id, a.who, a.r)
  scope: acr
  properties: {
    principalId: acrPrincipals[a.who].id
    principalType: acrPrincipals[a.who].type
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', a.r)
  }
}]

// --- Container Apps Environment ve vlastní VNET ------------------------------------
// internal: false -> environment má veřejnou IP, ale ven publikujeme JEN web (external ingress).
// Backend/API má ingress external: false -> dostupné jen uvnitř environmentu.
// https://learn.microsoft.com/azure/container-apps/custom-virtual-networks
resource law 'Microsoft.OperationalInsights/workspaces@2023-09-01' existing = {
  name: logAnalyticsName
}

resource cae 'Microsoft.App/managedEnvironments@2024-03-01' = {
  // Unikátní suffix: smazané prostředí drží své jméno ještě desítky minut (ScheduledForDelete)
  name: 'cae-${prefix}-${suffix}'
  location: location
  tags: tags
  properties: {
    vnetConfiguration: {
      infrastructureSubnetId: acaSubnetId
      internal: false
    }
    workloadProfiles: [
      {
        name: 'Consumption'
        workloadProfileType: 'Consumption'
      }
    ]
    appLogsConfiguration: {
      destination: 'log-analytics'
      logAnalyticsConfiguration: {
        customerId: law.properties.customerId
        sharedKey: law.listKeys().primarySharedKey
      }
    }
  }
}

var commonEnv = [
  { name: 'AZURE_CLIENT_ID', value: appClientId } // pro DefaultAzureCredential -> user-assigned MI
  { name: 'AZURE_OPENAI_ENDPOINT', value: openaiEndpoint }
  { name: 'AZURE_OPENAI_CHAT_DEPLOYMENT', value: chatDeploymentName }
  { name: 'AZURE_OPENAI_EMBEDDING_DEPLOYMENT', value: embeddingDeploymentName }
  { name: 'AZURE_SEARCH_ENDPOINT', value: searchEndpoint }
  { name: 'AZURE_STORAGE_BLOB_ENDPOINT', value: storageBlobEndpoint }
  { name: 'AZURE_KEY_VAULT_URI', value: keyVaultUri }
  { name: 'APPLICATIONINSIGHTS_CONNECTION_STRING', value: appInsightsConnectionString }
  { name: 'AZURE_COSMOS_ENDPOINT', value: cosmosEndpoint }
  { name: 'AZURE_DOCINTEL_ENDPOINT', value: docIntelEndpoint }
  { name: 'AZURE_CU_ENDPOINT', value: docIntelEndpoint }
  { name: 'AZURE_OPENAI_JUDGE_DEPLOYMENT', value: judgeDeploymentName }
]

var ipRules = [for (cidr, i) in allowedIpRanges: {
  name: 'allow-${i}'
  action: 'Allow'
  ipAddressRange: cidr
}]

// --- Web (jediná veřejná služba) -------------------------------------------------
resource web 'Microsoft.App/containerApps@2024-03-01' = {
  name: 'ca-${prefix}-web'
  location: location
  tags: tags
  identity: {
    type: 'UserAssigned'
    userAssignedIdentities: { '${appIdentityId}': {} }
  }
  dependsOn: [ raAcr, peAcr ]
  properties: {
    environmentId: cae.id
    workloadProfileName: 'Consumption'
    configuration: {
      activeRevisionsMode: 'Single'
      ingress: {
        external: true
        targetPort: webTargetPort
        transport: 'auto'
        allowInsecure: false
        ipSecurityRestrictions: empty(allowedIpRanges) ? null : ipRules
      }
      registries: [
        {
          server: acr.properties.loginServer
          identity: appIdentityId
        }
      ]
      secrets: concat(authEnabled ? concat(ssoSecrets, roleSecrets) : [], spSecrets)
    }
    template: {
      containers: [
        {
          name: 'web'
          image: webImage
          resources: { cpu: json('0.5'), memory: '1Gi' }
          env: concat(commonEnv, authEnv, spEnv, evalEnv, deployApi ? [ { name: 'API_BASE_URL', value: 'http://ca-${prefix}-api' } ] : [])
        }
      ]
      scale: { minReplicas: 1, maxReplicas: 3 }
    }
  }
}

// --- Evaluace jako Container Apps Job ---------------------------------------------
// Web zapíše běh do Blob Storage a spustí job (RAG_EVAL_JOB_ID); job zpracuje frontu (python -m eval.scenarios --queue).
// Stejná image a identita jako web; image přepíná i deploy-app.ps1 / pipeline. Job nemá ingress ani secrety.
var evalJobName = 'caj-${prefix}-eval'
var evalEnv = deployEvalJob
  ? [ { name: 'RAG_EVAL_JOB_ID', value: resourceId('Microsoft.App/jobs', evalJobName) } ]
  : []

resource evalJob 'Microsoft.App/jobs@2024-03-01' = if (deployEvalJob) {
  name: evalJobName
  location: location
  tags: tags
  identity: {
    type: 'UserAssigned'
    userAssignedIdentities: { '${appIdentityId}': {} }
  }
  dependsOn: [ raAcr, peAcr ]
  properties: {
    environmentId: cae.id
    workloadProfileName: 'Consumption'
    configuration: {
      triggerType: 'Manual'
      replicaTimeout: 7200
      replicaRetryLimit: 0
      manualTriggerConfig: { parallelism: 1, replicaCompletionCount: 1 }
      registries: [
        {
          server: acr.properties.loginServer
          identity: appIdentityId
        }
      ]
    }
    template: {
      containers: [
        {
          name: 'eval'
          image: webImage
          command: [ 'python', '-m', 'eval.scenarios', '--queue' ]
          resources: { cpu: json('0.5'), memory: '1Gi' }
          env: commonEnv
        }
      ]
    }
  }
}

// Web smí job jen spustit a číst jeho běhy (Container Apps Jobs Operator), nic víc.
var jobsOperator = 'b9a307c4-5aa3-4b52-ba60-2b17c136cd7b'
resource raEvalJob 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (deployEvalJob) {
  name: guid(resourceId('Microsoft.App/jobs', evalJobName), appPrincipalId, jobsOperator)
  scope: evalJob
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', jobsOperator)
    principalId: appPrincipalId
    principalType: 'ServicePrincipal'
  }
}

// --- Easy Auth vypnutý: přihlášení dělá aplikace sama (MSAL, app/auth.py) -----------
// Explicitně enabled: false, aby se vypnul i Easy Auth zapnutý dřívějším nasazením nebo ručně v portálu
// (jinak by přesměrovával na /.auth/login a vyžadoval starý secret).
resource webAuth 'Microsoft.App/containerApps/authConfigs@2024-03-01' = {
  parent: web
  name: 'current'
  properties: {
    platform: { enabled: false }
  }
}

// --- Interní API (volitelné) – NENÍ dostupné z internetu ---------------------------
resource api 'Microsoft.App/containerApps@2024-03-01' = if (deployApi) {
  name: 'ca-${prefix}-api'
  location: location
  tags: tags
  identity: {
    type: 'UserAssigned'
    userAssignedIdentities: { '${appIdentityId}': {} }
  }
  dependsOn: [ raAcr, peAcr ]
  properties: {
    environmentId: cae.id
    workloadProfileName: 'Consumption'
    configuration: {
      activeRevisionsMode: 'Single'
      ingress: {
        external: false // jen v rámci Container Apps Environment
        targetPort: apiTargetPort
        transport: 'auto'
      }
      registries: [
        {
          server: acr.properties.loginServer
          identity: appIdentityId
        }
      ]
    }
    template: {
      containers: [
        {
          name: 'api'
          image: apiImage
          resources: { cpu: json('0.5'), memory: '1Gi' }
          env: commonEnv
        }
      ]
      scale: { minReplicas: 1, maxReplicas: 3 }
    }
  }
}

output acrName string = acr.name
output acrLoginServer string = acr.properties.loginServer
output environmentName string = cae.name
output webAppName string = web.name
output webFqdn string = web.properties.configuration.ingress.fqdn
output evalJobName string = deployEvalJob ? evalJob.name : ''
