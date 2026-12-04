<#
.SYNOPSIS
  Build + nasazení aplikace (složka rag-app nebo hello) do Container App – z vašeho počítače.

.DESCRIPTION
  Stejný postup jako fáze Deploy v DevOps pipeline (DevOps_navod.md, kap. 5):
    1. docker build lokálně (Docker Desktop) – ještě bez přístupu do ACR,
    2. zjistí veřejnou IP počítače a DOČASNĚ ji přidá do pravidel ACR (Selected networks),
    3. az acr login (váš Entra účet, žádné heslo; potřebujete AcrPush – skupina vývojářů) + docker push,
    4. pravidlo VŽDY odebere (i když push selže); IP, která už v ACR povolená byla, nechá být,
    5. přepne Container App na novou image (ta si ji stáhne přes private endpoint svou identitou).

  Předpoklad: ACR má veřejný přístup "Selected networks" (nastavuje main.bicep). Při "Disabled"
  skript skončí s návodem.

.EXAMPLE
  ./deploy-app.ps1 -SubscriptionId <guid> -ResourceGroup rg-lp-rag
  ./deploy-app.ps1 -SubscriptionId <guid> -ResourceGroup rg-lp-rag -AppDir ./hello -ImageName hello
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory)] [string] $SubscriptionId,
    [Parameter(Mandatory)] [string] $ResourceGroup,
    [string] $AppDir = (Join-Path $PSScriptRoot 'rag-app'),
    [string] $ImageName = 'rag-app',
    [string] $Tag = (Get-Date -Format 'yyyyMMdd-HHmmss'),
    [int] $TargetPort = 80,
    # Jak dlouho zkoušet push, než se pravidlo v ACR projeví (obvykle do 1 min)
    [int] $PushTimeoutSec = 240
)

$ErrorActionPreference = 'Stop'
function Invoke-Az {
    $out = & az @args
    if ($LASTEXITCODE -ne 0) { throw "az $($args -join ' ') selhalo (exit $LASTEXITCODE)" }
    return $out
}
function Write-Step($t) { Write-Host "`n=== $t ===" -ForegroundColor Cyan }

& docker version --format '{{.Server.Version}}' *> $null
if ($LASTEXITCODE -ne 0) { throw 'Docker neběží. Spusťte Docker Desktop (nebo nasazujte přes DevOps pipeline).' }

Invoke-Az account set --subscription $SubscriptionId | Out-Null

Write-Step '1/5 Zjišťuji zdroje v RG'
$acr = Invoke-Az acr list -g $ResourceGroup --query '[0].name' -o tsv
$web = Invoke-Az containerapp list -g $ResourceGroup --query "[?ends_with(name, '-web')].name | [0]" -o tsv
if (-not ($acr -and $web)) { throw "V RG $ResourceGroup chybí ACR nebo web Container App." }
$image = "$acr.azurecr.io/${ImageName}:$Tag"
Write-Host "  ACR: $acr  |  App: $web  |  Image: $image"

$access = Invoke-Az acr show -n $acr --query publicNetworkAccess -o tsv
if ($access -ne 'Enabled') {
    throw "ACR $acr má veřejný přístup '$access'. Nasaďte znovu ./deploy.ps1 (nastaví 'Selected networks'), nebo v portálu ACR → Networking → Selected networks."
}

Write-Step '2/5 docker build'
& docker build -t $image (Resolve-Path $AppDir).Path
if ($LASTEXITCODE -ne 0) { throw 'docker build selhal (výstup výše).' }

Write-Step '3/5 Dočasný přístup do ACR z této IP'
$myIp = (Invoke-RestMethod -Uri 'https://api.ipify.org' -TimeoutSec 15).ToString().Trim()
if ($myIp -notmatch '^\d{1,3}(\.\d{1,3}){3}$') { throw "Nepodařilo se zjistit veřejnou IP (odpověď: $myIp)." }
$existing = @(Invoke-Az acr network-rule list -n $acr --query 'ipRules[].ipAddressOrRange' -o tsv)
$alreadyAllowed = ($existing -contains $myIp) -or ($existing -contains "$myIp/32")
if ($alreadyAllowed) {
    Write-Host "  IP $myIp už je v ACR povolená (allowlist z deploy.ps1) – pravidlo nepřidávám."
} else {
    Invoke-Az acr network-rule add -n $acr --ip-address $myIp -o none
    Write-Host "  Přidáno pravidlo pro $myIp (po pushi se odebere)."
}

try {
    Write-Step '4/5 docker push (čekám, až se pravidlo projeví)'
    $deadline = (Get-Date).AddSeconds($PushTimeoutSec)
    $pushed = $false
    while (-not $pushed) {
        & az acr login -n $acr *> $null
        if ($LASTEXITCODE -eq 0) {
            & docker push $image
            if ($LASTEXITCODE -eq 0) { $pushed = $true; break }
        }
        if ((Get-Date) -gt $deadline) {
            throw "Push do ACR se nepovedl do $PushTimeoutSec s. Zkontrolujte roli AcrPush (skupina vývojářů) a ACR → Networking."
        }
        Write-Host '  ACR zatím nepouští, zkusím znovu za 15 s…'
        Start-Sleep -Seconds 15
    }
    Write-Host '  Image je v ACR.'
} finally {
    if (-not $alreadyAllowed) {
        & az acr network-rule remove -n $acr --ip-address $myIp -o none 2>$null
        if ($LASTEXITCODE -eq 0) { Write-Host "  Pravidlo pro $myIp odebráno." }
        else { Write-Warning "Pravidlo pro $myIp se nepodařilo odebrat – odeberte ho ručně: ACR $acr → Networking." }
    }
}

Write-Step '5/5 Přepínám Container App na novou image'
Invoke-Az containerapp update -n $web -g $ResourceGroup --image $image -o none
# Joby (evaluace caj-*-eval, synchronizace caj-*-sync – pokud existují) poběží na stejné verzi kódu jako web
# (stejně jako fáze Deploy v azure-pipelines.yml)
$jobs = @(& az containerapp job list -g $ResourceGroup --query "[?ends_with(name, '-sync') || ends_with(name, '-eval')].name" -o tsv 2>$null)
foreach ($job in $jobs | Where-Object { $_ }) {
    Invoke-Az containerapp job update -n $job -g $ResourceGroup --image $image -o none
    Write-Host "  Job $job přepnut na $image"
}
Invoke-Az containerapp ingress update -n $web -g $ResourceGroup --target-port $TargetPort -o none | Out-Null
$fqdn = Invoke-Az containerapp show -n $web -g $ResourceGroup --query properties.configuration.ingress.fqdn -o tsv

Write-Host "`nHotovo: https://$fqdn" -ForegroundColor Green
