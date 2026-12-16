<#
.SYNOPSIS
  Register FlowMinerDaemon.exe in Windows Task Scheduler (At log on, hidden,
  restart on failure) for the current user, then start it immediately.

.PARAMETER DevMode
  Register "pythonw.exe src\daemon.py" from .venv instead of dist\FlowMinerDaemon.exe.

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File scripts\install_autostart.ps1
#>
[CmdletBinding()]
param(
    [switch]$DevMode,
    [string]$TaskName = 'FlowMinerDaemon'
)
$ErrorActionPreference = 'Stop'
$Root = Split-Path -Parent $PSScriptRoot

if ($DevMode) {
    $Exe = Join-Path $Root '.venv\Scripts\pythonw.exe'
    $Arguments = '"' + (Join-Path $Root 'src\daemon.py') + '"'
} else {
    $Exe = Join-Path $Root 'dist\FlowMinerDaemon.exe'
    $Arguments = $null
}
if (-not (Test-Path $Exe)) { throw "Not found: $Exe  (run scripts\build.ps1 first, or use -DevMode)" }

$User = "$env:USERDOMAIN\$env:USERNAME"
if ($Arguments) {
    $Action = New-ScheduledTaskAction -Execute $Exe -Argument $Arguments -WorkingDirectory $Root
} else {
    $Action = New-ScheduledTaskAction -Execute $Exe -WorkingDirectory $Root
}
$Trigger = New-ScheduledTaskTrigger -AtLogOn -User $User
$Settings = New-ScheduledTaskSettingsSet `
    -Hidden `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) `
    -MultipleInstances IgnoreNew
$Principal = New-ScheduledTaskPrincipal -UserId $User -LogonType Interactive -RunLevel Limited

Write-Host 'Hardening file permissions (current user + SYSTEM only) ...'
& (Join-Path $PSScriptRoot 'harden_permissions.ps1')

Register-ScheduledTask -TaskName $TaskName -Action $Action -Trigger $Trigger -Settings $Settings `
    -Principal $Principal -Description 'FlowMiner silent activity logger (tray app).' -Force | Out-Null
Write-Host "Registered scheduled task '$TaskName' -> $Exe"

Start-ScheduledTask -TaskName $TaskName
Start-Sleep -Seconds 2
Get-ScheduledTask -TaskName $TaskName | Get-ScheduledTaskInfo | Format-List LastRunTime, LastTaskResult
Write-Host 'FlowMiner is running in the system tray.'
