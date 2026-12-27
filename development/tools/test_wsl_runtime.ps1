# Experimental capability check, not an Eva setup or a release requirement.
param([switch]$ProvisionOnly, [switch]$NetworkOnly, [switch]$InstallOnly, [switch]$VerifyOnly)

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

function Set-FreshRunnerNetwork {
    # The hosted Windows Server image is not the Windows 11 mirrored-networking target.
    # Keep the test guest on NAT and prove package DNS before running the production installer.
    $cfgPath = Join-Path $env:USERPROFILE '.wslconfig'
    if (Test-Path -LiteralPath $cfgPath) { throw 'Unexpected existing configuration on fresh CI runner.' }
    [System.IO.File]::WriteAllText($cfgPath, "[wsl2]`nvmIdleTimeout=-1`nnetworkingMode=nat`ndnsTunneling=true`nautoProxy=false`n")
    Invoke-VerifiedWsl @('--shutdown')
    foreach ($mirror in @('archive.ubuntu.com', 'security.ubuntu.com')) {
        Resolve-DnsName -Name $mirror -DnsOnly -QuickTimeout -ErrorAction Stop | Out-Null
        Invoke-Ubuntu @('/usr/bin/timeout', '12', '/usr/bin/getent', 'ahostsv4', $mirror) | Out-Null
    }
    Write-Output 'Ubuntu package mirror DNS works from the disposable NAT WSL guest.'
    "EVA_CI_WSL_NETWORK_READY=$env:GITHUB_RUN_ID" | Out-File -LiteralPath $env:GITHUB_ENV -Encoding utf8 -Append
}

function Install-FreshEva {

    $expected = (& git.exe rev-parse --verify HEAD | Out-String).Trim()
    if ($LASTEXITCODE -ne 0 -or $expected -cnotmatch '^[a-f0-9]{40}$') {
        throw 'Missing exact CI Git checkout.'
    }
    # The disposable checkout may be detached. The production installer reads local main.
    & git.exe update-ref refs/heads/main $expected
    if ($LASTEXITCODE -ne 0) { throw 'Could not pin fixture main to the exact CI commit.' }
    $root = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
    $installer = Join-Path $root 'deploy\appliance\install-eva-wsl.ps1'
    & powershell.exe -NoProfile -File $installer -DistroName $distro -SkipFirewall -NoBrowser
    if ($LASTEXITCODE -ne 0) { throw "Production installer failed ($LASTEXITCODE)." }
    "EVA_CI_FRESH_INSTALL_SHA=$expected" | Out-File -LiteralPath $env:GITHUB_ENV -Encoding utf8 -Append
}

function Get-EvaCiKeeper {
    param([int]$DisconnectPid = 0)
    $mode = if ($DisconnectPid -gt 1) { "disconnect $DisconnectPid" } else { 'inspect' }
    # Verify both the kernel lock and the actual holder, never arbitrary command-line text.
    $probe = @'
import os
from pathlib import Path
import select
import signal
import sys

def holder():
    lock = Path('/run/eva2-wsl-keepalive.lock').stat()
    owners = []
    for line in Path('/proc/locks').read_text().splitlines():
        fields = line.split()
        if fields[1:4] != ['FLOCK', 'ADVISORY', 'WRITE']:
            continue
        major, minor, inode = fields[5].split(':')
        if (int(major, 16), int(minor, 16), int(inode)) == (os.major(lock.st_dev), os.minor(lock.st_dev), lock.st_ino):
            owners.append(int(fields[4]))
    if len(owners) != 1:
        raise SystemExit('Expected one locked Eva keepalive.')
    return owners[0]

pid = holder()
# Pin the process before checking ownership again, even if a PID is recycled.
fd = os.pidfd_open(pid)
if (holder() != pid or not Path(f'/proc/{pid}/exe').samefile('/usr/bin/sleep')
        or Path(f'/proc/{pid}/cmdline').read_bytes() != b'/usr/bin/sleep\0infinity\0'):
    raise SystemExit('Wrong keepalive process.')
if sys.argv[1] == 'disconnect':
    if pid != int(sys.argv[2]):
        raise SystemExit('Unexpected keeper replacement.')
    signal.pidfd_send_signal(fd, signal.SIGTERM)
    poll = select.poll()
    poll.register(fd, select.POLLIN)
    if not poll.poll(5000):
        raise SystemExit('The test keepalive did not exit.')
print(pid)
'@
    $encoded = [Convert]::ToBase64String([Text.Encoding]::ASCII.GetBytes($probe))
    $holder = (Invoke-Ubuntu @('/bin/sh', '-c', "echo $encoded | base64 -d | /usr/bin/python3 -I - $mode") | Out-String).Trim()
    if ($holder -notmatch '^[1-9][0-9]*$') { throw 'No unique Eva keepalive PID.' }
    return $holder
}

function Confirm-EvaCiRecovery {
    param([hashtable]$PairedOptions)
    # This is the disposable Ubuntu just provisioned and installed in this job.
    if ($env:GITHUB_ACTIONS -cne 'true' -or $env:RUNNER_ENVIRONMENT -cne 'github-hosted' -or
        -not $env:GITHUB_RUN_ID -or $env:EVA_CI_WSL_READY -cne $env:GITHUB_RUN_ID -or
        $env:EVA_CI_WSL_NETWORK_READY -cne $env:GITHUB_RUN_ID -or $distro -cne 'Ubuntu-24.04') {
        throw 'Refusing a restart outside the freshly provisioned GitHub guest.'
    }
    $selection = Join-Path $env:LOCALAPPDATA 'Eva\wsl-distro.txt'
    if ([IO.File]::ReadAllText($selection).Trim() -cne $distro) { throw 'Installed distribution was not saved.' }
    Get-EvaCiKeeper | Out-Null
    $root = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
    $start = Join-Path $root 'deploy\appliance\start-eva-wsl.ps1'
    Invoke-VerifiedWsl @('--terminate', $distro)
    $running = ((Invoke-VerifiedWsl @('--list', '--running', '--quiet')) | Out-String).Replace([string][char]0, '')
    if (($running -split '\r?\n' | ForEach-Object { $_.Trim() }) -contains $distro) {
        throw 'The test guest did not stop.'
    }

    $previous = $null
    foreach ($attempt in 1, 2) {
        # No distro argument. Production startup must find the installed guest.
        # Keep the pairing link printed by the launcher out of the workflow log.
        & powershell.exe -NoProfile -NonInteractive -File $start -NoBrowser *> $null
        if ($LASTEXITCODE -ne 0) { throw "Production launch $attempt failed." }
        Start-Sleep -Seconds 12
        # A Linux probe would wake the guest: check Windows HTTP first.
        if ((Invoke-WebRequest @PairedOptions).StatusCode -ne 200) { throw 'Lost the paired HTTP session.' }
        $holder = Get-EvaCiKeeper
        if ($previous -and $previous -cne $holder) { throw 'Repeated launch replaced the active keepalive.' }
        $previous = $holder
    }
    Write-Output 'Disposable WSL2 guest recovered. Two Windows launches retained pairing and one lock holder.'

    # Exercise the actual sign-in command after losing only its Linux keeper.
    # This runs solely in the disposable, already paired GitHub guest above.
    $auto = Join-Path ([Environment]::GetFolderPath('Startup')) 'Start-Eva-Always-On.cmd'
    $expectedCommand = 'powershell.exe -NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File "' + $start + '" -NoBrowser'
    $lines = [IO.File]::ReadAllLines($auto)
    if (($lines -join "`n").Trim() -cne ("@echo off`n" + $expectedCommand)) {
        throw 'Unexpected Windows startup command.'
    }
    if ((Get-EvaCiKeeper -DisconnectPid $previous) -cne $previous) { throw 'Unexpected keeper replacement.' }
    & $auto *> $null
    if ($LASTEXITCODE -ne 0) { throw 'The registered startup command failed after connection loss.' }
    Start-Sleep -Seconds 12
    if ((Invoke-WebRequest @PairedOptions).StatusCode -ne 200) { throw 'Lost pairing after keeper loss.' }
    Get-EvaCiKeeper | Out-Null
    Write-Output 'After keeper loss the Windows startup command restored one lock holder and retained pairing.'

    # Also exercise the actual stop entry point. Query the Windows list twice
    # without entering the guest. The second pause must not start it again.
    $stop = Join-Path $root 'Stop-Eva.cmd'
    foreach ($attempt in 1, 2) {
        & $stop
        if ($LASTEXITCODE -ne 0) { throw "Production pause $attempt failed." }
        Start-Sleep -Seconds 5
        $running = ((Invoke-VerifiedWsl @('--list', '--running', '--quiet')) | Out-String).Replace([string][char]0, '')
        if (($running -split '\r?\n' | ForEach-Object { $_.Trim() }) -contains $distro) {
            throw 'The paused Eva guest is running.'
        }
    }
    & powershell.exe -NoProfile -NonInteractive -File $start -NoBrowser *> $null
    if ($LASTEXITCODE -ne 0) { throw 'Windows resume after pause failed.' }
    Start-Sleep -Seconds 12
    if ((Invoke-WebRequest @PairedOptions).StatusCode -ne 200) { throw 'Lost pairing after pause.' }
    Get-EvaCiKeeper | Out-Null
    Write-Output 'Two explicit pauses left the guest down. Windows resumed with pairing and one keeper.'
}

function Confirm-FreshEva {
    $expected = $env:EVA_CI_FRESH_INSTALL_SHA
    if ($expected -cnotmatch '^[a-f0-9]{40}$') { throw 'No successful installer receipt in this run.' }
    # The installer has exited in a separate Actions step; do not wake WSL
    # from this step until the Windows HTTP request has succeeded.
    Start-Sleep -Seconds 10

    $prefix = 'http://127.0.0.1:8765'
    $ping = Invoke-RestMethod -Uri "$prefix/internal/v1/appliance/ping" -NoProxy -TimeoutSec 5
    if ($ping.eva_appliance -ne $true -or -not $ping.phase -or $ping.phase -eq 'bootstrapping') {
        throw 'The post-installer Windows request did not reach the running Wizard.'
    }
    $proof = (Invoke-Ubuntu @('/usr/bin/curl', '--fail', '--silent', '--max-time', '5',
        "$prefix/internal/v1/runtime/source-commit") | Out-String).Trim()
    if ($proof -cne $expected) { throw 'Wizard is not serving from the exact tested Git commit.' }
    Write-Output 'Fresh Eva install finished; Windows can reach the Wizard and its exact source SHA.'

    $pair = @(Invoke-Ubuntu @('/usr/bin/cat', '/var/lib/eva2-appliance/pairing-link.private.txt'))
    $match = [regex]::Match([string]$pair[0], '^[^=]+=(?<Code>[A-Z0-9-]+)$')
    if (-not $match.Success) { throw 'The fresh Wizard did not create an isolated pairing code.' }
    $code = $match.Groups['Code'].Value
    Write-Output "::add-mask::$code"
    $body = ConvertTo-Json -Compress @{code=$code}
    $opts = @{Uri="$prefix/internal/v1/appliance/pair";NoProxy=$true;TimeoutSec=5
        Method='Post';ContentType='application/json';Body=$body;SessionVariable='Paired'}
    $result = Invoke-WebRequest @opts
    if ($result.StatusCode -ne 204) { throw 'Pairing fixture was not accepted.' }
    $opts = @{Uri="$prefix/beheer";NoProxy=$true;TimeoutSec=5;MaximumRedirection=0;WebSession=$Paired}
    $before = Invoke-WebRequest @opts
    if ($before.StatusCode -ne 200) { throw 'The paired Windows session did not reach local management.' }
    Invoke-Ubuntu @('/usr/bin/systemctl', 'restart', 'eva2-appliance-wizard.service')
    $after = $false
    for ($i = 0; $i -lt 12 -and -not $after; $i++) {
        try {
            $response = Invoke-WebRequest @opts
            $after = ($response.StatusCode -eq 200)
        } catch { Start-Sleep -Seconds 1 }
    }
    if (-not $after) { throw 'Wizard restart did not recover the already paired Windows session.' }
    Write-Output 'The paired Windows session survived a real WSL Wizard service restart.'
    Confirm-EvaCiRecovery -PairedOptions $opts
}

if ($ProvisionOnly) {
    if (-not $env:GITHUB_ENV -or -not $env:GITHUB_RUN_ID) {
        throw 'Missing isolated workflow state.'
    }
    Invoke-VerifiedWsl @('--version')
    $existing = ((& $wsl --list --quiet 2>$null) | Out-String).Replace([string][char]0, '')
    if (($existing -split '\r?\n' | ForEach-Object { $_.Trim() }) -contains $distro) {
        throw 'Refusing to modify an existing distribution.'
    }
    Invoke-VerifiedWsl @('--set-default-version', '2')
    Invoke-VerifiedWsl @('--install', '-d', $distro, '--web-download', '--no-launch')
    "EVA_CI_WSL_READY=$env:GITHUB_RUN_ID" | Out-File -LiteralPath $env:GITHUB_ENV -Encoding utf8 -Append
    return
}
if ($env:EVA_CI_WSL_READY -cne $env:GITHUB_RUN_ID -or -not $env:GITHUB_RUN_ID) {
    throw 'The Ubuntu distribution was not provisioned by this workflow.'
}
if ($NetworkOnly) { Set-FreshRunnerNetwork; return }
if ($InstallOnly -or $VerifyOnly) {
    if ($env:EVA_CI_WSL_NETWORK_READY -cne $env:GITHUB_RUN_ID) { throw 'No verified runner NAT and DNS receipt.' }
    if ($InstallOnly) { Install-FreshEva } else { Confirm-FreshEva }
    return
}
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
