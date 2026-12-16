<#
.SYNOPSIS
  Build FlowMinerDaemon.exe and FlowMinerDashboard.exe into dist\ with PyInstaller.

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File scripts\build.ps1
#>
[CmdletBinding()]
param(
    [switch]$Clean
)
$ErrorActionPreference = 'Stop'
$Root = Split-Path -Parent $PSScriptRoot
Set-Location $Root

$Py = Join-Path $Root '.venv\Scripts\python.exe'
if (-not (Test-Path $Py)) {
    Write-Host 'Creating .venv ...'
    python -m venv .venv
    & $Py -m pip install --upgrade pip
}
& $Py -m pip install -r requirements-dev.txt --quiet
if ($LASTEXITCODE -ne 0) { throw 'pip install failed' }

if ($Clean) { Remove-Item -Recurse -Force build, dist -ErrorAction SilentlyContinue }

$common = @(
    '--noconfirm', '--noconsole', '--onefile',
    '--paths', 'src',
    '--distpath', 'dist', '--workpath', 'build', '--specpath', 'build'
)

Write-Host '== Building FlowMinerDaemon.exe =='
& $Py -m PyInstaller @common --name FlowMinerDaemon `
    --hidden-import pystray._win32 `
    --hidden-import win32timezone `
    --collect-submodules comtypes `
    --collect-all uiautomation `
    src\daemon.py
if ($LASTEXITCODE -ne 0) { throw 'Daemon build failed' }

Write-Host '== Building FlowMinerDashboard.exe =='
& $Py -m PyInstaller @common --name FlowMinerDashboard `
    --collect-submodules google.genai `
    --exclude-module tkinter `
    src\dashboard.py
if ($LASTEXITCODE -ne 0) { throw 'Dashboard build failed' }

Get-ChildItem dist\*.exe | Format-Table Name, @{n='MB'; e={[math]::Round($_.Length / 1MB, 1)}}
Write-Host "Done. Next: powershell -ExecutionPolicy Bypass -File scripts\install_autostart.ps1"
