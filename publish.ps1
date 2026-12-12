# Publie une nouvelle version de SC2 Scout :
#   commit + push, puis tag annote vX.Y.Z pousse sur GitHub. GitHub Actions (.github/workflows/release.yml)
#   construit alors les exes et cree la release ; les exes installes se mettent a jour tout seuls.
#
# Usage :
#   .\publish.ps1                                  # message de commit par defaut
#   .\publish.ps1 -Message "MMR 1v1 des adversaires"
#   .\publish.ps1 -Notes "- nouveaute 1`n- nouveaute 2"   (sinon : messages des commits depuis la release precedente)
#   .\publish.ps1 -NoWait                          # ne pas attendre la fin de la construction sur GitHub
param(
    [string]$Message,
    [string]$Notes,
    [string]$NotesFile,
    [switch]$NoWait
)
# "Continue" : sous PowerShell 5.1, "Stop" transforme la sortie d'erreur de git/gh en exception
$ErrorActionPreference = "Continue"
Set-Location $PSScriptRoot

function Stop-Publish($msg) {
    Write-Host "ERREUR : $msg" -ForegroundColor Red
    exit 1
}

function Invoke-Native {
    & $args[0] $args[1..($args.Count - 1)]
    if ($LASTEXITCODE -ne 0) { Stop-Publish "echec de : $($args -join ' ')" }
}

# --- version (VERSION = "x.y.z" dans sc2_scout.py)
$m = Select-String -Path sc2_scout.py -Pattern '^VERSION\s*=\s*"([^"]+)"' | Select-Object -First 1
if (-not $m) { Stop-Publish "VERSION introuvable dans sc2_scout.py" }
$version = $m.Matches[0].Groups[1].Value
$tag = "v$version"
Write-Host "== Publication de SC2 Scout $version ($tag)" -ForegroundColor Cyan

# --- verifications
if (-not (Get-Command gh -ErrorAction SilentlyContinue)) { Stop-Publish "GitHub CLI (gh) introuvable" }
gh auth status *> $null
if ($LASTEXITCODE -ne 0) { Stop-Publish "gh n'est pas connecte : lance 'gh auth login'" }
if (-not (Test-Path ".github\workflows\release.yml")) { Stop-Publish "workflow .github\workflows\release.yml introuvable" }

$branch = (git rev-parse --abbrev-ref HEAD).Trim()
if ($branch -ne "main") { Stop-Publish "il faut etre sur main (branche actuelle : $branch)" }

git fetch --tags --quiet origin
git rev-parse -q --verify "refs/tags/$tag" *> $null
if ($LASTEXITCODE -eq 0) {
    Stop-Publish "le tag $tag existe deja : incremente VERSION dans sc2_scout.py (sinon les exes ne se mettront pas a jour)"
}
$latest = (gh release list --limit 1 --json tagName --jq '.[0].tagName' 2>$null)
if ($latest) {
    $latest = $latest.Trim()
    if ([version]$version -le [version]($latest.TrimStart('v'))) {
        Stop-Publish "VERSION $version doit etre superieure a la derniere release ($latest)"
    }
}

# --- verification rapide du code avant de publier
python -m py_compile sc2_scout.py
if ($LASTEXITCODE -ne 0) { Stop-Publish "sc2_scout.py ne compile pas" }

# --- commit + push
if (git status --porcelain) {
    if (-not $Message) { $Message = "SC2 Scout $version" }
    Write-Host "== Commit : $Message" -ForegroundColor Cyan
    Invoke-Native git add -A
    Invoke-Native git commit -m $Message
}
Write-Host "== Push" -ForegroundColor Cyan
Invoke-Native git push origin main

# --- notes de version -> message du tag annote (repris par le workflow pour la release)
if ($NotesFile) { $Notes = Get-Content $NotesFile -Raw -Encoding UTF8 }
if (-not $Notes) {
    $range = if ($latest) { "$latest..HEAD" } else { "HEAD" }
    $Notes = (git log $range --pretty=format:"- %s") -join "`n"
}
$notesPath = Join-Path $env:TEMP "sc2scout_notes.md"
[IO.File]::WriteAllText($notesPath, $Notes, (New-Object Text.UTF8Encoding $false))

Write-Host "== Tag $tag" -ForegroundColor Cyan
Invoke-Native git tag -a $tag -F $notesPath
Invoke-Native git push origin $tag

# --- suivi de la construction sur GitHub Actions
$repo = (gh repo view --json nameWithOwner --jq .nameWithOwner).Trim()
Write-Host "== GitHub Actions construit les exes : https://github.com/$repo/actions" -ForegroundColor Cyan
if ($NoWait) { exit 0 }
$runId = $null
for ($i = 0; $i -lt 20 -and -not $runId; $i++) {
    Start-Sleep -Seconds 3
    $runId = gh run list --workflow release.yml --branch $tag --limit 1 --json databaseId --jq '.[0].databaseId' 2>$null
}
if (-not $runId) { Stop-Publish "construction introuvable : verifie https://github.com/$repo/actions" }
gh run watch $runId --exit-status
if ($LASTEXITCODE -ne 0) { Stop-Publish "la construction a echoue : gh run view $runId --log-failed" }
Write-Host "== Termine : release https://github.com/$repo/releases/tag/$tag" -ForegroundColor Green
Write-Host "   Les exes installes passeront en $version au prochain controle (demarrage ou toutes les 6 h)." -ForegroundColor Green
