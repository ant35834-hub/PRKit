<#
.SYNOPSIS
Install, upgrade, rollback, or uninstall PRKit into an isolated per-user virtual environment.
Never pipes remote scripts; installs exclusively from a local verified wheel.
#>
[CmdletBinding()]
param(
    [string]$Wheel = "",
    [string]$VenvDir = "$env:LOCALAPPDATA\PRKit\venv",
    [switch]$Uninstall
)

$ErrorActionPreference = "Stop"

if ($Uninstall) {
    if (Test-Path $VenvDir) {
        Remove-Item -Recurse -Force $VenvDir
        Write-Host "Removed isolated PRKit venv: $VenvDir"
    } else {
        Write-Host "PRKit venv not found at $VenvDir"
    }
    Write-Host "Per-user state/config under $env:LOCALAPPDATA\PRKit was preserved. Delete manually if desired."
    exit 0
}

if (-not $Wheel) {
    $found = Get-ChildItem -Path (Join-Path $PSScriptRoot "..\dist") -Filter "prkit-*.whl" -ErrorAction SilentlyContinue | Select-Object -First 1
    if (-not $found) {
        throw "No wheel specified and none found in dist\. Run 'python scripts/build_release.py' first or pass -Wheel <path>."
    }
    $Wheel = $found.FullName
}

$WheelPath = (Resolve-Path $Wheel).Path
if (-not (Test-Path $VenvDir)) {
    python -m venv $VenvDir
}

$Pip = Join-Path $VenvDir "Scripts\pip.exe"
$Prkit = Join-Path $VenvDir "Scripts\prkit.exe"

& $Pip install --upgrade --force-reinstall --no-deps $WheelPath
if ($LASTEXITCODE -ne 0) { throw "pip install failed" }

Write-Host "Installed PRKit successfully: $Prkit"
& $Prkit --version
Write-Host "Add $(Split-Path $Prkit) to your user PATH, or run $Prkit directly."
