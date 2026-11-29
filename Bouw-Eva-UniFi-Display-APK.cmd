@echo off
chcp 65001 >nul
setlocal
title Eva UniFi Connect Display APK Builder
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0deploy\appliance\build-unifi-apk-wsl.ps1" %*
if errorlevel 1 (
    echo.
    echo [!] Bouwen mislukt. Zorg dat WSL2 en Docker actief zijn.
    pause
    exit /b 1
)
pause
