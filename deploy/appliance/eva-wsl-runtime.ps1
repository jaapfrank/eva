# Shared by install, update and start. Never infer ownership from a command line.
function Get-EvaWslDistributions {
    param([string]$WslExe)
    $raw = & $WslExe --list --quiet 2>$null
    if ($LASTEXITCODE -ne 0) { throw "De lijst met WSL-distributies kon niet worden gelezen." }
    $raw | ForEach-Object { ($_ -replace "`0", "").Trim() } |
        Where-Object { $_ -and $_ -notmatch "^docker-desktop" }
}

function Resolve-EvaWslDistro {
    param([string[]]$Installed, [string]$Preferred, [string]$SelectionPath)
    if (-not $Preferred -and (Test-Path -LiteralPath $SelectionPath -PathType Leaf)) {
        $Preferred = [IO.File]::ReadAllText($SelectionPath).Trim()
        if (-not $Preferred) { throw "De opgeslagen Eva-distributie ontbreekt. Geef -DistroName op." }
    }
    if ($Preferred) {
        $matchesFound = @($Installed | Where-Object { $_ -eq $Preferred })
    } else {
        $matchesFound = @($Installed)
    }
    if ($matchesFound.Count -ne 1 -or $matchesFound[0] -match '[\x00-\x1f"\\/]') {
        throw "Geen eenduidige Eva-distributie. Geef -DistroName op met de naam uit wsl.exe --list --quiet."
    }
    return $matchesFound[0]
}

function Save-EvaWslDistro {
    param([string]$Distro, [string]$SelectionPath)
    # Pin only after the Windows readiness check, never during a preview.
    if ((Test-Path -LiteralPath $SelectionPath -PathType Leaf) -and
        [IO.File]::ReadAllText($SelectionPath).Trim() -ceq $Distro) { return }
    [IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($SelectionPath)) | Out-Null
    [IO.File]::WriteAllText($SelectionPath, $Distro, [Text.UTF8Encoding]::new($false))
}

function Test-EvaWslKeepalive {
    param([string]$WslExe, [string]$Distro, [string[]]$LockArgs)
    & $WslExe -d $Distro -u root --exec @LockArgs /usr/bin/true | Out-Null
    if ($LASTEXITCODE -eq 75) { return $true }
    if ($LASTEXITCODE -eq 0) { return $false }
    throw "De Eva-achtergrondcontrole in $Distro is mislukt (code $LASTEXITCODE)."
}

function Start-EvaWslKeepalive {
    param([string]$WslExe, [string]$Distro)
    # The kernel owns this per-distribution lock until the sleeper exits.
    # A simultaneous second launch exits with 75 instead of creating a duplicate.
    $lockArgs = @('/usr/bin/flock', '-w', '1', '-E', '75', '--no-fork', '/run/eva2-wsl-keepalive.lock')
    if (Test-EvaWslKeepalive $WslExe $Distro $lockArgs) { return }
    # Start-Process joins arguments with spaces on Windows PowerShell 5.1.
    # WSL can treat unnecessary quotes as part of the distribution name.
    $nameArg = if ($Distro -match '\s') { '"' + $Distro + '"' } else { $Distro }
    $launch = @('-d', $nameArg, '-u', 'root', '--exec') + $lockArgs + @('/usr/bin/sleep', 'infinity')
    $process = Start-Process -FilePath $WslExe -WindowStyle Hidden -ArgumentList $launch -PassThru
    try {
        for ($i = 0; $i -lt 12; $i++) {
            Start-Sleep -Milliseconds 250
            if (Test-EvaWslKeepalive $WslExe $Distro $lockArgs) { return }
            if ($process.HasExited) { break }
        }
        throw "De achtergrondverbinding met $Distro is niet actief."
    } finally {
        $process.Dispose()
    }
}

function Get-EvaRunningWslDistributions {
    param([string]$WslExe)
    $raw = & $WslExe --list --running --quiet 2>$null
    if ($LASTEXITCODE -ne 0) { throw "De actieve WSL-distributies konden niet worden gelezen." }
    $raw | ForEach-Object { ($_ -replace [char]0, "").Trim() } | Where-Object { $_ }
}

function Stop-EvaWslDistro {
    param([string]$WslExe, [string]$SelectionPath)
    # Never infer the stop target from the default or the only installed guest.
    if (-not (Test-Path -LiteralPath $SelectionPath -PathType Leaf)) {
        throw "Geen opgeslagen Eva-distributie. Open eerst de Eva-starter."
    }
    $name = [IO.File]::ReadAllText($SelectionPath).Trim()
    if (-not $name -or $name.StartsWith('-')) { throw "Geen geldige opgeslagen Eva-distributie." }
    $installed = @(Get-EvaWslDistributions -WslExe $WslExe)
    $distro = Resolve-EvaWslDistro -Installed $installed -Preferred $name -SelectionPath $SelectionPath
    if (@(Get-EvaRunningWslDistributions $WslExe) -notcontains $distro) {
        Write-Output "De Eva-distributie $distro staat al stil."
        return
    }
    # The name may have been reused after uninstall. Require Eva on this guest.
    & $WslExe -d $distro --exec /usr/bin/test -f /etc/systemd/system/eva2-appliance-wizard.service
    if ($LASTEXITCODE -ne 0) { throw "Geen bevestigde Eva-installatie in $distro. Er is niets gestopt." }
    Write-Output "De distributie $distro wordt gestopt, inclusief andere processen in deze distributie."
    & $WslExe --terminate $distro
    if ($LASTEXITCODE -ne 0) { throw "Het stoppen van $distro is mislukt." }
    if (@(Get-EvaRunningWslDistributions $WslExe) -contains $distro) {
        throw "$distro is nog actief. Controleer of een andere taak deze opnieuw start."
    }
    Write-Output "Eva is gepauzeerd. Start opnieuw via Start-Eva-Installer.cmd."
}
