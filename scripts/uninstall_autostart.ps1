<#
.SYNOPSIS
  Stop FlowMiner and remove its Task Scheduler entry. Data in data\ is kept.
#>
[CmdletBinding()]
param([string]$TaskName = 'FlowMinerDaemon')
$ErrorActionPreference = 'Stop'

if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) {
    Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
    Write-Host "Removed scheduled task '$TaskName'."
} else {
    Write-Host "No scheduled task named '$TaskName'."
}
Get-Process FlowMinerDaemon -ErrorAction SilentlyContinue | Stop-Process -Force
