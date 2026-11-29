@echo off
chcp 65001 >nul
setlocal
title Eva - 1-Klik Update ^& Herstart
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0deploy\appliance\update-eva-wsl.ps1" %*
if errorlevel 1 (
    echo.
    echo [!] Bijwerken gaf een foutmelding. Lees de melding hierboven.
    pause
    exit /b 1
)
ping -n 3 127.0.0.1 >nul
