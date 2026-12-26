# Isolated Windows PowerShell fixture. No real WSL, installed distro, system task or startup directory.
$ErrorActionPreference = 'Stop'
$root = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).ProviderPath
$dir = Join-Path $root 'deploy\appliance'
. (Join-Path $dir 'eva-wsl-runtime.ps1')

function Assert-EvaRefused {
    param([scriptblock]$Action, [string]$Expected)
    try { & $Action | Out-Null }
    catch {
        if ($_.Exception.Message.Contains($Expected)) { return }
        throw
    }
    throw "Expected a refusal containing $Expected."
}

# Override only inside this isolated script scope.
function Get-CimInstance { throw 'A command line is not evidence that Eva is active.' }
function Start-Sleep { param($Milliseconds) }
function Invoke-EvaStopFixture {
    if (($args -join ' ') -eq '--list --quiet') {
        Set-Variable -Name LASTEXITCODE -Scope 1 -Value 0
        'Ubuntu'; 'Eva test'; 'docker-desktop'
    } elseif (($args -join ' ') -eq '--list --running --quiet') {
        Set-Variable -Name LASTEXITCODE -Scope 1 -Value $script:inventoryError
        'Ubuntu'; 'docker-desktop'
        if ($script:running) { "E$([char]0)va test" }
    } elseif ($args.Count -eq 6 -and $args[1] -ceq 'Eva test' -and
        ($args -join ' ') -ceq '-d Eva test --exec /usr/bin/test -f /etc/systemd/system/eva2-appliance-wizard.service') {
        $script:checks++
        Set-Variable -Name LASTEXITCODE -Scope 1 -Value $script:missing
    } elseif ($args.Count -eq 2 -and $args[0] -ceq '--terminate' -and $args[1] -ceq 'Eva test') {
        $script:stops++
        Set-Variable -Name LASTEXITCODE -Scope 1 -Value $script:stopError
        if (!$script:restarted -and !$script:stopError) { $script:running = $false }
    } else { throw "Unexpected distribution command $args" }
}

function Test-EvaPause {
    param([string]$SelectionPath)
    $script:running = $true
    $script:restarted = $false
    $script:stops = $script:checks = $script:inventoryError = $script:missing = $script:stopError = 0
    $pause = { Stop-EvaWslDistro -WslExe 'Invoke-EvaStopFixture' -SelectionPath $SelectionPath }
    Assert-EvaRefused {
        Stop-EvaWslDistro 'Invoke-EvaStopFixture' ($SelectionPath + '.missing')
    } 'Geen opgeslagen'
    Save-EvaWslDistro ' ' $SelectionPath
    Assert-EvaRefused $pause 'Geen geldige'
    foreach ($invalid in 'removed', 'docker-desktop') {
        Save-EvaWslDistro $invalid $SelectionPath
        Assert-EvaRefused $pause '-DistroName'
    }
    Save-EvaWslDistro 'Eva test' $SelectionPath
    $script:inventoryError = 1
    Assert-EvaRefused $pause 'actieve WSL'
    $script:inventoryError = 0
    $script:missing = 1
    Assert-EvaRefused $pause 'Geen bevestigde'
    if ($script:stops -ne 0) { throw 'Stopped an unverified distribution.' }
    $script:missing = 0
    $script:stopError = 1
    Assert-EvaRefused $pause 'mislukt'
    $script:stopError = 0
    $script:restarted = $true
    Assert-EvaRefused $pause 'nog actief'
    $script:restarted = $false
    & $pause | Out-Null
    & $pause | Out-Null
    if ($script:running -or $script:stops -ne 3 -or $script:checks -ne 4) {
        throw 'Pause did not verify the guest or woke it on a second stop.'
    }
}
function Invoke-EvaWslFixture {
    if (($args -join ' ') -eq '--list --quiet') {
        Set-Variable -Name LASTEXITCODE -Scope 1 -Value $script:listCode
        "docker-desktop"; "docker-desktop-data"; "U`0b`0u`0n`0t`0u`0"; "Eva test"; " "
        return
    }
    if ($args[0] -ne '-d' -or ($args[2..12] -join ' ') -cne
        '-u root --exec /usr/bin/flock -w 1 -E 75 --no-fork /run/eva2-wsl-keepalive.lock /usr/bin/true') {
        throw "Unexpected lock probe $args"
    }
    $result = if ($script:probeError) { 1 } elseif ($script:locks[$args[1]]) { 75 } else { 0 }
    Set-Variable -Name LASTEXITCODE -Scope 1 -Value $result
}

function Start-Process {
    param($FilePath, $WindowStyle, $ArgumentList, [switch]$PassThru)
    if ($FilePath -ne 'Invoke-EvaWslFixture' -or $WindowStyle -ne 'Hidden' -or -not $PassThru) {
        throw 'Unexpected launch'
    }
    $expectedName = if ($script:plain) { 'Ubuntu-24.04' } else { '"Eva test"' }
    if (($ArgumentList -join ' ') -cne ('-d ' + $expectedName + ' -u root --exec /usr/bin/flock -w 1 -E 75 --no-fork /run/eva2-wsl-keepalive.lock /usr/bin/sleep infinity')) {
        throw "Unexpected WSL arguments $ArgumentList"
    }
    $script:launches++
    if (-not $script:failed) { $script:locks[$expectedName.Trim('"')] = $true }
    $process = [pscustomobject]@{ HasExited = $script:failed -or $script:race }
    Add-Member -InputObject $process -MemberType ScriptMethod -Name Dispose -Value { $script:disposed++ }
    return $process
}

foreach ($file in 'start','install','update') {
    $path = Join-Path $dir "$file-eva-wsl.ps1"
    $tokens = $errors = $null
    $ast = [System.Management.Automation.Language.Parser]::ParseFile($path, [ref]$tokens, [ref]$errors)
    if ($errors) { throw "$path is invalid. $errors" }
    $src = $ast.Extent.Text
    if ($src.Contains('Get-CimInstance') -or -not $src.Contains("'eva-wsl-runtime.ps1'") -or
        -not $src.Contains('Resolve-EvaWslDistro -Installed') -or -not $src.Contains('Start-EvaWslKeepalive -WslExe') -or
        $src.IndexOf('Save-EvaWslDistro -Distro') -lt $src.IndexOf('if (-not $workingHost)')) {
        throw "Unexpected WSL startup sequence in $path"
    }
}

$fixture = 'Invoke-EvaWslFixture'
$script:plain = $false
$script:listCode = 0
$script:locks = @{ Ubuntu = $true }
$script:probeError = $script:failed = $script:race = $false
$script:launches = $script:disposed = 0
$selection = Join-Path ([IO.Path]::GetTempPath()) ('Eva-test-' + [guid]::NewGuid() + '.txt')
try {
    $installed = @(Get-EvaWslDistributions $fixture)
    if (($installed -join ',') -cne 'Ubuntu,Eva test') { throw 'Incorrect distro list.' }
    if ((Resolve-EvaWslDistro @('Ubuntu') '' $selection) -cne 'Ubuntu') { throw 'Single distribution lost' }
    Assert-EvaRefused { Resolve-EvaWslDistro $installed '' $selection } '-DistroName'
    Assert-EvaRefused { Resolve-EvaWslDistro $installed 'missing' $selection } '-DistroName'
    Assert-EvaRefused { Resolve-EvaWslDistro $installed 'docker-desktop' $selection } '-DistroName'
    $distro = Resolve-EvaWslDistro $installed 'eva test' $selection
    if ($distro -cne 'Eva test') { throw 'The requested distribution must be selected by exact name.' }
    Save-EvaWslDistro $distro $selection
    if ((Resolve-EvaWslDistro $installed '' $selection) -cne $distro) { throw 'Lost selection' }
    Assert-EvaRefused { Resolve-EvaWslDistro @('Ubuntu') '' $selection } '-DistroName'
    if ((Resolve-EvaWslDistro $installed 'Ubuntu' $selection) -cne 'Ubuntu') { throw 'Explicit selection lost' }
    $script:listCode = 1
    Assert-EvaRefused { Get-EvaWslDistributions $fixture } 'kon niet worden gelezen'

    Start-EvaWslKeepalive $fixture $distro
    Start-EvaWslKeepalive $fixture $distro
    if ($script:launches -ne 1) { throw 'Another distro stole the launch or duplicate started' }
    $script:locks[$distro] = $false
    Start-EvaWslKeepalive $fixture $distro
    if ($script:launches -ne 2) { throw 'A dead holder was not replaced' }
    $script:locks[$distro] = $false
    $script:race = $true
    Start-EvaWslKeepalive $fixture $distro
    if ($script:launches -ne 3) { throw 'Simultaneous launch was not detected' }
    $script:locks[$distro] = $false
    $script:failed = $true
    Assert-EvaRefused { Start-EvaWslKeepalive $fixture $distro } 'niet actief'
    $script:probeError = $true
    Assert-EvaRefused { Start-EvaWslKeepalive $fixture $distro } 'mislukt'
    if ($script:launches -ne 4 -or $script:disposed -ne 4) { throw 'Incorrect process handling' }
    $script:probeError = $script:failed = $script:race = $false
    $script:plain = $true
    Start-EvaWslKeepalive $fixture 'Ubuntu-24.04'
    if ($script:launches -ne 5 -or $script:disposed -ne 5) { throw 'Plain distro name was not launched' }
    Test-EvaPause $selection
} finally {
    if (Test-Path -LiteralPath $selection -PathType Leaf) { [IO.File]::Delete($selection) }
}
Write-Output 'WSL distro selection, startup ownership, recovery and failures verified on fixtures.'
