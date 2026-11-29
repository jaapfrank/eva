@echo off
setlocal
title Eva — 1-Klik Update ^& Herstart
echo ========================================================
echo   Eva bijwerken naar de nieuwste versie vanaf GitHub...
echo ========================================================
echo.

pushd "%~dp0"
where git >nul 2>nul
if %errorlevel%==0 (
    echo [1/3] Nieuwste code ophalen van GitHub...
    git fetch origin main
    git merge --ff-only origin/main
    if errorlevel 1 (
        echo      Fast-forward lukte niet direct; overschakelen op origin/main...
        git checkout -B main origin/main
    )
) else (
    echo [1/3] Git via WSL2 uitvoeren...
    wsl.exe -u root -e bash -lc "cd \"$(wslpath '%~dp0')\" && git fetch origin main && (git merge --ff-only origin/main || git checkout -B main origin/main)"
)
popd

echo.
echo [2/3] WSL2 wakker maken, /opt/eva2 bijwerken en services herstarten...
powershell.exe -NoProfile -WindowStyle Hidden -Command "if (-not (Get-CimInstance Win32_Process -Filter \"Name='wsl.exe'\" | Where-Object { $_.CommandLine -match 'sleep infinity' })) { Start-Process -FilePath 'wsl.exe' -ArgumentList '-u','root','--','sleep','infinity' -WindowStyle Hidden }"

wsl.exe -u root -e bash -lc "REPO_PATH=$(wslpath '%~dp0' | sed 's:/*$::'); sed 's/\r$//' \"$REPO_PATH/deploy/appliance/update-eva.sh\" > /usr/local/bin/update-eva && chmod 0755 /usr/local/bin/update-eva && /usr/local/bin/update-eva \"$REPO_PATH\""
if errorlevel 1 (
    echo.
    echo [!] Bijwerken in WSL2 gaf een foutmelding. Lees de melding hierboven.
    pause
    exit /b 1
)

echo.
echo [3/3] Wachten tot Eva op poort 8765 gereed is...
for /l %%i in (1,1,25) do (
  curl.exe -fsS --max-time 2 http://127.0.0.1:8765/internal/v1/appliance/ping >nul 2>nul && goto :ready
  timeout /t 1 /nobreak >nul
)

:ready
echo.
echo Eva is volledig bijgewerkt! Browser openen...
start "" "http://127.0.0.1:8765/"
timeout /t 2 >nul
