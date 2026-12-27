@echo off
setlocal
title Eva Pauzeren
"%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe" -NoProfile -NonInteractive -File "%~dp0deploy\appliance\stop-eva-wsl.ps1"
exit /b %errorlevel%
