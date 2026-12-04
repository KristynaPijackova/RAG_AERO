<#
.SYNOPSIS
  Nasazení RAG chatbota do uzavřené VNET (private endpointy, Entra ID login přímo v aplikaci – MSAL).

.DESCRIPTION
  1. Kontroly (subscription, resource providery, RG, kvóta OpenAI)
  2. IP allowlist pro přístup z notebooku (volitelně)
  3. App registrace pro přihlášení přes Entra ID (pokud ji nedodáte)
  4. Bicep deployment (what-if nebo ostrý)
  5. Doplnění redirect URI do app registrace
  6. Souhrn + další kroky

  Jump box ani Bastion se nenasazují. Skripty a build image běží z notebooku, jehož veřejná IP
  musí být v allowlistu služeb (-AllowMyIp nebo -ServiceAllowedIpRanges). Bez toho jsou služby
  dostupné jen z VNET. POZOR: každé spuštění nastaví allowlist přesně podle parametrů – bez nich
  se dříve povolené IP odeberou.

.EXAMPLE
  # Nejdřív jen náhled změn:
  ./deploy.ps1 -SubscriptionId <guid> -Prefix lp-rag -ResourceGroup rg-lp-rag -WhatIf

  # Ostré nasazení, služby jen privátně:
  ./deploy.ps1 -SubscriptionId <guid> -Prefix lp-rag -ResourceGroup rg-lp-rag -DevGroupObjectId <guid>

  # Totéž + povolit přístup z IP tohoto notebooku (skripty, build image):
  ./deploy.ps1 -SubscriptionId <guid> -Prefix lp-rag -ResourceGroup rg-lp-rag -DevGroupObjectId <guid> -AllowMyIp
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory)] [string] $SubscriptionId,
    [Parameter(Mandatory)] [ValidatePattern('^[a-z][a-z0-9-]{1,11}$')] [string] $Prefix,
    # Jedna RG pro celý RAG use case (zakládá ji správce subscription)
    [Parameter(Mandatory)] [string] $ResourceGroup,
    [string] $Location = 'swedencentral',

    # Object ID Entra skupiny vývojářů (doporučeno) – dostanou datové role
    [string] $DevGroupObjectId = '',

    # Existující app registrace (když ji vytvoří admin). Secret pak dejte do $env:ENTRA_CLIENT_SECRET.
    [string] $EntraClientId = '',
    # Název secretu v Key Vaultu s client secretem app registrace (Container App si ho čte managed identitou).
    # Vyplněné = skript secret nevytváří ani nečte z $env:ENTRA_CLIENT_SECRET.
    [string] $EntraClientSecretKvName = '',
    # Client ID a tenant ID z Key Vaultu (názvy secretů), např. -EntraClientIdKvName AgentNorma-rag-app-sso-app-id
    # -EntraTenantIdKvName AgentNorma-rag-app-sso-tenant-id -EntraClientSecretKvName AgentNorma-rag-app-sso-secret
    [string] $EntraClientIdKvName = '',
    [string] $EntraTenantIdKvName = '',
    # Tenant ID přímo (prázdné = tenant, do kterého se nasazuje)
    [string] $EntraTenantId = '',
    # Key Vault se secrety přihlášení, pokud to není Key Vault tohoto prostředí (identita aplikace na něm
    # potřebuje roli Key Vault Secrets User a musí být dostupný z VNET)
    [string] $SsoKeyVaultName = '',
    # Role v aplikaci: názvy app rolí nebo object ID skupin z tokenu (oddělené čárkou)
    [string] $AuthAdmin = 'Admin',
    [string] $AuthUser = 'Uzivatel',
    # Totéž z Key Vaultu: názvy secretů s hodnotou AUTH_ADMIN / AUTH_USER (mají přednost před -AuthAdmin/-AuthUser)
    [string] $AuthAdminKvName = '',
    [string] $AuthUserKvName = '',
    [switch] $SkipAuth,

    # SharePoint scraper (app/sharepoint.py): app registrace s Microsoft Graph Sites.Selected a client secretem v Key Vaultu
    # (stejný Key Vault jako přihlášení, viz -SsoKeyVaultName). Např. -SpClientId <guid> -SpClientSecretKvName rag-sharepoint-secret
    [string] $SpClientId = '',
    [string] $SpTenantId = '',
    [string] $SpClientSecretKvName = '',

    [switch] $DeployApi,
    # Omezení WEBU (ingress Container App) na IP rozsahy. Prázdné = web chrání jen Entra ID.
    [string[]] $AllowedIpRanges = @(),

    # IP allowlist DATOVÝCH SLUŽEB (OpenAI, Search, Storage, Key Vault, Cosmos DB, ACR) pro přístup z notebooku.
    # Prázdné = jen private endpointy. -AllowMyIp přidá aktuální veřejnou IP tohoto počítače.
    [string[]] $ServiceAllowedIpRanges = @(),
    [switch] $AllowMyIp,

    # Volitelné přepsání síťových rozsahů (musí se nepřekrývat s landing zone)
    [string] $VnetAddressPrefix = '10.96.43.0/24',
    [string] $AcaSubnetPrefix = '10.96.43.0/26',
    [string] $PeSubnetPrefix = '10.96.43.128/26',

    [switch] $WhatIf
)

$ErrorActionPreference = 'Stop'
$templateFile = Join-Path $PSScriptRoot 'infra/main.bicep'

function Write-Step($text) { Write-Host "`n=== $text ===" -ForegroundColor Cyan }
function Write-Ok($text)   { Write-Host "  [OK] $text" -ForegroundColor Green }
function Write-Warn2($text){ Write-Host "  [!]  $text" -ForegroundColor Yellow }

# Spustí az a selže při nenulovém exit kódu
function Invoke-Az {
    $out = & az @args
    if ($LASTEXITCODE -ne 0) { throw "az $($args -join ' ') selhalo (exit $LASTEXITCODE)" }
    return $out
}

# -----------------------------------------------------------------------------
Write-Step '1/6 Kontrola přihlášení a subscription'
# -----------------------------------------------------------------------------
Invoke-Az account set --subscription $SubscriptionId | Out-Null
$account = Invoke-Az account show -o json | ConvertFrom-Json
Write-Ok "Subscription: $($account.name) ($($account.id))"
Write-Ok "Tenant:       $($account.tenantId)"
Write-Ok "Uživatel:     $($account.user.name)"

$exists = Invoke-Az group exists --name $ResourceGroup
if ($exists -ne 'true') { throw "Resource group '$ResourceGroup' neexistuje. RG zakládá správce subscription." }
Write-Ok "RG existuje: $ResourceGroup"

# Resource providery musí být zaregistrované (dělá správce subscription)
$providers = @(
    'Microsoft.App', 'Microsoft.CognitiveServices', 'Microsoft.Search', 'Microsoft.Storage',
    'Microsoft.ContainerRegistry', 'Microsoft.KeyVault', 'Microsoft.Network',
    'Microsoft.OperationalInsights', 'Microsoft.Insights', 'Microsoft.ManagedIdentity',
    'Microsoft.DocumentDB', 'Microsoft.ContainerService'
)
$missing = @()
foreach ($p in $providers) {
    $state = & az provider show --namespace $p --query registrationState -o tsv 2>$null
    if ($state -ne 'Registered') { $missing += "$p ($state)" }
}
if ($missing.Count -gt 0) {
    Write-Warn2 "Neregistrované resource providery: $($missing -join ', ')"
    Write-Warn2 "Požádejte správce subscription o: az provider register --namespace <název>"
    if (-not $WhatIf) { throw 'Chybí registrace resource providerů.' }
} else { Write-Ok 'Všechny resource providery zaregistrované' }

# Kvóta OpenAI v regionu (informativně)
Write-Host '  Kvóta Azure OpenAI v regionu (TPM v tisících):'
& az cognitiveservices usage list --location $Location `
    --query "[?contains(name.value, 'OpenAI.Standard') || contains(name.value, 'OpenAI.DataZoneStandard')].{model:name.value, used:currentValue, limit:limit}" `
    -o table 2>$null | Select-Object -First 25

# -----------------------------------------------------------------------------
Write-Step '2/6 IP allowlist datových služeb'
# -----------------------------------------------------------------------------
$serviceIps = @($ServiceAllowedIpRanges | Where-Object { $_ })
if ($AllowMyIp) {
    $myIp = (Invoke-RestMethod -Uri 'https://api.ipify.org' -TimeoutSec 15).ToString().Trim()
    if ($myIp -notmatch '^\d{1,3}(\.\d{1,3}){3}$') { throw "Nepodařilo se zjistit veřejnou IP (odpověď: $myIp)." }
    $serviceIps += "$myIp/32"
    Write-Ok "Veřejná IP tohoto počítače: $myIp"
}
$serviceIps = @($serviceIps | Select-Object -Unique)
if ($serviceIps.Count -gt 0) {
    Write-Ok "Služby budou dostupné i z: $($serviceIps -join ', ')"
} else {
    Write-Warn2 'Allowlist je prázdný – služby jen přes private endpointy, skripty z notebooku nepůjdou.'
}

# -----------------------------------------------------------------------------
Write-Step '3/6 App registrace pro přihlášení přes Entra ID'
# -----------------------------------------------------------------------------
$clientId = $EntraClientId
$clientSecret = ''
$createdAppReg = $false
if (-not $SkipAuth -and $EntraClientSecretKvName -and -not ($EntraClientId -or $EntraClientIdKvName)) {
    throw '-EntraClientSecretKvName vyžaduje i -EntraClientId nebo -EntraClientIdKvName (secret v Key Vaultu patří existující app registraci).'
}
if (-not $SkipAuth -and $EntraClientIdKvName -and -not $EntraClientSecretKvName) {
    throw '-EntraClientIdKvName vyžaduje i -EntraClientSecretKvName (client secret ze stejného Key Vaultu).'
}
if ($SkipAuth) {
    $clientId = ''                  # jinak by Bicep přihlášení přesto zapnul (authEnabled = !empty(entraClientId))
    $EntraClientSecretKvName = ''
    $EntraClientIdKvName = ''
    $EntraTenantIdKvName = ''
    Write-Warn2 'Přihlášení vypnuté (-SkipAuth). Web bude veřejně přístupný BEZ přihlášení!'
} elseif ($EntraClientIdKvName) {
    Write-Ok "Přihlášení z Key Vaultu: client ID '$EntraClientIdKvName', secret '$EntraClientSecretKvName'$(if ($EntraTenantIdKvName) { ", tenant '$EntraTenantIdKvName'" })"
} elseif ($clientId -and $EntraClientSecretKvName) {
    Write-Ok "Používám existující app registraci: $clientId, secret z Key Vaultu: $EntraClientSecretKvName"
} elseif ($clientId) {
    Write-Ok "Používám existující app registraci: $clientId"
    $clientSecret = $env:ENTRA_CLIENT_SECRET
    if (-not $clientSecret) {
        Write-Warn2 'ENTRA_CLIENT_SECRET není nastaven – zkouším vytvořit nový secret (musíte být owner app registrace).'
        $clientSecret = Invoke-Az ad app credential reset --id $clientId --append --display-name 'rag-web' --years 1 --query password -o tsv
    }
} elseif (-not $WhatIf) {
    $displayName = "$Prefix-rag-web"
    Write-Host "  Vytvářím app registraci '$displayName'..."
    $clientId = Invoke-Az ad app create --display-name $displayName --sign-in-audience AzureADMyOrg `
        --enable-id-token-issuance true --query appId -o tsv
    Invoke-Az ad app update --id $clientId --identifier-uris "api://$clientId" | Out-Null
    Invoke-Az ad sp create --id $clientId | Out-Null
    $clientSecret = Invoke-Az ad app credential reset --id $clientId --append --display-name 'rag-web' --years 1 --query password -o tsv
    $createdAppReg = $true
    Write-Ok "App registrace vytvořena: $clientId"
} else {
    Write-Warn2 'What-if: app registrace se nevytváří.'
}

# -----------------------------------------------------------------------------
Write-Step "4/6 Bicep deployment $(if ($WhatIf) { '(WHAT-IF)' })"
# -----------------------------------------------------------------------------
$parameters = @{
    '$schema'      = 'https://schema.management.azure.com/schemas/2019-04-01/deploymentParameters.json#'
    contentVersion = '1.0.0.0'
    parameters     = @{
        prefix               = @{ value = $Prefix }
        location             = @{ value = $Location }
        vnetAddressPrefix    = @{ value = $VnetAddressPrefix }
        acaSubnetPrefix      = @{ value = $AcaSubnetPrefix }
        peSubnetPrefix       = @{ value = $PeSubnetPrefix }
        serviceAllowedIpRanges = @{ value = @($serviceIps) }
        devGroupObjectId     = @{ value = $DevGroupObjectId }
        deployApi            = @{ value = $DeployApi.IsPresent }
        entraClientId        = @{ value = $clientId }
        entraClientSecret    = @{ value = $clientSecret }
        entraClientSecretKvName = @{ value = $EntraClientSecretKvName }
        entraClientIdKvName  = @{ value = $EntraClientIdKvName }
        entraTenantId        = @{ value = $EntraTenantId }
        entraTenantIdKvName  = @{ value = $EntraTenantIdKvName }
        ssoKeyVaultUri       = @{ value = $(if ($SsoKeyVaultName) { "https://$SsoKeyVaultName.vault.azure.net/" } else { '' }) }
        authAdmin            = @{ value = $AuthAdmin }
        authUser             = @{ value = $AuthUser }
        authAdminKvName      = @{ value = $AuthAdminKvName }
        authUserKvName       = @{ value = $AuthUserKvName }
        allowedIpRanges      = @{ value = @($AllowedIpRanges) }
        spClientId           = @{ value = $SpClientId }
        spTenantId           = @{ value = $SpTenantId }
        spClientSecretKvName = @{ value = $SpClientSecretKvName }
    }
}
# Opakované spuštění nesmí vrátit web na ukázkovou image – ponecháme tu, která už běží.
$currentImage = & az containerapp list -g $ResourceGroup --query "[?ends_with(name, '-web')].properties.template.containers[0].image | [0]" -o tsv 2>$null
if ($LASTEXITCODE -eq 0 -and $currentImage -and $currentImage -notlike 'mcr.microsoft.com/*') {
    $parameters.parameters.webImage = @{ value = $currentImage }
    Write-Ok "Ponechávám běžící image webu: $currentImage"
}
# Parametry (včetně secretu) jdou přes dočasný soubor, ne přes příkazovou řádku
$paramFile = Join-Path ([IO.Path]::GetTempPath()) "rag-params-$([guid]::NewGuid()).json"
$parameters | ConvertTo-Json -Depth 10 | Set-Content -Path $paramFile -Encoding utf8
$deploymentName = "rag-$Prefix-$(Get-Date -Format 'yyyyMMdd-HHmm')"

try {
    if ($WhatIf) {
        Invoke-Az deployment group what-if --resource-group $ResourceGroup --name $deploymentName `
            --template-file $templateFile --parameters "@$paramFile"
        Write-Ok 'What-if hotový. Pro ostré nasazení spusťte skript bez -WhatIf.'
        return
    }
    Write-Host '  Nasazuji (typicky 15–30 min, nejdéle trvá Container Apps Environment a AI Search)...'
    $result = Invoke-Az deployment group create --resource-group $ResourceGroup --name $deploymentName `
        --template-file $templateFile --parameters "@$paramFile" -o json | ConvertFrom-Json
} finally {
    Remove-Item $paramFile -Force -ErrorAction SilentlyContinue
}
$o = $result.properties.outputs
Write-Ok "Deployment '$deploymentName' dokončen."

# -----------------------------------------------------------------------------
Write-Step '5/6 Redirect URI v app registraci'
# -----------------------------------------------------------------------------
# Přihlášení dělá aplikace (MSAL): návrat po přihlášení na /auth/callback. Odhlášení je jen z aplikace (SSO_LOGOUT=app),
# další redirect URI nepotřebuje; /auth/odhlaseno je potřeba jen při SSO_LOGOUT=microsoft (už zapsaná se nemaže).
# Ostatní redirect URI app registrace (např. jiné aplikace) se zachovají, odebere se jen starý Easy Auth callback.
$webBase = "https://$($o.webFqdn.value)"
$redirectUris = @("$webBase/auth/callback")
if ($EntraClientIdKvName -and -not $SkipAuth) {
    $ssoKv = if ($SsoKeyVaultName) { $SsoKeyVaultName } else { $o.keyVaultName.value }
    $clientId = & az keyvault secret show --vault-name $ssoKv -n $EntraClientIdKvName --query value -o tsv 2>$null
    if ($LASTEXITCODE -ne 0 -or -not $clientId) {
        $clientId = ''
        Write-Warn2 "Client ID z Key Vaultu '$ssoKv' nejde přečíst (IP v allowlistu? role Secrets User/Officer?)."
    }
}
if ($clientId -and -not $SkipAuth) {
    $existing = @(& az ad app show --id $clientId --query 'web.redirectUris' -o json 2>$null | ConvertFrom-Json)
    $keep = @($existing | Where-Object { $_ -and $_ -ne "$webBase/.auth/login/aad/callback" -and $_ -notin $redirectUris })
    & az ad app update --id $clientId --web-redirect-uris @($keep + $redirectUris) 2>$null
    if ($LASTEXITCODE -eq 0) { Write-Ok "Redirect URI nastaveno: $($redirectUris -join ', ')" }
    else { Write-Warn2 "Nepodařilo se nastavit redirect URI – požádejte vlastníka app registrace o přidání (platforma Web): $($redirectUris -join ', ')" }
} elseif (-not $SkipAuth) {
    Write-Warn2 "Do app registrace doplňte redirect URI (platforma Web): $($redirectUris -join ', ')"
}

# -----------------------------------------------------------------------------
Write-Step '6/6 Hotovo – souhrn'
# -----------------------------------------------------------------------------
Write-Host @"

  Web (jediná veřejná služba): $($o.webUrl.value)
  ACR:                         $($o.acrLoginServer.value)
  Azure OpenAI:                $($o.openaiEndpoint.value)
  AI Search:                   $($o.searchEndpoint.value)
  Storage:                     $($o.storageName.value)
  Key Vault:                   $($o.keyVaultName.value)
  Cosmos DB:                   $($o.cosmosEndpoint.value)
  Přístup ke službám:          private endpointy$(if ($serviceIps.Count -gt 0) { " + IP $($serviceIps -join ', ')" } else { ' (jen z VNET)' })

DALŠÍ KROKY (viz NAVOD.md):
  1. Build + nasazení aplikace z notebooku (Docker Desktop):
       ./deploy-app.ps1 -SubscriptionId $SubscriptionId -ResourceGroup $ResourceGroup
  2. Skripty (ask, ingest, eval) z notebooku – vyžaduje IP v allowlistu (-AllowMyIp):
       ./rag.ps1 -ResourceGroup $ResourceGroup stats
"@

if ($clientId -and -not $SkipAuth) {
    $adminSrc = if ($AuthAdminKvName) { "KV secret '$AuthAdminKvName'" } else { "'$AuthAdmin'" }
    $userSrc = if ($AuthUserKvName) { "KV secret '$AuthUserKvName'" } else { "'$AuthUser'" }
    Write-Warn2 "Aplikace běží s AUTH_MODE=entra: pustí jen uživatele s rolí Admin ($adminSrc) nebo Uživatel ($userSrc)."
    Write-Host  '     Bez nich dostane každý 403. App role (nebo claim groups + object ID skupin v -AuthAdmin/-AuthUser)'
    Write-Host  '     a přiřazení skupin nastavuje správce Entra ID – skript je nezakládá. Viz rag-app/README.md, Přihlášení a role.'
}
if ($createdAppReg) {
    Write-Warn2 'Doporučení: omezte přístup jen na přiřazené uživatele/skupinu:'
    Write-Host "     az ad sp update --id $clientId --set appRoleAssignmentRequired=true"
    Write-Host '     + Entra ID -> Enterprise applications -> aplikace -> Users and groups -> přidat skupinu'
}
