param(
    [string]$DistroName = ""
)

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
$ApkDirWin = Join-Path $RepoRoot "deploy\unifi-display-apk"
$ApkOutWin = Join-Path $ApkDirWin "eva-unifi-connect-display.apk"

Write-Host ""
Write-Host "================================================================" -ForegroundColor Cyan
Write-Host "  Eva Hoofdscherm APK bouwen voor UniFi Connect Display (21.5 inch)" -ForegroundColor Cyan
Write-Host "================================================================" -ForegroundColor Cyan
Write-Host ""

$wslExe = Join-Path $env:SystemRoot "System32\wsl.exe"
if (-not (Test-Path $wslExe)) {
    throw "wsl.exe niet gevonden. Zorg dat WSL2 en Docker actief zijn."
}

$wslPrefix = if ($DistroName) { @("-d", $DistroName, "-u", "root", "--") } else { @("-u", "root", "--") }
$apkDirWsl = (& $wslExe @wslPrefix wslpath -a ($ApkDirWin -replace "\\", "/")).Trim()

$buildSh = @'
set -euo pipefail
cd "__APK_DIR__"
sed -i 's/\r$//' build-apk.sh
chmod +x build-apk.sh
bash ./build-apk.sh
'@.Replace("__APK_DIR__", $apkDirWsl).Replace("`r`n", "`n")

$b64 = [Convert]::ToBase64String([System.Text.Encoding]::UTF8.GetBytes($buildSh))
& $wslExe @wslPrefix bash -lc "echo $b64 | base64 -d | bash"
if ($LASTEXITCODE -ne 0) {
    throw "Bouwen mislukt (code $LASTEXITCODE). Zorg dat WSL2 en Docker actief zijn."
}

Write-Host ""
Write-Host "[OK] Het bestand staat klaar in:" -ForegroundColor Green
Write-Host "     $ApkOutWin" -ForegroundColor White
if (Test-Path $ApkOutWin) {
    Start-Process explorer.exe -ArgumentList "/select,`"$ApkOutWin`""
}
