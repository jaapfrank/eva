param(
    [string]$DistroName = "",
    [switch]$NoBrowser
)

$ErrorActionPreference = "Stop"

$wslExe = Join-Path $env:SystemRoot "System32\wsl.exe"
if (-not (Test-Path $wslExe)) {
    throw "wsl.exe niet gevonden. Installeer eerst WSL2 via Installeer-Eva-Op-Nieuwe-Laptop.cmd."
}

. (Join-Path $PSScriptRoot 'eva-wsl-runtime.ps1')
$selectionPath = Join-Path $env:LOCALAPPDATA 'Eva\wsl-distro.txt'
$installedDistros = @(Get-EvaWslDistributions -WslExe $wslExe)
$distro = Resolve-EvaWslDistro -Installed $installedDistros -Preferred $DistroName -SelectionPath $selectionPath
$wslPrefix = @("-d", $distro, "-u", "root", "--")

Write-Host "Eva achtergrondomgeving wakker maken en openhouden..." -ForegroundColor Cyan
Start-EvaWslKeepalive -WslExe $wslExe -Distro $distro

Write-Host "Eva-services controleren en starten..." -ForegroundColor Cyan
$startSh = @'
set -e
for retired_svc in eva2-local-gateway.service eva2-local-telegram.service; do
  if systemctl is-active --quiet "$retired_svc" 2>/dev/null || [ -f "/etc/systemd/system/$retired_svc" ]; then
    systemctl stop "$retired_svc" 2>/dev/null || true
    systemctl disable "$retired_svc" 2>/dev/null || true
    rm -f "/etc/systemd/system/$retired_svc"
    systemctl daemon-reload 2>/dev/null || true
  fi
done
systemctl reset-failed eva2-local-core.service eva2-local-worker.service eva2-local-owner.service 2>/dev/null || true
for svc in \
  eva2-local-model-lease.service \
  eva2-appliance-wizard.service \
  eva2-local-core.service \
  eva2-local-worker.service \
  eva2-local-owner.service; do
  if [ "$svc" = eva2-local-worker.service ] && ! grep -qx 'EVA_DELEGATED_WORK_ENABLED=true' /var/lib/eva2-local/runtime.env 2>/dev/null; then
    continue
  fi
  if systemctl list-unit-files "$svc" --no-legend 2>/dev/null | grep -q "$svc"; then
    systemctl start "$svc" 2>/dev/null || true
  fi
done
if ! systemctl show -p ExecStart --value eva2-local-model-lease.service 2>/dev/null | grep -q "eva-edge-rs"; then
  for legacy_svc in eva2-local-hindsight-lease.service eva2-local-hindsight-starter.service; do
    if [ -f "/etc/systemd/system/$legacy_svc" ]; then
      systemctl start "$legacy_svc" 2>/dev/null || true
    fi
  done
fi
systemctl is-active eva2-appliance-wizard.service || systemctl restart eva2-appliance-wizard.service
'@ -replace "`r`n", "`n"
$b64 = [Convert]::ToBase64String([System.Text.Encoding]::UTF8.GetBytes($startSh))
& $wslExe @wslPrefix bash -lc "echo $b64 | base64 -d | bash" | Out-Null
if ($LASTEXITCODE -ne 0) { throw "Eva kon niet starten in $distro (code $LASTEXITCODE)." }

Write-Host "Wachten tot Eva op poort 8765 gereed is..." -ForegroundColor Cyan
$workingHost = ""
$wslIp = (((& $wslExe @wslPrefix hostname -I 2>$null) -join " ") -split "\s+")[0].Trim()
$candidates = @("127.0.0.1")
if ($wslIp -and $wslIp -ne "127.0.0.1") { $candidates += $wslIp }

for ($i = 0; $i -lt 30; $i++) {
    foreach ($h in $candidates) {
        try {
            $ping = Invoke-RestMethod -Uri "http://${h}:8765/internal/v1/appliance/ping" -TimeoutSec 2
            if ($ping.eva_appliance -eq $true -and $ping.phase -ne "bootstrapping") {
                $workingHost = $h
                break
            }
        } catch {}
    }
    if ($workingHost) { break }
    Start-Sleep -Seconds 1
}

if (-not $workingHost) {
    Write-Host "[!] Eva reageert nog niet op poort 8765. Recente logs:" -ForegroundColor Red
    & $wslExe @wslPrefix journalctl -u eva2-appliance-wizard.service -n 40 --no-pager
    exit 1
}

Save-EvaWslDistro -Distro $distro -SelectionPath $selectionPath
try {
    $startupDir = [Environment]::GetFolderPath("Startup")
    if ($startupDir -and (Test-Path $startupDir) -and $PSCommandPath) {
        $startupCmd = Join-Path $startupDir "Start-Eva-Always-On.cmd"
        $content = "@echo off`r`npowershell.exe -NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$PSCommandPath`" -NoBrowser`r`n"
        Set-Content -Path $startupCmd -Value $content -Encoding Ascii -Force
    }
} catch {}
$openUrl = "http://${workingHost}:8765/"
try {
    $pairUrl = (& $wslExe @wslPrefix python3 -c "import pathlib; p=pathlib.Path('/var/lib/eva2-appliance/pairing-link.private.txt'); lines=p.read_text(encoding='utf-8').splitlines() if p.is_file() else []; hits=[l.split('=',1)[1].strip() for l in lines if l.startswith('local_url=')] + [l.strip() for l in lines if l.startswith('http')]; print(hits[0] if hits else '')" 2>$null | Select-Object -First 1)
    if ($pairUrl -and $pairUrl.Trim().StartsWith("http")) {
        $openUrl = $pairUrl.Trim()
    }
} catch {}

Write-Host "[OK] Eva is actief en bereikbaar op: $openUrl" -ForegroundColor Green
if (-not $NoBrowser) {
    Start-Process $openUrl
}
