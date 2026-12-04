<#
.SYNOPSIS
  Založí nebo aktualizuje plánovaný Container Apps Job, který kopíruje dokumenty ze SharePointu a synchronizuje indexy
  (python -m scripts.sharepoint --sync). Ruční náhrada, dokud job není v Bicepu.

.DESCRIPTION
  Job přebírá z webové aplikace (ca-lp-rag-web) image, identitu, prostředí a všechny env proměnné, aby indexoval
  stejně jako aplikace. Navíc dostane SP_TENANT_ID, SP_CLIENT_ID a SP_CLIENT_SECRET (secret jako odkaz do Key Vaultu,
  čte ho managed identita aplikace – má roli Key Vault Secrets User).

  Cron je v UTC: "0 2 * * *" = 3:00 v zimě / 4:00 v létě českého času.

  Po každém deploy-app.ps1 spusťte skript znovu (nebo s -ImageOnly), jinak job poběží se starým image.

.EXAMPLE
  .\sharepoint-job.ps1 -TenantId <tenant-id> -ClientId <client-id> -SecretName rag-sharepoint-secret -Print
  .\sharepoint-job.ps1 -TenantId <tenant-id> -ClientId <client-id> -SecretName rag-sharepoint-secret
  .\sharepoint-job.ps1 -ImageOnly
#>
param(
  [string]$ResourceGroup = "rg-lp-rag",
  [string]$WebApp = "ca-lp-rag-web",
  [string]$JobName = "caj-lp-rag-sharepoint",
  [string]$TenantId,
  [string]$ClientId,
  [string]$SecretName,                 # název secretu v Key Vaultu aplikace (client secret app registrace)
  [string]$Cron = "0 2 * * *",         # UTC
  [int]$TimeoutSeconds = 7200,
  [switch]$Print,                      # jen vypsat definici, nic neměnit
  [switch]$ImageOnly                   # jen přepnout existující job na aktuální image webové aplikace
)
$ErrorActionPreference = "Stop"

$web = az containerapp show -g $ResourceGroup -n $WebApp -o json | ConvertFrom-Json
if (-not $web) { throw "Webová aplikace $WebApp nenalezena." }
$image = $web.properties.template.containers[0].image

if ($ImageOnly) {
  az containerapp job update -g $ResourceGroup -n $JobName --image $image -o none
  Write-Host "Job $JobName → $image"
  return
}
if (-not ($TenantId -and $ClientId -and $SecretName)) { throw "Zadejte -TenantId, -ClientId a -SecretName." }

$uai = @($web.identity.userAssignedIdentities.PSObject.Properties.Name)[0]
$kvUri = ($web.properties.template.containers[0].env | Where-Object name -eq "AZURE_KEY_VAULT_URI").value
if (-not $kvUri) { throw "Webová aplikace nemá AZURE_KEY_VAULT_URI." }
$registry = $web.properties.configuration.registries[0].server

# env z webové aplikace (jen hodnoty, ne odkazy na secrety aplikace) + přístup k SharePointu
$envVars = @($web.properties.template.containers[0].env |
  Where-Object { $_.value -and $_.name -notlike "SP_*" -and $_.name -ne "RAG_EVAL_JOB_ID" } |
  ForEach-Object { [ordered]@{ name = $_.name; value = $_.value } })
$envVars += [ordered]@{ name = "SP_TENANT_ID"; value = $TenantId }
$envVars += [ordered]@{ name = "SP_CLIENT_ID"; value = $ClientId }
$envVars += [ordered]@{ name = "SP_CLIENT_SECRET"; secretRef = "sp-client-secret" }

$def = [ordered]@{
  location = $web.location
  tags = $web.tags
  identity = @{ type = "UserAssigned"; userAssignedIdentities = @{ $uai = @{} } }
  properties = [ordered]@{
    environmentId = $web.properties.environmentId
    workloadProfileName = "Consumption"
    configuration = [ordered]@{
      triggerType = "Schedule"
      replicaTimeout = $TimeoutSeconds
      replicaRetryLimit = 0
      scheduleTriggerConfig = [ordered]@{ cronExpression = $Cron; parallelism = 1; replicaCompletionCount = 1 }
      registries = @(@{ server = $registry; identity = $uai })
      secrets = @(@{ name = "sp-client-secret"; keyVaultUrl = "$($kvUri.TrimEnd('/'))/secrets/$SecretName"; identity = $uai })
    }
    template = @{
      containers = @(
        [ordered]@{
          name = "sharepoint"
          image = $image
          command = @("python", "-m", "scripts.sharepoint", "--sync")
          resources = @{ cpu = 0.5; memory = "1Gi" }
          env = $envVars
        }
      )
    }
  }
}
$json = $def | ConvertTo-Json -Depth 20

if ($Print) { $json; return }

$file = Join-Path ([IO.Path]::GetTempPath()) "$JobName.json"
Set-Content -Path $file -Value $json -Encoding utf8
try {
  $exists = az containerapp job list -g $ResourceGroup --query "[?name=='$JobName'] | length(@)" -o tsv
  if ($exists -eq "1") {
    az containerapp job update -g $ResourceGroup -n $JobName --yaml $file -o none
    Write-Host "Job $JobName aktualizován ($image, cron '$Cron' UTC)."
  } else {
    az containerapp job create -g $ResourceGroup -n $JobName --yaml $file -o none
    Write-Host "Job $JobName založen ($image, cron '$Cron' UTC)."
  }
} finally {
  Remove-Item $file -ErrorAction SilentlyContinue
}
