param([switch]$Provision)
$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $false
if ($env:GITHUB_ACTIONS -cne 'true' -or $env:RUNNER_ENVIRONMENT -cne 'github-hosted') {
    throw 'Only run the installer fixture on a disposable GitHub runner.'
}
$wsl = Join-Path $env:SystemRoot 'System32\wsl.exe'
$distro = 'Ubuntu-24.04'
function Invoke-Verified {
    param([string]$Executable, [string[]]$Arguments)
    & $Executable @Arguments
    if ($LASTEXITCODE -ne 0) { throw "Fixture command failed ($LASTEXITCODE): $Executable" }
}
function Invoke-Ubuntu {
    param([string[]]$Arguments)
    Invoke-Verified $wsl (@('-d', $distro, '-u', 'root', '--exec') + $Arguments)
}
function Write-Ascii {
    param([string]$Path, [string]$Contents)
    [System.IO.File]::WriteAllText($Path, $Contents, [System.Text.Encoding]::ASCII)
}

if ($Provision) {
    $existing = ((& $wsl --list --quiet 2>$null) | Out-String).Replace([string][char]0, '')
    if (($existing -split '\r?\n' | ForEach-Object { $_.Trim() }) -contains $distro) {
        throw 'Refusing existing Ubuntu distribution.'
    }
    $cfg = Join-Path $env:USERPROFILE '.wslconfig'
    if (Test-Path -LiteralPath $cfg) { throw 'Refusing existing WSL configuration.' }
    $lines = @('[wsl2]', 'vmIdleTimeout=-1', 'networkingMode=nat', 'dnsTunneling=true', 'autoProxy=false')
    Set-Content -LiteralPath $cfg -Value $lines -Encoding ascii
    Invoke-Verified $wsl @('--set-default-version', '2')
    Invoke-Verified $wsl @('--install', '-d', $distro, '--web-download', '--no-launch')
    if (((Invoke-Ubuntu @('/usr/bin/uname', '-r') | Out-String).Trim()) -notmatch 'WSL2') {
        throw 'The Ubuntu fixture did not boot in WSL2.'
    }
    Invoke-Ubuntu @('/usr/bin/timeout', '15', '/usr/bin/getent', 'ahostsv4', 'archive.ubuntu.com') | Out-Null
    "EVA_WSL_RESUME_FIXTURE=$env:GITHUB_RUN_ID" | Out-File -LiteralPath $env:GITHUB_ENV -Encoding utf8 -Append
    return
}
if (-not $env:GITHUB_RUN_ID -or $env:EVA_WSL_RESUME_FIXTURE -cne $env:GITHUB_RUN_ID) {
    throw 'The disposable WSL distribution was not provisioned by this workflow.'
}

$root = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
$fixture = Join-Path $env:RUNNER_TEMP 'Eva retry fixture'
$deploy = Join-Path $fixture 'deploy\appliance'
New-Item -ItemType Directory -Path $deploy | Out-Null
foreach ($file in @('install-eva-wsl.ps1', 'stage-fresh-wsl-install.sh', 'run-wsl-firstboot.sh', 'update-eva.sh')) {
    Copy-Item (Join-Path $root "deploy\appliance\$file") $deploy
}
Write-Ascii (Join-Path $fixture '.gitattributes') ('*.sh text eol=lf' + [char]10 + '*.py text eol=lf' + [char]10)
Write-Ascii (Join-Path $deploy 'firstboot-install-eva.sh') @'
#!/usr/bin/env bash
set -euo pipefail
if [[ ! -e /run/eva-resume-test-injected ]]; then
  touch /run/eva-resume-test-injected
  exit 42
fi
cat > /etc/systemd/system/eva2-appliance-wizard.service <<'UNIT'
[Unit]
Description=Eva resume fixture HTTP service
[Service]
ExecStart=/usr/bin/python3 /opt/eva2/deploy/appliance/fixture.py
UNIT
systemctl daemon-reload
systemctl start eva2-appliance-wizard.service
for _ in $(seq 1 15); do
  if curl --noproxy '*' -fsS http://127.0.0.1:8765/internal/v1/appliance/ping >/dev/null; then exit 0; fi
  sleep 1
done
exit 43
'@
Write-Ascii (Join-Path $deploy 'fixture.py') @'
from http.server import BaseHTTPRequestHandler, HTTPServer
from subprocess import check_output

sha = check_output(["git", "-C", "/opt/eva2", "rev-parse", "HEAD"]).strip()

class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/internal/v1/runtime/source-commit":
            body = sha
        elif self.path == "/internal/v1/appliance/ping":
            body = b'{"eva_appliance": true, "phase": "ready"}'
        else:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/json" if body != sha else "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

HTTPServer(("127.0.0.1", 8765), Handler).serve_forever()
'@
Invoke-Verified 'git.exe' @('-C', $fixture, 'init', '-q', '-b', 'main')
Invoke-Verified 'git.exe' @('-C', $fixture, 'add', '.')
Invoke-Verified 'git.exe' @('-C', $fixture, '-c', 'user.name=Eva fixture',
    '-c', 'user.email=fixture@example.invalid', 'commit', '-qm', 'Isolated firstboot failure fixture')
$sha = (Invoke-Verified 'git.exe' @('-C', $fixture, 'rev-parse', 'HEAD') | Out-String).Trim()
$installer = Join-Path $deploy 'install-eva-wsl.ps1'
$argsForInstaller = @('-NoProfile', '-File', $installer, '-DistroName', $distro, '-SkipFirewall', '-NoBrowser')
$failure = & powershell.exe @argsForInstaller 2>&1
$exit = $LASTEXITCODE
if ($exit -eq 0 -or ($failure | Out-String) -notmatch 'code 42') {
    $failure | Write-Output
    throw 'Expected an injected post-publication firstboot failure.'
}
$receipt = (Invoke-Ubuntu @('/usr/bin/cat', '/opt/.eva2-firstboot/pending') | Out-String).Trim()
if ($receipt -notmatch '^[0-9]+:[0-9]+ [0-9a-f]{40}$' -or -not $receipt.EndsWith($sha)) {
    throw 'The exact target did not have a pending installer receipt.'
}
$before = (Invoke-Ubuntu @('/usr/bin/stat', '-c', '%d:%i', '/opt/eva2') | Out-String).Trim()
$ordinary = & powershell.exe @argsForInstaller 2>&1
if ($LASTEXITCODE -eq 0 -or ($ordinary | Out-String) -notmatch 'Eva staat al in /opt/eva2') {
    throw 'An ordinary repeat did not guard the existing target.'
}
Invoke-Verified 'powershell.exe' ($argsForInstaller + @('-Resume'))
$after = (Invoke-Ubuntu @('/usr/bin/stat', '-c', '%d:%i', '/opt/eva2') | Out-String).Trim()
if ($before -cne $after) { throw 'Resume replaced the checkout rather than continuing it.' }
Invoke-Ubuntu @('/usr/bin/test', '!', '-e', '/opt/.eva2-firstboot/pending')
$proof = (Invoke-WebRequest -UseBasicParsing -NoProxy -TimeoutSec 5 -Uri 'http://127.0.0.1:8765/internal/v1/runtime/source-commit').Content
if ($proof.Trim() -cne $sha) { throw 'Wrong synthetic service receipt after resume.' }
Write-Output 'Production Windows entry point resumed the same verified WSL checkout after a synthetic firstboot failure.'
