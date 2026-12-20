# The Windows CI lane uses the same Windows PowerShell executable as the .cmd launchers.
# All work stays in disposable Git repositories; do not install or start WSL here.
$ErrorActionPreference = 'Stop'
$root = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
foreach ($name in @('install-eva-wsl.ps1', 'start-eva-wsl.ps1', 'update-eva-wsl.ps1', 'eva-wsl-runtime.ps1')) {
    $tokens = $null
    $errors = $null
    $path = Join-Path $root "deploy\appliance\$name"
    # Windows PowerShell 5.1 otherwise interprets UTF-8 scripts as the active ANSI code page.
    $bytes = [System.IO.File]::ReadAllBytes($path)
    if ($bytes.Length -lt 3 -or $bytes[0] -ne 239 -or $bytes[1] -ne 187 -or $bytes[2] -ne 191) {
        throw "${name} must start with a UTF-8 BOM for Windows PowerShell."
    }
    $null = [System.Management.Automation.Language.Parser]::ParseFile($path, [ref]$tokens, [ref]$errors)
    if ($errors) { throw "Windows PowerShell cannot parse ${name}: $errors" }
}

& (Join-Path $PSScriptRoot 'test_windows_wsl_keepalive.ps1')

# Run the production installer assignment with a fixture command. This tests
# actual Windows path handling without installing or starting WSL.
$installerPath = Join-Path $root 'deploy\appliance\install-eva-wsl.ps1'
$installerAst = [System.Management.Automation.Language.Parser]::ParseFile($installerPath, [ref]$tokens, [ref]$errors)
$pathAssignment = $installerAst.Find({
    param($node)
    $node -is [System.Management.Automation.Language.AssignmentStatementAst] -and
    $node.Left -is [System.Management.Automation.Language.VariableExpressionAst] -and
    $node.Left.VariablePath.UserPath -ceq 'wslRepoPath'
}, $true)
if (-not $pathAssignment) { throw 'Installer no longer resolves its WSL source directory.' }
$RepoRoot = 'D:\Eva test\O''Brien'
$DistroName = 'Eva fixture'
$wslExe = 'Invoke-EvaWslPathFixture'
function Invoke-EvaWslPathFixture {
    if ($args[-1] -cne "D:/Eva test/O'Brien" -or $args[-2] -cne '-a' -or $args[-3] -cne 'wslpath') {
        throw 'Installer did not pass the source path as one literal argument.'
    }
    " /mnt/d/Eva test/O'Brien "
}
. ([scriptblock]::Create($pathAssignment.Extent.Text))
if ($wslRepoPath -cne "/mnt/d/Eva test/O'Brien") { throw 'Unexpected installer WSL source path.' }
Write-Output 'Verified production WSL path conversion with spaces and apostrophes.'

function Invoke-TestGit {
    param([string]$Repo, [string[]]$GitArgs)
    & git.exe -C $Repo @GitArgs
    if ($LASTEXITCODE -ne 0) { throw "Fixture Git failed ($LASTEXITCODE): $GitArgs" }
}

function Assert-Refused {
    param([scriptblock]$Action, [string]$Expected)
    try { & $Action | Out-Null }
    catch {
        if ($_.Exception.Message -like "*$Expected*") { return }
        throw
    }
    throw "Expected a refusal containing: $Expected"
}

$temp = Join-Path ([System.IO.Path]::GetTempPath()) ('Eva Windows fixtures ' + [guid]::NewGuid())
$origin = Join-Path $temp 'origin'
$checkout = Join-Path $temp 'working tree'
try {
    New-Item -ItemType Directory -Path $origin | Out-Null
    Invoke-TestGit $origin @('init', '-q', '-b', 'main')
    Invoke-TestGit $origin @('config', 'user.name', 'Eva fixture')
    Invoke-TestGit $origin @('config', 'user.email', 'fixture@example.invalid')
    $source = Join-Path $origin 'tracked.txt'
    Set-Content -LiteralPath $source -Value 'previous' -Encoding Ascii
    Invoke-TestGit $origin @('add', 'tracked.txt')
    Invoke-TestGit $origin @('commit', '-qm', 'previous')
    Invoke-TestGit $temp @('clone', '-q', $origin, $checkout)
    $previous = Invoke-TestGit $checkout @('rev-parse', 'HEAD')
    Set-Content -LiteralPath $source -Value 'candidate' -Encoding Ascii
    Invoke-TestGit $origin @('commit', '-qam', 'candidate')
    $fixtureSha = Invoke-TestGit $origin @('rev-parse', 'HEAD')
    $fixtureDeploy = Join-Path $checkout 'deploy\appliance'
    New-Item -ItemType Directory -Path $fixtureDeploy | Out-Null
    $updater = Join-Path $fixtureDeploy 'update-eva-wsl.ps1'
    Copy-Item (Join-Path $root 'deploy\appliance\update-eva-wsl.ps1') $updater
    Add-Content -LiteralPath (Join-Path $checkout '.git\info\exclude') -Value 'deploy/appliance/update-eva-wsl.ps1'

    & $updater -CheckSourceOnly
    $tracked = Join-Path $checkout 'tracked.txt'
    Set-Content -LiteralPath $tracked -Value 'local edits' -Encoding Ascii
    Assert-Refused { & $updater -CheckSourceOnly } 'Lokale wijzigingen'
    if ((Get-Content -LiteralPath $tracked) -ne 'local edits') { throw 'Local edits were lost.' }
    Invoke-TestGit $checkout @('checkout', '--', 'tracked.txt')

    # Shadow HTTPS only inside this test script. Success uses the read-only release check;
    # normal update stops at the newer pending run before it can ever enter WSL.
    function Invoke-RestMethod {
        param($Uri, $Method, [switch]$UseBasicParsing, $MaximumRedirection, $TimeoutSec, $Headers)
        $expected = "https://api.github.com/repos/jaapfrank/eva/actions/workflows/437066570/runs?branch=main&event=push&head_sha=$fixtureSha&per_page=10"
        if ($Uri -cne $expected -or $Method -ne 'Get' -or $MaximumRedirection -ne 0) {
            throw 'Unexpected fixture HTTP request.'
        }
        $green = @{
            id=1001; run_number=10; run_attempt=1; workflow_id=437066570;
            head_sha=$fixtureSha; head_branch='main'; event='push';
            repository=@{id=1324970870}; head_repository=@{id=1324970870};
            status='completed'; conclusion='success'
        }
        $runs = @($green)
        if ($fixturePending) {
            $pending = $green.Clone()
            $pending.id = 1002
            $pending.run_attempt = 2
            $pending.status = 'in_progress'
            $pending.conclusion = $null
            $runs += $pending
        }
        @{workflow_runs=$runs}
    }
    $fixturePending = $false
    & $updater -CheckReleaseSha $fixtureSha
    # A regression must fail here, not accidentally discover the runner's WSL.
    function Test-Path {
        param([string]$Path, [string]$LiteralPath)
        if ($Path -like '*\System32\wsl.exe') { throw 'Fixture prohibited access to WSL.' }
        if ($PSBoundParameters.ContainsKey('LiteralPath')) {
            return Microsoft.PowerShell.Management\Test-Path -LiteralPath $LiteralPath
        }
        Microsoft.PowerShell.Management\Test-Path -Path $Path
    }
    $fixturePending = $true
    Assert-Refused { & $updater } 'nog niet groen'
    if ((Invoke-TestGit $checkout @('rev-parse', 'HEAD')) -cne $previous) { throw 'Checkout advanced without release evidence.' }
    Write-Output 'Verified Windows PowerShell installer parsing and real-Git update preflights without WSL.'
} finally {
    if (Test-Path -LiteralPath $temp) { Remove-Item -LiteralPath $temp -Recurse -Force }
}
