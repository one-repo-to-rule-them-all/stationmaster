#requires -RunAsAdministrator
<#
.SYNOPSIS
  Install a Windows scheduled task that re-mounts the NAS share at every logon.

.DESCRIPTION
  Solves the "Z: drive missing after reboot" gotcha. Windows' /PERSISTENT:YES
  mappings are best-effort — if the NAS isn't reachable when explorer.exe starts,
  the drive sits "disconnected" until you manually `net use` it.

  This installs a logon-triggered scheduled task that:
    - Waits up to 60 s for \\wdmycloud (port 445) to be reachable
    - Then runs `net use Z: \\wdmycloud\Public /PERSISTENT:YES`
    - Logs each attempt to %LOCALAPPDATA%\stationmaster-nas-remount.log

  Idempotent — re-running just replaces the existing task.

.PARAMETER NasUnc
  UNC path to the share. Default \\wdmycloud\Public

.PARAMETER DriveLetter
  Drive letter to map. Default Z:

.EXAMPLE
  # From an ELEVATED PowerShell:
  .\install_nas_remount_task.ps1
  .\install_nas_remount_task.ps1 -NasUnc \\mybox\share -DriveLetter Y:
#>

param(
    [string]$NasUnc = "\\wdmycloud\Public",
    [string]$DriveLetter = "Z:"
)

$ErrorActionPreference = "Stop"
$taskName = "Stationmaster NAS Remount"

# The script the scheduled task will run. Lives next to the user profile so
# the task action can find it without depending on the repo location.
$scriptDir  = Join-Path $env:LOCALAPPDATA "stationmaster"
$scriptPath = Join-Path $scriptDir "remount-nas.ps1"
$logPath    = Join-Path $env:LOCALAPPDATA "stationmaster-nas-remount.log"

# Pull the NAS hostname out of the UNC for the reachability check
$nasHost = ($NasUnc -replace '^\\\\([^\\]+).*$', '$1')

New-Item -ItemType Directory -Force -Path $scriptDir | Out-Null

# Write the actual remount worker. Waits for SMB port 445, then maps.
$scriptBody = @"
`$ErrorActionPreference = 'SilentlyContinue'
`$ts = Get-Date -Format 'yyyy-MM-dd HH:mm:ss'
Add-Content -Path '$logPath' -Value "`$ts  Remount triggered (target $DriveLetter -> $NasUnc)"

# Wait up to 60s for the NAS to be reachable on SMB port 445
for (`$i = 0; `$i -lt 12; `$i++) {
    `$ok = Test-NetConnection -ComputerName '$nasHost' -Port 445 `
        -InformationLevel Quiet -WarningAction SilentlyContinue
    if (`$ok) { break }
    Start-Sleep -Seconds 5
}
if (-not `$ok) {
    Add-Content -Path '$logPath' -Value "  -> NAS '$nasHost' unreachable after 60s; giving up"
    exit 1
}

# Drop any stale disconnected mapping, then re-map
& net use $DriveLetter /delete /yes *>`$null
`$out = & net use $DriveLetter $NasUnc /PERSISTENT:YES 2>&1
Add-Content -Path '$logPath' -Value "  -> `$out"
"@

Set-Content -Path $scriptPath -Value $scriptBody -Encoding UTF8

Write-Host ""
Write-Host "  Worker script    : $scriptPath" -ForegroundColor Cyan
Write-Host "  Log file         : $logPath"    -ForegroundColor Cyan
Write-Host "  Target           : $DriveLetter -> $NasUnc"
Write-Host ""

# Remove any existing task with the same name (idempotent reinstall)
Unregister-ScheduledTask -TaskName $taskName -Confirm:$false -ErrorAction SilentlyContinue

# Build + register the task
$action = New-ScheduledTaskAction `
    -Execute "powershell.exe" `
    -Argument "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$scriptPath`""

$trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME

$principal = New-ScheduledTaskPrincipal `
    -UserId $env:USERNAME `
    -LogonType Interactive `
    -RunLevel Highest

$settings = New-ScheduledTaskSettingsSet `
    -StartWhenAvailable `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 5)

Register-ScheduledTask `
    -TaskName $taskName `
    -Action $action `
    -Trigger $trigger `
    -Principal $principal `
    -Settings $settings `
    -Description "Re-mount $DriveLetter -> $NasUnc at user logon. Installed by stationmaster." `
    -Force | Out-Null

Write-Host "+ Scheduled task '$taskName' installed." -ForegroundColor Green
Write-Host ""
Write-Host "  Triggers on every user logon. Tail the log with:"
Write-Host "    Get-Content '$logPath' -Tail 20 -Wait"
Write-Host ""
Write-Host "  Run it RIGHT NOW (without waiting for a logoff/logon cycle):"
Write-Host "    Start-ScheduledTask -TaskName '$taskName'"
