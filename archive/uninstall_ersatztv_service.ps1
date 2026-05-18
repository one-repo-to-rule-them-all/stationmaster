#requires -RunAsAdministrator
<#
.SYNOPSIS
  Uninstall the ErsatzTV Windows service installed by install_ersatztv_service.ps1.

.DESCRIPTION
  Reverses everything install_ersatztv_service.ps1 does, in the right order:
    1. Stops the service if running
    2. Runs `WinSW uninstall` to deregister
    3. Falls back to `sc.exe delete` if the WinSW binary is missing
    4. Optionally removes the WinSW binaries + logs from the ETV dir

  Leaves ErsatzTV.exe and its data (DB, cache, %LOCALAPPDATA%\ersatztv) alone.
  This script is about removing the *service wrapping*, not nuking ErsatzTV.

.PARAMETER EtvDir
  Directory containing the service files. Default %USERPROFILE%\ersatztv.

.PARAMETER KeepFiles
  Leave ErsatzTV.Service.exe, .xml, and logs\ in place after uninstall.
  Use this if you're about to reinstall and want to skip the re-download.

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File tools\uninstall_ersatztv_service.ps1
  .\uninstall_ersatztv_service.ps1 -KeepFiles
#>

param(
    [string]$EtvDir = (Join-Path $env:USERPROFILE "ersatztv"),
    [switch]$KeepFiles
)

$ErrorActionPreference = "Stop"
$serviceName = "ErsatzTV"
$winSwExe    = Join-Path $EtvDir "ErsatzTV.Service.exe"
$winSwXml    = Join-Path $EtvDir "ErsatzTV.Service.xml"
$logsDir     = Join-Path $EtvDir "logs"

function Write-Step($msg) {
    Write-Host ""
    Write-Host "==> $msg" -ForegroundColor Cyan
}
function Write-Ok($msg)    { Write-Host "  + $msg" -ForegroundColor Green }
function Write-Info($msg)  { Write-Host "    $msg" -ForegroundColor Gray }
function Write-Warn2($msg) { Write-Host "  ! $msg" -ForegroundColor Yellow }

Write-Step "Stop service (if running)"
$svc = Get-Service -Name $serviceName -ErrorAction SilentlyContinue
if ($svc) {
    if ($svc.Status -eq 'Running') {
        Stop-Service -Name $serviceName -Force
        Write-Ok "Stopped"
    } else {
        Write-Info "Service was not running ($($svc.Status))"
    }
} else {
    Write-Info "Service '$serviceName' not registered — nothing to stop"
}

Write-Step "Deregister service"
if ($svc) {
    if (Test-Path $winSwExe) {
        & $winSwExe uninstall
        if ($LASTEXITCODE -eq 0) {
            Write-Ok "WinSW uninstall succeeded"
        } else {
            Write-Warn2 "WinSW uninstall returned $LASTEXITCODE — falling back to sc.exe delete"
            & sc.exe delete $serviceName | Out-Null
            Write-Ok "sc.exe delete completed"
        }
    } else {
        Write-Warn2 "WinSW binary missing — using sc.exe delete"
        & sc.exe delete $serviceName | Out-Null
        Write-Ok "sc.exe delete completed"
    }
    Start-Sleep -Seconds 2
} else {
    Write-Info "Nothing to deregister"
}

Write-Step "Clean up service files"
if ($KeepFiles) {
    Write-Info "-KeepFiles set; leaving WinSW binaries + logs in place"
} else {
    foreach ($f in @($winSwExe, $winSwXml)) {
        if (Test-Path $f) {
            Remove-Item $f -Force
            Write-Ok "Removed $f"
        }
    }
    if (Test-Path $logsDir) {
        Remove-Item $logsDir -Recurse -Force
        Write-Ok "Removed $logsDir"
    }
}

Write-Step "Done"
Write-Info "ErsatzTV.exe + DB + cache are untouched."
Write-Info "Reinstall with: .\tools\install_ersatztv_service.ps1"
Write-Host ""
