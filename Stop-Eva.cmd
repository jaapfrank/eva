@echo off
chcp 65001 >nul
setlocal
title Eva Pauzeren
echo Eva WSL2-achtergrondomgeving netjes afsluiten om geheugen vrij te maken...
wsl.exe --shutdown
echo Eva is gepauzeerd. Start opnieuw via Start-Eva-Installer.cmd.
ping -n 3 127.0.0.1 >nul
