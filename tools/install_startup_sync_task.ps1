# install_startup_sync_task.ps1
# One-time installer that registers startup_sync.ps1 as a Windows scheduled
# task firing at every user logon. After installation, the stack self-heals
# at every login: Z: mounts, ETV starts, JF tuner/provider URLs get
# refreshed to match the current LAN IP, guide refreshes.
#
# Idempotent: re-running just updates the existing task (no duplicates).
#
# Run from an elevated PowerShell (required to create a system scheduled task).

$ErrorActionPreference = 'Stop'

$taskName = 'Stationmaster Startup Sync'
$scriptPath = Join-Path $PSScriptRoot 'startup_sync.ps1'

if (-not (Test-Path $scriptPath)) {
    Write-Host "ERROR: $scriptPath not found" -ForegroundColor Red
    exit 2
}

# Check elevation
$current = [Security.Principal.WindowsIdentity]::GetCurrent()
$principal = New-Object Security.Principal.WindowsPrincipal($current)
if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    Write-Host "ERROR: must run from elevated PowerShell (Run as Administrator)" -ForegroundColor Red
    exit 3
}

Write-Host "==> Registering scheduled task: $taskName"

# Remove existing definition if present (idempotent)
$existing = Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue
if ($existing) {
    Write-Host "    existing task found, removing first"
    Unregister-ScheduledTask -TaskName $taskName -Confirm:$false
}

# Action: run PowerShell with the script
$action = New-ScheduledTaskAction `
    -Execute 'powershell.exe' `
    -Argument "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$scriptPath`""

# Trigger: at logon for THIS user
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
# Add a 30s startup delay so the network stack + Wi-Fi adapter are ready
$trigger.Delay = 'PT30S'

# Settings: don't run if on battery (NAS access is heavy), retry on failure
$settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 10) `
    -RestartCount 2 `
    -RestartInterval (New-TimeSpan -Minutes 2)

# Run as the current user with the highest available privileges
$principal_obj = New-ScheduledTaskPrincipal `
    -UserId $env:USERNAME `
    -LogonType Interactive `
    -RunLevel Highest

# Register
Register-ScheduledTask `
    -TaskName $taskName `
    -Action $action `
    -Trigger $trigger `
    -Settings $settings `
    -Principal $principal_obj `
    -Description 'Mounts NAS, ensures ETV is running, fixes JF tuner/provider URLs after LAN IP rotation, refreshes guide.' | Out-Null

Write-Host "==> Task registered."
Write-Host ""
Write-Host "Verify:"
Write-Host "  Get-ScheduledTask -TaskName '$taskName' | Select-Object TaskName, State, LastRunTime"
Write-Host ""
Write-Host "Run it now (don't wait for next logon):"
Write-Host "  Start-ScheduledTask -TaskName '$taskName'"
Write-Host ""
Write-Host "Tail its log:"
Write-Host "  Get-Content `"`$env:LOCALAPPDATA\stationmaster\startup_sync.log`" -Wait -Tail 30"
