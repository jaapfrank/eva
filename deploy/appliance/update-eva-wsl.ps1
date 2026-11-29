param(
    [string]$DistroName = "",
    [switch]$NoBrowser
)

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path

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

# 1. Werk de lokale Windows-map bij naar de nieuwste origin/main (indien het een git-repo is en niet vuil met lokale dev-wijzigingen)
Write-Host "[1/3] Nieuwste versie ophalen van GitHub..." -ForegroundColor Cyan
$gitCmd = Get-Command git -ErrorAction SilentlyContinue
if ($gitCmd -and (Test-Path (Join-Path $RepoRoot ".git"))) {
    Push-Location $RepoRoot
    try {
        & git fetch origin main
        if ($LASTEXITCODE -eq 0) {
            $dirty = & git status --porcelain --untracked-files=no
            if (-not $dirty) {
                & git merge --ff-only origin/main 2>$null
                if ($LASTEXITCODE -ne 0) {
                    Write-Host "      Overschakelen op origin/main..." -ForegroundColor Yellow
                    & git checkout -f -B main origin/main
                }
            } else {
                Write-Host "      Lokale tracked wijzigingen gedetecteerd in $RepoRoot; Windows-werkmap wordt niet overschreven." -ForegroundColor Yellow
            }
            $winSha = (& git log -1 --oneline).Trim()
            Write-Host "      Windows-map staat op: $winSha" -ForegroundColor Green
        }
    } finally {
        Pop-Location
    }
} else {
    Write-Host "      Geen Windows git-map; WSL2 haalt rechtstreeks van GitHub op." -ForegroundColor DarkCyan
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
$updSh = @'
set -euo pipefail
WIN_REPO="__WIN_REPO__"
if [ -f "$WIN_REPO/deploy/appliance/update-eva.sh" ]; then
  sed 's/\r$//' "$WIN_REPO/deploy/appliance/update-eva.sh" > /usr/local/bin/update-eva
  chmod 0755 /usr/local/bin/update-eva
elif [ -f /opt/eva2/deploy/appliance/update-eva.sh ]; then
  sed 's/\r$//' /opt/eva2/deploy/appliance/update-eva.sh > /usr/local/bin/update-eva
  chmod 0755 /usr/local/bin/update-eva
fi
/usr/local/bin/update-eva "$WIN_REPO"
'@.Replace("__WIN_REPO__", $wslRepoPath).Replace("`r`n", "`n")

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
