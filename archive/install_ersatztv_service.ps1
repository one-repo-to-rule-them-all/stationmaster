#requires -RunAsAdministrator
<#
.SYNOPSIS
  Install ErsatzTV as a Windows service via WinSW, running under the current
  user account so AppData paths resolve to the existing ETV DB + cache.

.DESCRIPTION
  ErsatzTV ships as a standalone .exe with no service registration. After a
  reboot you have to click it manually. This installer wraps it with WinSW
  (a single-binary service wrapper) so it autostarts on boot.

  What this script does:
    1. Verifies ErsatzTV is NOT currently running. If it is, stops it.
    2. Downloads WinSW.NET4.exe from GitHub releases (pinned version).
    3. Copies tools/ersatztv-service.xml to %USERPROFILE%\ersatztv\
       as ErsatzTV.Service.xml.
    4. Renames the downloaded WinSW to ErsatzTV.Service.exe alongside it
       (WinSW matches its config XML by basename).
    5. Runs `ErsatzTV.Service.exe install` to register the service.
    6. Prompts via Get-Credential for the account the service should run as
       (defaults to current user). Applies it via `sc.exe config`.
    7. Grants that account "Log on as a service" rights.
    8. Starts the service and polls http://localhost:8409 until it responds.

  Idempotent: re-running uninstalls the existing service first.

.PARAMETER WinSwVersion
  WinSW release tag to download. Default v3.0.0-alpha.11 (the last release with
  a NET4 binary, which works on stock Windows without installing .NET 6).

.PARAMETER EtvDir
  Directory containing ErsatzTV.exe. Default %USERPROFILE%\ersatztv.

.PARAMETER ServiceAccount
  Username to run the service as. Default $env:USERNAME. Pass "LocalSystem"
  to run as SYSTEM (but then ErsatzTV's AppData path changes — see STEPS.md).

.PARAMETER SkipCredentialPrompt
  Skip the password prompt. Only valid with -ServiceAccount LocalSystem.

.EXAMPLE
  # Standard install — runs as you, prompts for your password:
  powershell -ExecutionPolicy Bypass -File tools\install_ersatztv_service.ps1

.EXAMPLE
  # Run as SYSTEM (requires DB migration to ProgramData — don't use unless
  # you've read STEPS.md Phase 13):
  .\install_ersatztv_service.ps1 -ServiceAccount LocalSystem -SkipCredentialPrompt
#>

param(
    [string]$WinSwVersion = "v3.0.0-alpha.11",
    [string]$EtvDir = (Join-Path $env:USERPROFILE "ersatztv"),
    [string]$ServiceAccount = $env:USERNAME,
    [switch]$SkipCredentialPrompt
)

$ErrorActionPreference = "Stop"
$serviceName = "ErsatzTV"
$winSwExe    = Join-Path $EtvDir "ErsatzTV.Service.exe"
$winSwXml    = Join-Path $EtvDir "ErsatzTV.Service.xml"
$logsDir     = Join-Path $EtvDir "logs"

# Source XML in the repo
$repoRoot   = Split-Path -Parent $PSScriptRoot
$sourceXml  = Join-Path $PSScriptRoot "ersatztv-service.xml"

function Write-Step($msg) {
    Write-Host ""
    Write-Host "==> $msg" -ForegroundColor Cyan
}

function Write-Ok($msg)    { Write-Host "  + $msg" -ForegroundColor Green }
function Write-Info($msg)  { Write-Host "    $msg" -ForegroundColor Gray }
function Write-Warn2($msg) { Write-Host "  ! $msg" -ForegroundColor Yellow }
function Write-Err2($msg)  { Write-Host "  X $msg" -ForegroundColor Red }

# ─── Preflight ────────────────────────────────────────────────────────────────
Write-Step "Preflight"

if (-not (Test-Path $sourceXml)) {
    Write-Err2 "Service XML not found at $sourceXml"
    Write-Err2 "Run this script from the stationmaster repo checkout."
    exit 2
}
Write-Ok "Found service XML : $sourceXml"

if (-not (Test-Path $EtvDir)) {
    Write-Err2 "ErsatzTV dir does not exist: $EtvDir"
    Write-Err2 "Did bootstrap.py Phase 6 complete?"
    exit 2
}

$etvExe = Join-Path $EtvDir "ErsatzTV.exe"
if (-not (Test-Path $etvExe)) {
    Write-Err2 "ErsatzTV.exe not found at $etvExe"
    exit 2
}
Write-Ok "Found ErsatzTV.exe : $etvExe"

# Stop running ErsatzTV (foreground or existing service) before we touch the DB.
$running = Get-Process -Name ErsatzTV -ErrorAction SilentlyContinue
if ($running) {
    Write-Warn2 "ErsatzTV.exe is running — stopping it before install"
    $existingSvc = Get-Service -Name $serviceName -ErrorAction SilentlyContinue
    if ($existingSvc -and $existingSvc.Status -eq 'Running') {
        Stop-Service -Name $serviceName -Force
    }
    Stop-Process -Name ErsatzTV -Force -ErrorAction SilentlyContinue
    Start-Sleep -Seconds 3
}

# Uninstall any prior service registration so we start clean.
$existingSvc = Get-Service -Name $serviceName -ErrorAction SilentlyContinue
if ($existingSvc) {
    Write-Warn2 "Existing '$serviceName' service found — removing for clean reinstall"
    if (Test-Path $winSwExe) {
        & $winSwExe uninstall | Out-Null
    } else {
        & sc.exe delete $serviceName | Out-Null
    }
    Start-Sleep -Seconds 2
}

# ─── Download WinSW ───────────────────────────────────────────────────────────
Write-Step "Download WinSW $WinSwVersion"

$winSwUrl = "https://github.com/winsw/winsw/releases/download/$WinSwVersion/WinSW.NET4.exe"
$tmpFile  = Join-Path $env:TEMP "WinSW.NET4.$WinSwVersion.exe"

if (Test-Path $tmpFile) {
    Write-Ok "Using cached download: $tmpFile"
} else {
    Write-Info "GET $winSwUrl"
    try {
        Invoke-WebRequest -Uri $winSwUrl -OutFile $tmpFile -UseBasicParsing
    } catch {
        Write-Err2 "Download failed: $_"
        Write-Err2 "Check the WinSW release page: https://github.com/winsw/winsw/releases"
        exit 3
    }
    Write-Ok "Downloaded ($([math]::Round((Get-Item $tmpFile).Length / 1KB)) KB)"
}

# ─── Lay down service files ──────────────────────────────────────────────────
Write-Step "Install service binaries to $EtvDir"

Copy-Item -Path $tmpFile  -Destination $winSwExe -Force
Copy-Item -Path $sourceXml -Destination $winSwXml -Force
New-Item -ItemType Directory -Force -Path $logsDir | Out-Null
Write-Ok "ErsatzTV.Service.exe  ($winSwExe)"
Write-Ok "ErsatzTV.Service.xml  ($winSwXml)"
Write-Ok "logs\                 ($logsDir)"

# ─── Register the service ────────────────────────────────────────────────────
Write-Step "Register Windows service"

& $winSwExe install
if ($LASTEXITCODE -ne 0) {
    Write-Err2 "WinSW install failed (exit $LASTEXITCODE)"
    exit 4
}
Write-Ok "Service '$serviceName' registered"

# ─── Configure logon account ─────────────────────────────────────────────────
Write-Step "Configure service logon account"

if ($ServiceAccount -eq "LocalSystem") {
    if (-not $SkipCredentialPrompt) {
        Write-Warn2 "LocalSystem chosen without -SkipCredentialPrompt — confirming"
        $confirm = Read-Host "Run as LocalSystem? ETV AppData will resolve to system profile (y/N)"
        if ($confirm -ne 'y') {
            Write-Err2 "Aborted by user. Re-run without -ServiceAccount LocalSystem."
            exit 5
        }
    }
    & sc.exe config $serviceName obj= "LocalSystem" | Out-Null
    Write-Ok "Service will run as LocalSystem"
    Write-Warn2 "Remember: ETV AppData is now %WINDIR%\System32\config\systemprofile\AppData\Local\ersatztv"
    Write-Warn2 "If you have not migrated the DB there, the service will start with an empty library."
} else {
    Write-Info "Service will run as: $ServiceAccount"
    Write-Info "Enter that account's password at the prompt."
    $cred = Get-Credential -UserName $ServiceAccount `
        -Message "Password for $ServiceAccount (service logon account)"
    if (-not $cred) {
        Write-Err2 "No credential supplied — aborting"
        exit 5
    }

    # `sc.exe config` parses the password from the command line. The
    # `password= ` syntax (note the trailing space) is required.
    $plainPw = $cred.GetNetworkCredential().Password
    $scOutput = & sc.exe config $serviceName obj= ".\$ServiceAccount" password= "$plainPw" 2>&1
    if ($LASTEXITCODE -ne 0) {
        Write-Err2 "sc.exe config failed: $scOutput"
        exit 5
    }
    Write-Ok "Service logon account set to .\$ServiceAccount"

    # Grant "Log on as a service" right. Without this the service fails to
    # start with error 1069 ("logon failure: the user has not been granted
    # the requested logon type").
    $tmpInf = Join-Path $env:TEMP "svc-logon-$([guid]::NewGuid()).inf"
    $tmpSdb = [System.IO.Path]::ChangeExtension($tmpInf, ".sdb")
    secedit /export /cfg $tmpInf /areas USER_RIGHTS | Out-Null
    $cfg = Get-Content $tmpInf -Raw
    if ($cfg -match 'SeServiceLogonRight\s*=\s*(.*)') {
        $current = $matches[1].Trim()
        # Resolve account SID and add if missing
        $sid = (New-Object System.Security.Principal.NTAccount($ServiceAccount)).Translate(
                [System.Security.Principal.SecurityIdentifier]).Value
        if ($current -notlike "*$sid*" -and $current -notlike "*$ServiceAccount*") {
            $newLine = "SeServiceLogonRight = $current,*$sid"
            $cfg = $cfg -replace 'SeServiceLogonRight\s*=\s*.*', $newLine
            Set-Content -Path $tmpInf -Value $cfg -Encoding Unicode
            secedit /configure /db $tmpSdb /cfg $tmpInf /areas USER_RIGHTS | Out-Null
            Write-Ok "Granted 'Log on as a service' to $ServiceAccount"
        } else {
            Write-Ok "'Log on as a service' already granted to $ServiceAccount"
        }
    }
    Remove-Item $tmpInf, $tmpSdb -Force -ErrorAction SilentlyContinue
}

# ─── Start + verify ──────────────────────────────────────────────────────────
Write-Step "Start service"

Start-Service -Name $serviceName
Write-Ok "Service started — polling http://localhost:8409"

$ok = $false
for ($i = 0; $i -lt 30; $i++) {
    Start-Sleep -Seconds 3
    try {
        $r = Invoke-WebRequest -Uri "http://localhost:8409/iptv/channels.m3u" `
            -UseBasicParsing -TimeoutSec 3 -ErrorAction Stop
        if ($r.StatusCode -eq 200) { $ok = $true; break }
    } catch {}
    Write-Host "." -NoNewline
}
Write-Host ""

if ($ok) {
    Write-Ok "ErsatzTV responding on :8409"
} else {
    Write-Warn2 "ErsatzTV not yet responding after 90s. Check the logs:"
    Write-Warn2 "  Get-Content '$logsDir\ErsatzTV.Service.out.log' -Tail 50 -Wait"
    Write-Warn2 "  Get-Content '$env:LOCALAPPDATA\ersatztv\logs\ersatztv$(Get-Date -Format yyyyMMdd).log' -Tail 50"
}

# ─── Final state ─────────────────────────────────────────────────────────────
Write-Step "Service state"
Get-Service -Name $serviceName | Format-List Name, Status, StartType
Write-Host ""
Write-Host "  Tail wrapper log : Get-Content '$logsDir\ErsatzTV.Service.out.log' -Tail 50 -Wait"
Write-Host "  Stop / start     : Stop-Service ErsatzTV  /  Start-Service ErsatzTV"
Write-Host "  Uninstall        : .\tools\uninstall_ersatztv_service.ps1"
Write-Host ""
