@echo off
chcp 65001 >nul
setlocal
title Eva - Maak Bootable USB-stick
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0build-eva-usb.ps1" -DownloadUbuntuIso -WriteUsbDrive
pause
