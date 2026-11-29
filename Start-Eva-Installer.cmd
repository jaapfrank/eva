@echo off
chcp 65001 >nul
setlocal
title Eva Setup, Karakter ^& Contact Wizard
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0deploy\appliance\start-eva-wsl.ps1" %*
if errorlevel 1 (
    echo.
    echo [!] Starten van Eva gaf een melding. Lees de tekst hierboven.
    pause
    exit /b 1
)
