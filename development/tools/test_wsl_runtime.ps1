# Experimental capability check, not an Eva setup or a release requirement.
$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $false
if ($env:GITHUB_ACTIONS -cne 'true' -or $env:RUNNER_ENVIRONMENT -cne 'github-hosted') {
    throw 'This probe can only run on a disposable GitHub-hosted Windows runner.'
}
$wsl = Join-Path $env:SystemRoot 'System32\wsl.exe'
$distro = 'Ubuntu-24.04'
function Invoke-VerifiedWsl {
    param([string[]]$Arguments)
    & $wsl @Arguments
    if ($LASTEXITCODE -ne 0) { throw "WSL command failed with exit $LASTEXITCODE." }
}
function Invoke-Ubuntu {
    param([string[]]$Arguments)
    Invoke-VerifiedWsl (@('-d', $distro, '-u', 'root', '--exec') + $Arguments)
}
function Get-PidOne {
    (Invoke-Ubuntu @('/usr/bin/ps', '-p', '1', '-o', 'comm=') | Out-String).Trim()
}
function Get-WslConfigHash {
    $path = Join-Path $env:USERPROFILE '.wslconfig'
    if (Test-Path -LiteralPath $path) { (Get-FileHash -LiteralPath $path).Hash }
}

Invoke-VerifiedWsl @('--version')
$existing = ((& $wsl --list --quiet 2>$null) | Out-String).Replace([string][char]0, '')
if (($existing -split '\r?\n' | ForEach-Object { $_.Trim() }) -contains $distro) {
    throw 'Refusing to modify an existing distribution.'
}
Invoke-VerifiedWsl @('--set-default-version', '2')
Invoke-VerifiedWsl @('--install', '-d', $distro, '--web-download', '--no-launch')
$kernel = (Invoke-Ubuntu @('/usr/bin/uname', '-r') | Out-String).Trim()
$os = Invoke-Ubuntu @('/usr/bin/cat', '/etc/os-release')
if ($kernel -notmatch 'WSL2' -or $os -notcontains 'VERSION_ID="24.04"') {
    throw 'Ubuntu 24.04 did not boot on a WSL2 kernel.'
}
Write-Output 'Ubuntu 24.04 booted under WSL2.'

if ((Get-PidOne) -cne 'systemd') {
    $cfg = [Convert]::ToBase64String([Text.Encoding]::ASCII.GetBytes("[boot]`nsystemd=true`n"))
    Invoke-Ubuntu @('/bin/sh', '-c', "echo $cfg | base64 -d > /etc/wsl.conf")
    Invoke-VerifiedWsl @('--terminate', $distro)
}
if ((Get-PidOne) -cne 'systemd') { throw 'WSL did not start systemd as PID 1.' }
Write-Output 'systemd confirmed as PID 1.'

$receipt = 'eva-wsl-' + [guid]::NewGuid().ToString('N')
Invoke-Ubuntu @('/bin/sh', '-c', "mkdir -p /tmp/eva-wsl-probe && echo $receipt > /tmp/eva-wsl-probe/receipt.txt")
$service = Start-Process -FilePath $wsl -ArgumentList @('-d', $distro, '-u', 'root', '--exec',
    '/usr/bin/python3', '-m', 'http.server', '18765', '--bind', '127.0.0.1',
    '--directory', '/tmp/eva-wsl-probe') -PassThru -NoNewWindow
try {
    $received = $false
    for ($i = 0; $i -lt 12 -and -not $received; $i++) {
        try {
            $reply = Invoke-WebRequest -Uri 'http://127.0.0.1:18765/receipt.txt' -NoProxy -TimeoutSec 2
            $body = if ($reply.Content -is [byte[]]) { [Text.Encoding]::UTF8.GetString($reply.Content) } else { [string]$reply.Content }
            $received = ($reply.StatusCode -eq 200 -and $body.Trim() -ceq $receipt)
        } catch { Write-Output "Windows probe not ready: $($_.Exception.Message)" }
        if (-not $received) { Start-Sleep -Seconds 1 }
    }
    if (-not $received) { throw 'Windows could not read the probe from the WSL localhost service.' }
    Write-Output 'Windows reached a real Ubuntu WSL2 localhost service.'

    # Test the production guard with a synthetic existing path, not a real installation.
    Invoke-Ubuntu @('/bin/sh', '-c', "mkdir /opt/eva2 && echo $receipt > /opt/eva2/fixture-receipt")
    $before = Get-WslConfigHash
    $root = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
    $installer = Join-Path $root 'deploy\appliance\install-eva-wsl.ps1'
    $result = & powershell.exe -NoProfile -File $installer -DistroName $distro -SkipFirewall -NoBrowser 2>&1
    $exitCode = $LASTEXITCODE
    if ($exitCode -eq 0 -or ($result | Out-String) -notmatch 'Eva staat al in /opt/eva2') {
        throw 'The Windows installer did not refuse the synthetic existing installation.'
    }
    $preserved = (Invoke-Ubuntu @('/usr/bin/cat', '/opt/eva2/fixture-receipt') | Out-String).Trim()
    if ($preserved -cne $receipt -or (Get-WslConfigHash) -cne $before) {
        throw 'An existing installation or the Windows WSL configuration was modified.'
    }
    Write-Output 'Production Windows installer refused an existing WSL2 path and preserved its files and config.'
} finally {
    if (-not $service.HasExited) { Stop-Process -Id $service.Id }
    & $wsl --terminate $distro
}
