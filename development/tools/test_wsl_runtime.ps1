# Experimental capability check, not an Eva setup or a release requirement.
param([switch]$ProvisionOnly, [switch]$NetworkOnly, [switch]$InstallOnly, [switch]$VerifyOnly, [switch]$PrepareNat, [switch]$ActivateCore)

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

function Prepare-FreshRunnerNetwork {
    # Apply NAT before installing or starting the disposable guest. Changing
    # .wslconfig after provisioning can require a VM shutdown that hangs on CI.
    $cfgPath = Join-Path $env:USERPROFILE '.wslconfig'
    if (Test-Path -LiteralPath $cfgPath) { throw 'Unexpected existing configuration on fresh CI runner.' }
    [System.IO.File]::WriteAllText($cfgPath, "[wsl2]`nvmIdleTimeout=-1`nnetworkingMode=nat`ndnsTunneling=true`nautoProxy=false`n")
    Write-Output 'Configured runner-only NAT before provisioning Ubuntu.'
}

function Invoke-BoundedNetworkProbe {
    param([string]$File, [string[]]$Arguments, [string]$Description, [int]$Seconds = 25)
    $info = [System.Diagnostics.ProcessStartInfo]::new($File)
    $info.UseShellExecute = $false
    foreach ($arg in $Arguments) { $info.ArgumentList.Add($arg) }
    $process = [System.Diagnostics.Process]::Start($info)
    if (-not $process) { throw "Could not start network probe: $Description" }
    try {
        if (-not $process.WaitForExit($Seconds * 1000)) {
            try { $process.Kill($true) } catch { }
            throw "Network probe exceeded $Seconds seconds: $Description"
        }
        if ($process.ExitCode -ne 0) { throw "Network probe failed: $Description (exit $($process.ExitCode))." }
    } finally { $process.Dispose() }
}

function Confirm-FreshRunnerNetwork {
    $prepared = $env:EVA_CI_WSL_NAT_PREPARED
    if ($prepared -cne $env:GITHUB_RUN_ID -or -not $prepared) {
        throw 'Runner NAT was not prepared before provisioning.'
    }
    $pwsh = (Get-Process -Id $PID).Path
    foreach ($mirror in @('archive.ubuntu.com', 'security.ubuntu.com')) {
        Write-Output "Checking Windows package DNS: $mirror"
        $command = "Resolve-DnsName -Name '$mirror' -Type A -DnsOnly -QuickTimeout -ErrorAction Stop | Out-Null"
        $encoded = [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($command))
        Invoke-BoundedNetworkProbe -File $pwsh -Arguments @('-NoProfile','-EncodedCommand',$encoded) -Description "Windows DNS for $mirror"
        Write-Output "Checking Ubuntu package DNS: $mirror"
        Invoke-BoundedNetworkProbe -File $wsl -Arguments @('-d',$distro,'-u','root','--exec',
            '/usr/bin/timeout','12','/usr/bin/getent','ahostsv4',$mirror) -Description "Ubuntu DNS for $mirror"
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
    if ($ActivateCore) { Confirm-ConfiguredCore -Prefix $prefix -Expected $expected -Session $Paired }
}
function Confirm-ConfiguredCore {
    param([string]$Prefix, [string]$Expected, [Microsoft.PowerShell.Commands.WebRequestSession]$Session)

    $fixture = '/opt/eva2/development/tools/wsl_core_fixture.py'
    Invoke-Ubuntu @('/usr/bin/systemd-run', '--quiet', '--unit=eva-ci-wsl-provider',
        '--property=RuntimeMaxSec=720', '--setenv=EVA_WSL_CORE_FIXTURE=isolated-github-ci',
        '/usr/bin/python3', $fixture, 'serve')
    $fixtureBase = 'http://127.0.0.1:18089'
    Invoke-Ubuntu @('/usr/bin/curl', '--fail', '--silent', '--retry', '4', '--retry-connrefused',
        '--max-time', '3', "$fixtureBase/health") | Out-Null
    $override = [Convert]::ToBase64String([Text.Encoding]::ASCII.GetBytes(
        "[Service]`nEnvironment=EVA_HINDSIGHT_URL=$fixtureBase`n"))
    $drop = '/etc/systemd/system/eva2-appliance-wizard.service.d'
    Invoke-Ubuntu @('/bin/sh', '-c', "mkdir -p $drop && echo $override | base64 -d > $drop/95-isolated-ci.conf")
    Invoke-Ubuntu @('/usr/bin/systemctl', 'daemon-reload')
    Invoke-Ubuntu @('/usr/bin/systemctl', 'restart', 'eva2-appliance-wizard.service')
    $wizardReady = $false
    for ($i = 0; $i -lt 12 -and -not $wizardReady; $i++) {
        try {
            $ping = Invoke-RestMethod -Uri "$Prefix/internal/v1/appliance/ping" -NoProxy -TimeoutSec 3
            $wizardReady = ($ping.eva_appliance -eq $true)
        } catch { Start-Sleep -Seconds 1 }
    }
    if (-not $wizardReady) { throw 'Wizard did not restart with the isolated Hindsight endpoint.' }

    $request = @{NoProxy=$true;WebSession=$Session;Method='Post';ContentType='application/json'
        Headers=@{Origin=$Prefix;Accept='application/json'}}
    $model = ConvertTo-Json -Compress @{kind='openai_compatible';label='Isolated WSL model'
        model='eva-wsl-fixture';endpoint="$fixtureBase/v1"}
    $selection = Invoke-RestMethod @request -Uri "$Prefix/internal/v1/appliance/model/api" -TimeoutSec 20 -Body $model
    if ($selection.ok -ne $true -or -not $selection.connection_id) {
        throw 'Normal Wizard model probe and selection did not succeed.'
    }
    Write-Output 'Wizard selected the loopback API model using its ordinary live probe.'
    $apply = Invoke-RestMethod @request -Uri "$Prefix/internal/v1/appliance/apply" -TimeoutSec 420 -Body '{}'
    if ($apply.ok -ne $true -or $apply.restart_requested -ne $true) {
        $summary = ($apply.steps | ForEach-Object { "$($_.step):$($_.status)" }) -join ', '
        Invoke-Ubuntu @('/usr/bin/systemctl', 'show', '-p', 'ActiveState', '-p', 'UnitFileState',
            '-p', 'Result', 'eva2-local-core.service', 'eva2-local-owner.service')
        throw "Ordinary Wizard apply did not start native Core. Steps: $summary"
    }
    foreach ($phase in @('containers', 'database', 'authority', 'core_restart')) {
        if (-not ($apply.steps | Where-Object { $_.step -ceq $phase -and $_.status -ceq 'ok' })) {
            throw "Ordinary Wizard apply did not complete the step: $phase."
        }
    }
    Write-Output 'Wizard applied the native PostgreSQL schema, owner binding and real Core service.'
    Invoke-Ubuntu @('/usr/bin/curl', '--fail', '--silent', '--retry', '15', '--retry-connrefused',
        '--retry-delay', '2', '--max-time', '5', 'http://127.0.0.1:44710/readyz') | Out-Null
    foreach ($unit in @('eva2-local-core.service','eva2-local-owner.service')) {
        Invoke-Ubuntu @('/usr/bin/systemctl', 'is-enabled', '--quiet', $unit)
        Invoke-Ubuntu @('/usr/bin/systemctl', 'is-active', '--quiet', $unit)
    }
    $coreSha = (Invoke-Ubuntu @('/usr/bin/curl', '--fail', '--silent', '--max-time', '5',
        'http://127.0.0.1:44710/internal/v1/runtime/source-commit') | Out-String).Trim()
    if ($coreSha -cne $Expected) { throw 'Native Core did not start from the exact tested Git commit.' }

    $question = 'Kun je de lokale WSL-modelproef bevestigen?'
    $reply = Invoke-RestMethod @request -Uri "$Prefix/internal/v1/dashboard/conversation/respond" -TimeoutSec 45 `
        -Body (ConvertTo-Json -Compress @{text=$question})
    if ($reply.text -cne 'Dit antwoord komt uit de lokale WSL-modelproef.' -or
        $reply.message_id -cnotmatch '^[A-Za-z0-9._:-]{1,160}$') {
        throw 'Windows did not receive the exact native Core model reply and receipt.'
    }
    Write-Output 'Windows received the synthetic reply via the paired Wizard and native Core.'
    $user = (Invoke-Ubuntu @('/usr/bin/systemctl', 'show', '-p', 'User', '--value',
        'eva2-local-core.service') | Out-String).Trim()
    if ($user -cnotmatch '^[a-z_][a-z0-9_-]*$') { throw 'Native service user not found.' }
    $passwd = (Invoke-Ubuntu @('/usr/bin/getent', 'passwd', $user) | Out-String).Trim().Split(':')
    if ($passwd.Count -ne 7 -or $passwd[5] -cnotmatch '^/home/[a-z_][a-z0-9_-]*$') {
        throw 'Native service virtual environment not found.'
    }
    Invoke-Ubuntu @('/usr/bin/env', 'EVA_WSL_CORE_FIXTURE=isolated-github-ci', "$($passwd[5])/.venvs/eva/bin/python",
        $fixture, 'receipt', $reply.message_id)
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
    if ($PrepareNat) { Prepare-FreshRunnerNetwork }
    Invoke-VerifiedWsl @('--set-default-version', '2')
    Invoke-VerifiedWsl @('--install', '-d', $distro, '--web-download', '--no-launch')
    if ($PrepareNat) {
        "EVA_CI_WSL_NAT_PREPARED=$env:GITHUB_RUN_ID" | Out-File -LiteralPath $env:GITHUB_ENV -Encoding utf8 -Append
    }
    "EVA_CI_WSL_READY=$env:GITHUB_RUN_ID" | Out-File -LiteralPath $env:GITHUB_ENV -Encoding utf8 -Append
    return
}
if ($env:EVA_CI_WSL_READY -cne $env:GITHUB_RUN_ID -or -not $env:GITHUB_RUN_ID) {
    throw 'The Ubuntu distribution was not provisioned by this workflow.'
}
if ($NetworkOnly) { Confirm-FreshRunnerNetwork; return }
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
