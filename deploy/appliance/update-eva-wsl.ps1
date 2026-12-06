param(
    [string]$DistroName = "",
    [switch]$NoBrowser,
    [switch]$CheckSourceOnly,
    [string]$CheckReleaseSha
)

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path

function Test-EvaPositiveInteger {
    param($Value)
    return ($Value -is [int] -or $Value -is [long]) -and $Value -gt 0
}

function Confirm-EvaRelease {
    param([string]$Sha)
    if ($Sha -cnotmatch '^[a-f0-9]{40}$') {
        throw "De kandidaatversie is geen geldige volledige Git-SHA."
    }
    $uri = "https://api.github.com/repos/jaapfrank/eva/actions/workflows/437066570/runs?branch=main&event=push&head_sha=$Sha&per_page=10"
    try {
        $evidence = Invoke-RestMethod -Uri $uri -Method Get -UseBasicParsing -MaximumRedirection 0 -TimeoutSec 8 -Headers @{
            "Accept" = "application/vnd.github+json"
            "X-GitHub-Api-Version" = "2022-11-28"
            "User-Agent" = "Eva-appliance-updater"
        }
    } catch { throw "De GitHub-testcontrole is niet bereikbaar of onleesbaar." }
    $runs = @($evidence.workflow_runs)
    if ($runs.Count -eq 0 -or $runs.Count -gt 10) {
        throw "Geen controleerbare GitHub-test voor deze Eva-versie."
    }
    $matching = @($runs | Where-Object {
        (Test-EvaPositiveInteger $_.workflow_id) -and $_.workflow_id -eq 437066570 -and
        (Test-EvaPositiveInteger $_.repository.id) -and $_.repository.id -eq 1324970870 -and
        (Test-EvaPositiveInteger $_.head_repository.id) -and $_.head_repository.id -eq 1324970870 -and
        $_.head_sha -ceq $Sha -and $_.head_branch -ceq "main" -and $_.event -ceq "push"
    })
    if ($matching.Count -eq 0 -or @($matching | Where-Object {
        -not (Test-EvaPositiveInteger $_.run_number) -or
        -not (Test-EvaPositiveInteger $_.run_attempt) -or
        -not (Test-EvaPositiveInteger $_.id)
    }).Count -gt 0) { throw "Geen controleerbare GitHub-test voor deze Eva-versie." }
    $run = $matching | Sort-Object -Property run_number, run_attempt, id -Descending | Select-Object -First 1
    if ($run.status -cne "completed" -or $run.conclusion -cne "success") {
        throw "De GitHub-test voor deze Eva-versie is nog niet groen."
    }
    Write-Host "Officiële GitHub-test $($run.id) is groen."
}

if ($PSBoundParameters.ContainsKey("CheckReleaseSha")) {
    if ($CheckSourceOnly) { throw "Gebruik één voorcontrole tegelijk." }
    Confirm-EvaRelease $CheckReleaseSha
    return
}

Write-Host ""
Write-Host "================================================================" -ForegroundColor Cyan
Write-Host "  Eva - 1-Klik Update & Herstart (GitHub -> WSL2 -> Services)" -ForegroundColor Cyan
Write-Host "================================================================" -ForegroundColor Cyan
Write-Host ""

function Resolve-WslDistro {
    param([string]$WslExe, [string]$Preferred)
    if ($Preferred) { return $Preferred }
    try {
        $raw = & $WslExe --list --quiet 2>$null
        if ($LASTEXITCODE -eq 0 -and $raw) {
            $distros = @($raw | ForEach-Object { ($_ -replace "`0", "").Trim() } | Where-Object { $_ -ne "" -and $_ -notmatch "^docker-desktop" })
            $ub = $distros | Where-Object { $_ -match "^Ubuntu" } | Select-Object -First 1
            if ($ub) { return $ub }
            if ($distros.Count -gt 0) { return $distros[0] }
        }
    } catch {}
    return ""
}

function Ensure-WslKeepalive {
    param([string]$WslExe, [string]$Distro)
    Remove-Item -Force (Join-Path $env:TEMP "eva-wsl-keepalive.vbs") -ErrorAction SilentlyContinue
    $running = Get-CimInstance Win32_Process -Filter "Name='wsl.exe'" -ErrorAction SilentlyContinue |
        Where-Object { $_.CommandLine -match "sleep\s+infinity" }
    if (-not $running) {
        $wslArgs = if ($Distro) { @("-d", $Distro, "-u", "root", "--", "sleep", "infinity") } else { @("-u", "root", "--", "sleep", "infinity") }
        Start-Process -WindowStyle Hidden -FilePath $WslExe -ArgumentList $wslArgs | Out-Null
    }
}

# 1. Validate and pin the Windows checkout before handing anything to WSL.
Write-Host "[1/3] Git-bron controleren..." -ForegroundColor Cyan
$gitCmd = Get-Command git -ErrorAction SilentlyContinue
if ($gitCmd -and (Test-Path (Join-Path $RepoRoot ".git"))) {
    Push-Location $RepoRoot
    try {
        $branch = & git symbolic-ref --quiet --short HEAD
        if ($LASTEXITCODE -ne 0 -or $branch -ne "main") {
            throw "De Windows-werkmap staat niet op main; bestanden blijven behouden."
        }
        $dirty = & git -c core.fsmonitor=false status --porcelain --untracked-files=normal
        if ($LASTEXITCODE -ne 0 -or $dirty) {
            throw "Lokale wijzigingen of nieuwe bestanden blijven behouden; gebruik een schone Windows-werkmap."
        }
        & git fetch --no-tags --quiet origin refs/heads/main:refs/remotes/origin/main
        if ($LASTEXITCODE -ne 0) { throw "GitHub-main kon niet veilig worden opgehaald." }
        $candidate = & git rev-parse --verify refs/remotes/origin/main
        if ($LASTEXITCODE -ne 0) { throw "De nieuwe Git-versie ontbreekt." }
        & git merge-base --is-ancestor HEAD $candidate
        if ($LASTEXITCODE -ne 0) { throw "Lokale en externe geschiedenis wijken af; lokale commits blijven behouden." }
        if ($CheckSourceOnly) {
            Write-Host "Git-voorcontrole geslaagd. Geen werkbestanden of WSL-services gewijzigd."
            return
        }
        Confirm-EvaRelease $candidate
        & git -c core.hooksPath=/dev/null -c core.fsmonitor=false merge --ff-only --no-overwrite-ignore --quiet $candidate
        if ($LASTEXITCODE -ne 0) { throw "Windows-werkmap kon niet zonder overschrijven worden bijgewerkt." }
        $winSha = (& git log -1 --oneline).Trim()
        Write-Host "      Windows-map staat op: $winSha" -ForegroundColor Green
    } finally {
        Pop-Location
    }
} elseif ($CheckSourceOnly) {
    throw "Geen Windows Git-werkmap beschikbaar voor de voorcontrole."
} else {
    Write-Host "      Geen Windows git-map; WSL2 controleert de geïnstalleerde werkmap." -ForegroundColor DarkCyan
}

# 2. Maak WSL2 wakker, werk de draaiende Eva-map (/opt/eva2 of /mnt/c/...) bij en herstart services
Write-Host ""
Write-Host "[2/3] WSL2 wakker maken, Eva bijwerken en services herstarten..." -ForegroundColor Cyan
$wslExe = Join-Path $env:SystemRoot "System32\wsl.exe"
if (-not (Test-Path $wslExe)) {
    throw "wsl.exe niet gevonden."
}
$distro = Resolve-WslDistro -WslExe $wslExe -Preferred $DistroName
$wslPrefix = if ($distro) { @("-d", $distro, "-u", "root", "--") } else { @("-u", "root", "--") }

Ensure-WslKeepalive -WslExe $wslExe -Distro $distro

$wslRepoPath = (& $wslExe @wslPrefix wslpath -a ($RepoRoot -replace "\\", "/")).Trim()
$wslRepoB64 = [Convert]::ToBase64String([System.Text.Encoding]::UTF8.GetBytes($wslRepoPath))
$updSh = @'
set -euo pipefail
WIN_REPO="$(printf '%s' '__WIN_REPO_B64__' | base64 -d)"
if [ -f "$WIN_REPO/deploy/appliance/update-eva.sh" ]; then
  source_script="$WIN_REPO/deploy/appliance/update-eva.sh"
elif [ -f /opt/eva2/deploy/appliance/update-eva.sh ]; then
  source_script=/opt/eva2/deploy/appliance/update-eva.sh
else
  echo "Geen Eva-updatescript gevonden." >&2
  exit 1
fi
if ! grep -Fq 'EVA_SAFE_FAST_FORWARD_V3' "$source_script"; then
  echo "De bronupdater mist de veilige Git-voorcontrole; er is niets geïnstalleerd." >&2
  exit 1
fi
staged="$(mktemp)"
trap 'rm -f -- "$staged"' EXIT
sed 's/\r$//' "$source_script" > "$staged"
bash "$staged" "$WIN_REPO"
'@.Replace("__WIN_REPO_B64__", $wslRepoB64).Replace("`r`n", "`n")

$updB64 = [Convert]::ToBase64String([System.Text.Encoding]::UTF8.GetBytes($updSh))
& $wslExe @wslPrefix bash -lc "echo $updB64 | base64 -d | bash"
if ($LASTEXITCODE -ne 0) {
    throw "Bijwerken in WSL2 is mislukt (code $LASTEXITCODE)."
}

# 3. Verifieer dat Eva op poort 8765 draait
Write-Host ""
Write-Host "[3/3] Wachten tot Eva op poort 8765 gereed is..." -ForegroundColor Cyan
$workingHost = ""
$wslIp = (((& $wslExe @wslPrefix hostname -I 2>$null) -join " ") -split "\s+")[0].Trim()
$candidates = @("127.0.0.1")
if ($wslIp -and $wslIp -ne "127.0.0.1") { $candidates += $wslIp }

for ($i = 0; $i -lt 30; $i++) {
    foreach ($h in $candidates) {
        try {
            $ping = Invoke-RestMethod -Uri "http://${h}:8765/internal/v1/appliance/ping" -TimeoutSec 2
            if ($ping.eva_appliance -eq $true) {
                $workingHost = $h
                break
            }
        } catch {}
    }
    if ($workingHost) { break }
    Start-Sleep -Seconds 1
}

if (-not $workingHost) {
    Write-Host "[!] Poort 8765 reageert niet na update. Recente logs:" -ForegroundColor Red
    & $wslExe @wslPrefix journalctl -u eva2-appliance-wizard.service -n 50 --no-pager
    exit 1
}

$openUrl = "http://${workingHost}:8765/"
Write-Host ""
Write-Host "================================================================" -ForegroundColor Green
Write-Host "  Eva is volledig bijgewerkt en actief op: $openUrl" -ForegroundColor Green
Write-Host "  Tip: druk in je browser even op Ctrl+F5 voor het nieuwste scherm." -ForegroundColor White
Write-Host "================================================================" -ForegroundColor Green
if (-not $NoBrowser) {
    Start-Process $openUrl
}
