<#
.SYNOPSIS
  Přidá Foundry (AIServices) prostředek pro Document Intelligence + Content Understanding do už běžícího
  prostředí a napojí na něj aplikaci. Nové prostředí to nepotřebuje – nasazuje ho rovnou ./deploy.ps1
  (main.bicep, parametr deployDocAi).

.DESCRIPTION
  1. Náhled změn (what-if) šablony infra/docai.bicep
  2. Nasazení: AIServices účet (jen Entra ID, private endpoint, veřejně jen z IP allowlistu),
     deploymenty gpt-4.1-mini + text-embedding-3-large (DataZoneStandard = EU) pro CU documentSearch,
     role pro identitu aplikace (Cognitive Services User, CU Reader) a skupinu vývojářů (+ CU Contributor)
  3. (volitelně -AssignMe) role Cognitive Services User + CU Contributor pro přihlášeného uživatele (skripty z notebooku)
  4. Výchozí mapování modelů Content Understanding (PATCH /contentunderstanding/defaults) –
     data-plane volání, jde jen z IP v allowlistu
  5. Container App dostane AZURE_DOCINTEL_ENDPOINT a AZURE_CU_ENDPOINT (nová revize)

  IP allowlist: bez -ServiceAllowedIpRanges se převezme z Azure OpenAI účtu v téže RG (stejně jako
  ostatní služby), -AllowMyIp přidá aktuální veřejnou IP tohoto počítače.

.EXAMPLE
  ./deploy-docai.ps1 -SubscriptionId <guid> -ResourceGroup rg-lp-rag -Prefix lp-rag -AllowMyIp -AssignMe -WhatIf
  ./deploy-docai.ps1 -SubscriptionId <guid> -ResourceGroup rg-lp-rag -Prefix lp-rag -AllowMyIp -AssignMe
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory)] [string] $SubscriptionId,
    [Parameter(Mandatory)] [string] $ResourceGroup,
    [Parameter(Mandatory)] [string] $Prefix,
    [string] $DevGroupObjectId = '',
    [string[]] $ServiceAllowedIpRanges = @(),
    [switch] $AllowMyIp,
    [switch] $AssignMe,
    [switch] $NoCuModels,
    [ValidateSet('DataZoneStandard', 'Standard')] [string] $CuModelDeploymentType = 'DataZoneStandard',
    [switch] $SkipApp,
    [switch] $WhatIf
)

$ErrorActionPreference = 'Stop'
function Invoke-Az {
    $out = & az @args
    if ($LASTEXITCODE -ne 0) { throw "az $($args -join ' ') selhalo (exit $LASTEXITCODE)" }
    return $out
}
function Write-Step($t) { Write-Host "`n=== $t ===" -ForegroundColor Cyan }

$template = Join-Path $PSScriptRoot 'infra/docai.bicep'
Invoke-Az account set --subscription $SubscriptionId | Out-Null

# --- IP allowlist ---------------------------------------------------------------
$ips = @($ServiceAllowedIpRanges | Where-Object { $_ })
if (-not $ips) {
    $oai = Invoke-Az cognitiveservices account list -g $ResourceGroup --query "[?kind=='OpenAI'] | [0].name" -o tsv
    if ($oai) {
        $ips = @(Invoke-Az cognitiveservices account show -g $ResourceGroup -n $oai --query 'properties.networkAcls.ipRules[].value' -o tsv |
                 Where-Object { $_ })
        if ($ips) { Write-Host "  IP allowlist převzat z $oai`: $($ips -join ', ')" }
    }
}
if ($AllowMyIp) {
    $myIp = (Invoke-RestMethod -Uri 'https://api.ipify.org' -TimeoutSec 15).ToString().Trim()
    if ($myIp -notmatch '^\d{1,3}(\.\d{1,3}){3}$') { throw "Nepodařilo se zjistit veřejnou IP (odpověď: $myIp)." }
    $ips += $myIp
}
$ips = @($ips | ForEach-Object { $_ -replace "/32$", "" } | Select-Object -Unique)

$paramFile = New-TemporaryFile
@{
    '$schema'      = 'https://schema.management.azure.com/schemas/2019-04-01/deploymentParameters.json#'
    contentVersion = '1.0.0.0'
    parameters     = @{
        prefix                 = @{ value = $Prefix }
        devGroupObjectId       = @{ value = $DevGroupObjectId }
        serviceAllowedIpRanges = @{ value = @($ips) }
        deployCuModels         = @{ value = (-not $NoCuModels) }
        cuModelDeploymentType  = @{ value = $CuModelDeploymentType }
    }
} | ConvertTo-Json -Depth 5 | Set-Content -Path $paramFile -Encoding utf8

try {
    Write-Step '1/5 Náhled změn (what-if)'
    & az deployment group what-if -g $ResourceGroup -f $template -p "@$paramFile" --result-format ResourceIdOnly
    if ($LASTEXITCODE -ne 0) { throw 'what-if selhal' }
    if ($WhatIf) { Write-Host "`nJen náhled (-WhatIf), nic se nenasadilo." -ForegroundColor Yellow; return }

    Write-Step '2/5 Nasazení AIServices + modelů (3–6 min)'
    $out = Invoke-Az deployment group create -g $ResourceGroup -n "docai-$(Get-Date -Format 'yyyyMMdd-HHmmss')" `
        -f $template -p "@$paramFile" --query 'properties.outputs' -o json | ConvertFrom-Json
} finally {
    Remove-Item $paramFile -ErrorAction SilentlyContinue
}
$name = $out.name.value
$endpoint = $out.endpoint.value.TrimEnd('/')
Write-Host "  AIServices: $name  |  $endpoint"

Write-Step '3/5 Role pro přihlášeného uživatele'
if ($AssignMe) {
    $me = Invoke-Az ad signed-in-user show --query id -o tsv
    $scope = Invoke-Az cognitiveservices account show -g $ResourceGroup -n $name --query id -o tsv
    foreach ($r in 'Cognitive Services User', 'Cognitive Services Content Understanding Contributor') {
        & az role assignment create --assignee-object-id $me --assignee-principal-type User `
            --role $r --scope $scope -o none 2>$null
    }
    Write-Host '  Cognitive Services User + Content Understanding Contributor přiřazeny (propsání trvá až několik minut).'
} else {
    Write-Host '  Přeskočeno (-AssignMe). Pro skripty z notebooku musíš mít role Cognitive Services User + Content Understanding Contributor (nebo být ve skupině vývojářů).'
}

Write-Step '4/5 Výchozí modely Content Understanding'
if ($NoCuModels) {
    Write-Host '  Bez modelů (-NoCuModels): funguje DI layout a CU prebuilt-layout, ne prebuilt-documentSearch.'
} else {
    $body = @{ modelDeployments = @{
        'gpt-4.1-mini'                      = $out.cuCompletionDeployment.value
        'text-embedding-3-large'            = $out.cuEmbeddingDeployment.value
        'prebuilt-analyzer-completion-mini' = $out.cuCompletionDeployment.value
        'prebuilt-analyzer-embedding'       = $out.cuEmbeddingDeployment.value
    } } | ConvertTo-Json -Compress
    $bodyFile = New-TemporaryFile
    Set-Content -Path $bodyFile -Value $body -Encoding utf8
    $ok = $false
    for ($i = 1; $i -le 6 -and -not $ok; $i++) {   # role / síť se propisují s prodlevou
        & az rest --method patch --url "$endpoint/contentunderstanding/defaults?api-version=2025-11-01" `
            --resource 'https://cognitiveservices.azure.com' --headers 'Content-Type=application/json' `
            --body "@$bodyFile" -o none 2>$null
        if ($LASTEXITCODE -eq 0) { $ok = $true } else { Write-Host "  pokus $i nevyšel, čekám 30 s…"; Start-Sleep 30 }
    }
    Remove-Item $bodyFile -ErrorAction SilentlyContinue
    if ($ok) { Write-Host '  Nastaveno: documentSearch používá gpt-4.1-mini + text-embedding-3-large.' }
    else {
        Write-Warning ('Mapování se nepodařilo nastavit (chybí role Content Understanding Contributor, nebo tato IP není v allowlistu). ' +
                       'Spusť skript znovu s -AllowMyIp -AssignMe, až se role propíše.')
    }
}

Write-Step '5/5 Napojení aplikace'
if ($SkipApp) {
    Write-Host '  Přeskočeno (-SkipApp).'
} else {
    $web = Invoke-Az containerapp list -g $ResourceGroup --query "[?ends_with(name, '-web')].name | [0]" -o tsv
    Invoke-Az containerapp update -n $web -g $ResourceGroup `
        --set-env-vars "AZURE_DOCINTEL_ENDPOINT=$endpoint" "AZURE_CU_ENDPOINT=$endpoint" -o none
    Write-Host "  $web → AZURE_DOCINTEL_ENDPOINT / AZURE_CU_ENDPOINT nastaveny (nová revize)."
}

Write-Host "`nHotovo." -ForegroundColor Green
Write-Host "Porovnání extrakce: rag-app\eval\pdf_extrakce\README.md  (`$env:AZURE_CU_ENDPOINT = '$endpoint')"
