$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'eva-wsl-runtime.ps1')
$selection = Join-Path $env:LOCALAPPDATA 'Eva\wsl-distro.txt'
Stop-EvaWslDistro -WslExe (Join-Path $env:SystemRoot 'System32\wsl.exe') -SelectionPath $selection
