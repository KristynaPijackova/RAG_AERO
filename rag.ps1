<#
.SYNOPSIS
  Spouští skripty RAG aplikace (ask, search, ingest, eval …) z vašeho počítače proti Azure.

.DESCRIPTION
  Nahrazuje dřívější jump box. Skript:
    1. načte konfiguraci (env proměnné) z webové Container App – stejné endpointy a deploymenty jako web,
    2. spustí `python -m …` ve složce rag-app pod VAŠÍM Entra účtem (az login; role má skupina vývojářů).

  Předpoklady:
    - veřejná IP počítače je v allowlistu služeb: ./deploy.ps1 … -AllowMyIp
      (jinak OpenAI / Search / Storage / Cosmos DB vrací 403 – jsou dostupné jen z VNET),
    - Python 3.11+ a závislosti: python -m pip install -r rag-app/requirements.txt
      (použije se rag-app/.venv, pokud existuje).

  Soubory zadávejte lokální cestou (např. C:\data\smernice.docx); výsledky evaluace jsou v rag-app/eval/results.
  Vlastní prompt bez nasazení: $env:RAG_PROMPT_FILE = 'C:\data\system.md' před spuštěním (má přednost).

.EXAMPLE
  ./rag.ps1 -ResourceGroup rg-lp-rag stats
  ./rag.ps1 -ResourceGroup rg-lp-rag ask "Kdo schvaluje výjimky?" --debug
  ./rag.ps1 -ResourceGroup rg-lp-rag ingest C:\data --doc-type smernice
  ./rag.ps1 -ResourceGroup rg-lp-rag eval --retrieval-only --label chunk-2000
  Příkazy: ask | search | chunks | ingest | stats | reset_index | eval | sweep | genq
  Subskripci vyberte předem: az account set --subscription <guid>

  Záměrně jednoduchý skript (bez [CmdletBinding()] a dalších parametrů): jinak by PowerShell
  přepínače skriptů jako --debug, --verbose nebo --out vyložil jako své vlastní.
#>
param([string] $ResourceGroup = $env:RAG_RESOURCE_GROUP)

$ErrorActionPreference = 'Stop'
$commands = 'ask', 'search', 'chunks', 'ingest', 'stats', 'reset_index', 'eval', 'sweep', 'genq'
$Command = if ($args.Count -gt 0) { [string]$args[0] } else { '' }
$Rest = @($args | Select-Object -Skip 1)
if (-not $ResourceGroup -or $commands -notcontains $Command) {
    Write-Host 'Použití: ./rag.ps1 -ResourceGroup <rg> <příkaz> [argumenty]' -ForegroundColor Yellow
    Write-Host "Příkazy: $($commands -join ' | ')"
    Write-Host 'Příklad: ./rag.ps1 -ResourceGroup rg-lp-rag ask "Kdo schvaluje výjimky?" --debug'
    exit 1
}
$appDir = Join-Path $PSScriptRoot 'rag-app'

# --- konfigurace z Container App -------------------------------------------------
$web = & az containerapp list -g $ResourceGroup --query "[?ends_with(name, '-web')].name | [0]" -o tsv
if ($LASTEXITCODE -ne 0 -or -not $web) { throw "V RG $ResourceGroup jsem nenašla web Container App (jste přihlášená: az login?)." }
$envList = & az containerapp show -n $web -g $ResourceGroup --query 'properties.template.containers[0].env' -o json | ConvertFrom-Json
foreach ($e in $envList) {
    # secretRef přeskočit; AZURE_CLIENT_ID patří identitě webu – lokálně se použije váš az login
    if ($null -eq $e.value -or $e.name -eq 'AZURE_CLIENT_ID') { continue }
    if ($e.name -eq 'RAG_PROMPT_FILE' -and $env:RAG_PROMPT_FILE) { continue }
    Set-Item -Path "Env:$($e.name)" -Value $e.value
}
Remove-Item Env:AZURE_CLIENT_ID -ErrorAction SilentlyContinue
$env:PYTHONIOENCODING = 'utf-8'

# --- Python ---------------------------------------------------------------------
$venvPy = Join-Path $appDir '.venv/Scripts/python.exe'
$python = if (Test-Path $venvPy) { $venvPy } else { 'python' }
$module = switch ($Command) {
    'eval'  { 'eval.run_eval' }
    'sweep' { 'eval.sweep' }
    'genq'  { 'eval.generate_questions' }
    default { "scripts.$Command" }
}

Push-Location $appDir
try {
    & $python -m $module @Rest
    $code = $LASTEXITCODE
} finally { Pop-Location }
if ($code -ne 0) {
    Write-Host "`nSkript skončil kódem $code. Při 403 / 'public network access' chybí vaše IP v allowlistu: ./deploy.ps1 … -AllowMyIp" -ForegroundColor Yellow
}
exit $code
