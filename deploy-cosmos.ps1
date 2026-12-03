<#
.SYNOPSIS
  Přidá Cosmos DB (serverless) pro historii konverzací do už běžícího prostředí a napojí na ni aplikaci.
  Nové prostředí to nepotřebuje – Cosmos DB nasazuje rovnou ./deploy.ps1 (main.bicep, deployCosmos).

.DESCRIPTION
  1. Náhled změn (what-if) šablony infra/cosmos.bicep
  2. Nasazení: Private DNS zóna privatelink.documents.azure.com, Cosmos DB účet (serverless, jen privátní
     endpoint, jen Entra ID), databáze „rag“, kontejner „conversations“ (TTL), datové role pro identitu
     aplikace a skupinu vývojářů
  3. Container App dostane proměnnou AZURE_COSMOS_ENDPOINT (vznikne nová revize)

  Nic dalšího v prostředí se nemění (main.bicep se znovu nenasazuje).

.EXAMPLE
  ./deploy-cosmos.ps1 -SubscriptionId <guid> -ResourceGroup rg-lp-rag -Prefix lp-rag -WhatIf   # jen náhled
  ./deploy-cosmos.ps1 -SubscriptionId <guid> -ResourceGroup rg-lp-rag -Prefix lp-rag           # nasazení
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory)] [string] $SubscriptionId,
    [Parameter(Mandatory)] [string] $ResourceGroup,
    [Parameter(Mandatory)] [string] $Prefix,
    [string] $DevGroupObjectId = '',
    [int] $HistoryTtlDays = 90,
    [switch] $WhatIf
)

$ErrorActionPreference = 'Stop'
function Invoke-Az {
    $out = & az @args
    if ($LASTEXITCODE -ne 0) { throw "az $($args -join ' ') selhalo (exit $LASTEXITCODE)" }
    return $out
}
function Write-Step($t) { Write-Host "`n=== $t ===" -ForegroundColor Cyan }

$template = Join-Path $PSScriptRoot 'infra/cosmos.bicep'
$params = @("prefix=$Prefix", "historyTtlDays=$HistoryTtlDays", "devGroupObjectId=$DevGroupObjectId")

Invoke-Az account set --subscription $SubscriptionId | Out-Null
Invoke-Az provider register --namespace Microsoft.DocumentDB | Out-Null

Write-Step '1/3 Náhled změn (what-if)'
& az deployment group what-if -g $ResourceGroup -f $template -p @params --result-format ResourceIdOnly
if ($LASTEXITCODE -ne 0) { throw 'what-if selhal' }
if ($WhatIf) { Write-Host "`nJen náhled (-WhatIf), nic se nenasadilo." -ForegroundColor Yellow; return }

Write-Step '2/3 Nasazení Cosmos DB (3–8 min)'
$out = Invoke-Az deployment group create -g $ResourceGroup -n "cosmos-$(Get-Date -Format 'yyyyMMdd-HHmmss')" -f $template -p @params `
    --query 'properties.outputs' -o json | ConvertFrom-Json
$endpoint = $out.cosmosEndpoint.value
Write-Host "  Cosmos DB: $($out.cosmosName.value)  |  $endpoint"

Write-Step '3/3 Napojení aplikace'
$web = Invoke-Az containerapp list -g $ResourceGroup --query "[?ends_with(name, '-web')].name | [0]" -o tsv
Invoke-Az containerapp update -n $web -g $ResourceGroup --set-env-vars "AZURE_COSMOS_ENDPOINT=$endpoint" -o none
Write-Host "  $web → AZURE_COSMOS_ENDPOINT nastaven (nová revize)."
Write-Host "`nHotovo. Historie konverzací se ukládá do Cosmos DB, záznamy se mažou po $HistoryTtlDays dnech." -ForegroundColor Green
Write-Host 'Skripty z notebooku (./rag.ps1) si endpoint načtou z Container App samy.'
Write-Host 'Přístup z notebooku do Cosmos DB (IP allowlist) nastaví ./deploy.ps1 … -AllowMyIp.'
