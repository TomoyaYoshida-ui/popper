<#
.SYNOPSIS
    1-click launcher for Popper Desktop (native Windows Electron shell).
.DESCRIPTION
    Builds frontend/dist if missing, ensures desktop dependencies are installed,
    and launches Popper Desktop with an auto-managed local Popper backend.
#>
[CmdletBinding()]
param(
    [switch]$RebuildFrontend,
    [string]$Workspace
)

$ErrorActionPreference = 'Stop'

$DesktopDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$RepoRoot = Split-Path -Parent $DesktopDir
$FrontendDir = Join-Path $RepoRoot 'frontend'
$FrontendDistIndex = Join-Path $FrontendDir 'dist\index.html'
$DesktopNodeModules = Join-Path $DesktopDir 'node_modules'

Write-Host '[Popper Desktop] Preparing native workbench...' -ForegroundColor Cyan

if ($RebuildFrontend -or -not (Test-Path $FrontendDistIndex)) {
    Write-Host '[Popper Desktop] Building frontend production bundle...' -ForegroundColor Yellow
    Push-Location $FrontendDir
    try {
        if (-not (Test-Path (Join-Path $FrontendDir 'node_modules'))) {
            npm install
            if ($LASTEXITCODE -ne 0) { throw 'frontend npm install failed' }
        }
        npm run build
        if ($LASTEXITCODE -ne 0) { throw 'frontend npm run build failed' }
    } finally {
        Pop-Location
    }
}

if (-not (Test-Path $DesktopNodeModules)) {
    Write-Host '[Popper Desktop] Installing Electron desktop dependencies...' -ForegroundColor Yellow
    Push-Location $DesktopDir
    try {
        npm install
        if ($LASTEXITCODE -ne 0) { throw 'desktop npm install failed' }
    } finally {
        Pop-Location
    }
}

if ($Workspace) {
    $env:POPPER_DESKTOP_WORKSPACE = $Workspace
}

Write-Host '[Popper Desktop] Launching Popper...' -ForegroundColor Green
Push-Location $DesktopDir
try {
    npm start
    exit $LASTEXITCODE
} finally {
    Pop-Location
}
