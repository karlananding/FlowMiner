<#
.SYNOPSIS
  Restrict FlowMiner's sensitive files to the current Windows user and SYSTEM.

  Applies to: .env, data\activity_logs.db (+ -wal/-shm), data\auth_token.txt,
  data\reports\ and chrome_extension\config.js. Inheritance is removed and only
  "<user>:(F)" and SYSTEM (SID S-1-5-18, language independent) are granted.
  The daemon applies the same rules on every start (src\hardening.py).
#>
[CmdletBinding()]
param()
$ErrorActionPreference = 'Stop'
$Root = Split-Path -Parent $PSScriptRoot
$User = "$env:USERDOMAIN\$env:USERNAME"

$targets = @(
    (Join-Path $Root '.env'),
    (Join-Path $Root 'data\activity_logs.db'),
    (Join-Path $Root 'data\activity_logs.db-wal'),
    (Join-Path $Root 'data\activity_logs.db-shm'),
    (Join-Path $Root 'data\auth_token.txt'),
    (Join-Path $Root 'data\reports'),
    (Join-Path $Root 'chrome_extension\config.js')
)

foreach ($t in $targets) {
    if (-not (Test-Path $t)) { continue }
    $perm = if ((Get-Item $t).PSIsContainer) { '(OI)(CI)F' } else { 'F' }
    & icacls $t /inheritance:r /grant:r "$($User):$perm" "*S-1-5-18:$perm" | Out-Null
    if ($LASTEXITCODE -eq 0) { Write-Host "OK    $t" } else { Write-Warning "FAIL  $t (icacls exit $LASTEXITCODE)" }
}
