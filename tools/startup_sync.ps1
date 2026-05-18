# startup_sync.ps1
# Self-healing startup script for the stationmaster stack. Runs every login
# (via scheduled task) and brings the stack back to a working state.
#
# Pipeline (idempotent, fail-soft -- each step logs + continues):
#   1. Mount NAS Z: (waits for SMB port to be reachable)
#   2. Start ErsatzTV if down, wait for HTTP API
#   3. Wait for Jellyfin HTTP API
#   4. Detect current LAN IP
#   5. Compare JF tuner/provider URLs to current IP; re-register if stale
#   6. Trigger JF Refresh Channels + Refresh Guide
#
# All output -> %LOCALAPPDATA%\stationmaster\startup_sync.log
# Credentials read from repo .env -- no secrets in this file.

$SCRIPT_VERSION = '2026-05-12-r2'

$ErrorActionPreference = 'Continue'

# --- Paths --------------------------------------------------------------
$repoRoot = Split-Path -Parent $PSScriptRoot
$envFile  = Join-Path $repoRoot '.env'
$logDir   = Join-Path $env:LOCALAPPDATA 'stationmaster'
$logFile  = Join-Path $logDir 'startup_sync.log'

New-Item -ItemType Directory -Force -Path $logDir | Out-Null

function Log {
    param([string]$Level, [string]$Msg)
    $line = "[{0}] [{1}] {2}" -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $Level, $Msg
    Add-Content -Path $logFile -Value $line -Encoding UTF8
    # When run by Task Scheduler with -WindowStyle Hidden, console writes
    # are dropped -- that's fine, the log file is the source of truth.
    Write-Host $line
}

Log INFO "=== startup_sync.ps1 v$SCRIPT_VERSION starting ==="
Log INFO "user=$env:USERNAME  computer=$env:COMPUTERNAME  ps=$($PSVersionTable.PSVersion)"

$failureCount = 0


# --- Parse .env (encoding-safe) -----------------------------------------
function Read-EnvFile {
    param([string]$Path)
    $h = @{}
    if (-not (Test-Path $Path)) { return $h }
    # Read as UTF8; strip BOM if present
    $content = [System.IO.File]::ReadAllText($Path, [System.Text.Encoding]::UTF8)
    foreach ($line in ($content -split "`r?`n")) {
        $line = $line.Trim()
        if (-not $line -or $line.StartsWith('#')) { continue }
        if ($line -match '^([^=]+?)\s*=\s*(.*)$') {
            $k = $matches[1].Trim()
            $v = $matches[2].Trim()
            # Strip surrounding quotes if present
            if (($v.StartsWith('"') -and $v.EndsWith('"')) -or
                ($v.StartsWith("'") -and $v.EndsWith("'"))) {
                $v = $v.Substring(1, $v.Length - 2)
            }
            $h[$k] = $v
        }
    }
    return $h
}

$envvars = Read-EnvFile $envFile
if ($envvars.Count -eq 0) {
    Log ERROR "could not read .env at $envFile -- aborting"
    exit 2
}

$NAS_UNC      = $envvars['NAS_UNC_PATH']
$NAS_DRIVE    = if ($envvars['NAS_DRIVE_LETTER']) { $envvars['NAS_DRIVE_LETTER'] } else { 'Z:' }
$JF_USER      = $envvars['JELLYFIN_ADMIN_USER']
$JF_PASS      = $envvars['JELLYFIN_ADMIN_PASS']
$JF_HOST      = if ($envvars['JELLYFIN_HOST']) { $envvars['JELLYFIN_HOST'] } else { 'http://localhost:8096' }
$ETV_HOST     = if ($envvars['ETV_HOST']) { $envvars['ETV_HOST'] } else { 'http://localhost:8409' }
$ETV_EXE      = if ($envvars['ETV_EXE_PATH']) { $envvars['ETV_EXE_PATH'] } else { "$env:USERPROFILE\ersatztv\ErsatzTV.exe" }

foreach ($var in @(
    @{Name='NAS_UNC_PATH';        Value=$NAS_UNC},
    @{Name='JELLYFIN_ADMIN_USER'; Value=$JF_USER},
    @{Name='JELLYFIN_ADMIN_PASS'; Value=$JF_PASS}
)) {
    if (-not $var.Value) {
        Log ERROR "$($var.Name) missing from .env -- aborting"
        exit 2
    }
}


# --- Helper: extract host from UNC path safely --------------------------
function Get-UncHost {
    param([string]$Unc)
    # UNC is \\host\share[\...]; we want "host"
    $parts = $Unc.Trim('\') -split '\\'
    if ($parts.Count -ge 1 -and $parts[0]) { return $parts[0] }
    return $null
}


# --- Step 1: NAS mount --------------------------------------------------
Log INFO "Step 1: Ensure $NAS_DRIVE is mapped to $NAS_UNC"
if (Test-Path "$NAS_DRIVE\") {
    Log OK   "  $NAS_DRIVE already mapped and reachable"
} else {
    $nasHost = Get-UncHost -Unc $NAS_UNC
    if (-not $nasHost) {
        Log ERROR "  could not parse hostname from NAS_UNC_PATH=$NAS_UNC -- skipping"
        $failureCount++
    } else {
        # Clear any zombie mapping first
        & net use $NAS_DRIVE /delete /yes 2>&1 | Out-Null
        Start-Sleep -Seconds 1

        # Wait up to 90s for SMB port to be available (Wi-Fi may still be
        # negotiating at logon time)
        Log INFO "  waiting for SMB port 445 on $nasHost (up to 90s)..."
        $smbUp = $false
        for ($i = 0; $i -lt 18; $i++) {
            $smb = Test-NetConnection -ComputerName $nasHost -Port 445 `
                -InformationLevel Quiet -WarningAction SilentlyContinue
            if ($smb) { $smbUp = $true; break }
            Start-Sleep -Seconds 5
        }
        if (-not $smbUp) {
            Log ERROR "  SMB 445 never reachable on $nasHost -- can't mount NAS"
            $failureCount++
        } else {
            $netUseOut = & net use $NAS_DRIVE $NAS_UNC /PERSISTENT:YES 2>&1
            if (Test-Path "$NAS_DRIVE\") {
                Log OK   "  $NAS_DRIVE mapped to $NAS_UNC"
            } else {
                Log ERROR "  net use failed: $netUseOut"
                $failureCount++
            }
        }
    }
}


# --- Helper: wait for an HTTP endpoint to respond -----------------------
function Wait-ForHttp {
    param(
        [string]$Url,
        [int]$TimeoutSec = 90,
        [int]$IntervalSec = 3
    )
    $deadline = (Get-Date).AddSeconds($TimeoutSec)
    while ((Get-Date) -lt $deadline) {
        try {
            $r = Invoke-WebRequest -Uri $Url -UseBasicParsing -TimeoutSec 3 -ErrorAction Stop
            return $r
        } catch {
            Start-Sleep -Seconds $IntervalSec
        }
    }
    return $null
}


# --- Step 2: ETV up -----------------------------------------------------
Log INFO "Step 2: Ensure ErsatzTV is running"
if (Get-Process ErsatzTV -ErrorAction SilentlyContinue) {
    Log OK   "  ErsatzTV process already running"
} else {
    if (-not (Test-Path $ETV_EXE)) {
        Log ERROR "  ETV_EXE_PATH not found: $ETV_EXE -- skipping ETV/JF setup"
        $failureCount++
    } else {
        Start-Process -FilePath $ETV_EXE -WindowStyle Hidden -WorkingDirectory (Split-Path -Parent $ETV_EXE)
        Log OK   "  launched: $ETV_EXE"
    }
}

$etvResp = Wait-ForHttp -Url "$ETV_HOST/iptv/channels.m3u" -TimeoutSec 120
if ($etvResp) {
    $chans = ($etvResp.Content -split "`n" | Where-Object { $_ -like "#EXTINF*" }).Count
    Log OK   "  ETV API up, $chans channels in M3U"
} else {
    Log ERROR "  ETV API never responded in 120s -- skipping JF setup"
    Log INFO  "=== finished with errors (failureCount=$failureCount) ==="
    exit 5
}


# --- Step 3: Wait for Jellyfin ------------------------------------------
Log INFO "Step 3: Wait for Jellyfin HTTP API"
$jfResp = Wait-ForHttp -Url "$JF_HOST/System/Info/Public" -TimeoutSec 120
if (-not $jfResp) {
    Log ERROR "  Jellyfin API never responded -- aborting"
    Log INFO  "=== finished with errors (failureCount=$failureCount) ==="
    exit 6
}
try {
    $jfVer = ($jfResp.Content | ConvertFrom-Json).Version
    Log OK   "  Jellyfin up, version $jfVer"
} catch {
    Log OK   "  Jellyfin up (version parse failed: $_)"
}


# --- Step 4: Detect current LAN IP --------------------------------------
Log INFO "Step 4: Detect current LAN IP"
$lanIp = $null
try {
    $s = New-Object System.Net.Sockets.Socket(
        [System.Net.Sockets.AddressFamily]::InterNetwork,
        [System.Net.Sockets.SocketType]::Dgram,
        [System.Net.Sockets.ProtocolType]::Udp)
    $s.Connect("8.8.8.8", 80)
    $lanIp = $s.LocalEndPoint.Address.ToString()
    $s.Close()
} catch {
    Log ERROR "  could not detect LAN IP: $_  -- skipping JF reconfiguration"
    Log INFO  "=== finished with errors (failureCount=$($failureCount+1)) ==="
    exit 7
}
Log OK   "  current LAN IP: $lanIp"
$currentLan = "http://${lanIp}:8409"


# --- Step 5: JF auth + compare URLs -------------------------------------
Log INFO "Step 5: Authenticate to JF and check tuner/provider URLs"
# Use ConvertTo-Json so passwords with quotes/backslashes survive
$authBody = @{ Username = $JF_USER; Pw = $JF_PASS } | ConvertTo-Json -Compress
$authHeaders = @{
    'X-Emby-Authorization' = 'MediaBrowser Client="startup_sync", Device="startup_sync", DeviceId="startup_sync", Version="1"'
}
try {
    $tokResp = Invoke-RestMethod -Uri "$JF_HOST/Users/AuthenticateByName" -Method POST `
        -Headers $authHeaders -ContentType "application/json" `
        -Body $authBody -ErrorAction Stop
    $tok = $tokResp.AccessToken
} catch {
    Log ERROR "  JF auth failed: $_"
    Log INFO  "=== finished with errors (failureCount=$($failureCount+1)) ==="
    exit 8
}
Log OK   "  authenticated as $JF_USER"

try {
    $cfg = Invoke-RestMethod -Uri "$JF_HOST/System/Configuration/livetv" `
        -Headers @{ "X-Emby-Token" = $tok } -ErrorAction Stop
} catch {
    Log ERROR "  could not read /System/Configuration/livetv: $_"
    $failureCount++
    $cfg = $null
}

if ($cfg) {
    $tuners = @($cfg.TunerHosts    | Where-Object { $_.Url  -match '/iptv/channels\.m3u' })
    $provs  = @($cfg.ListingProviders | Where-Object {
        ($_.Path -match '/iptv/xmltv\.xml') -or ($_.Url -match '/iptv/xmltv\.xml')
    })

    function Test-Stale {
        param($Url, $Lan)
        if (-not $Url) { return $true }
        # OK if pointing at current LAN IP or localhost
        if ($Url -like "$Lan*")             { return $false }
        if ($Url -like "http://localhost:*") { return $false }
        if ($Url -like "http://127.0.0.1:*") { return $false }
        return $true
    }

    $staleTuners = @($tuners | Where-Object { Test-Stale $_.Url $currentLan })
    $staleProvs  = @($provs  | Where-Object {
        $u = if ($_.Path) { $_.Path } else { $_.Url }
        Test-Stale $u $currentLan
    })

    Log INFO "  tuners: $($tuners.Count) total, $($staleTuners.Count) stale"
    Log INFO "  providers: $($provs.Count) total, $($staleProvs.Count) stale"

    $needRereg = ($staleTuners.Count -gt 0) -or ($staleProvs.Count -gt 0) `
              -or ($tuners.Count -eq 0)    -or ($provs.Count -eq 0)

    if (-not $needRereg) {
        Log OK   "  JF state matches current LAN IP -- no changes needed"
    } else {
        Log WARN "  re-registering tuner + provider with current LAN IP"

        foreach ($t in $staleTuners) {
            try {
                Invoke-RestMethod -Uri "$JF_HOST/LiveTv/TunerHosts?id=$($t.Id)" `
                    -Method DELETE -Headers @{ "X-Emby-Token" = $tok } -ErrorAction Stop | Out-Null
                Log OK   "    deleted stale tuner: $($t.Url)"
            } catch {
                Log WARN "    delete tuner $($t.Id) failed: $_"
            }
        }
        foreach ($p in $staleProvs) {
            $u = if ($p.Path) { $p.Path } else { $p.Url }
            try {
                Invoke-RestMethod -Uri "$JF_HOST/LiveTv/ListingProviders?id=$($p.Id)" `
                    -Method DELETE -Headers @{ "X-Emby-Token" = $tok } -ErrorAction Stop | Out-Null
                Log OK   "    deleted stale provider: $u"
            } catch {
                Log WARN "    delete provider $($p.Id) failed: $_"
            }
        }

        # Invoke full_setup.py to re-register
        Log INFO "  invoking full_setup.py to re-register"
        $py = $null
        foreach ($cmd in @('python', 'py')) {
            $found = Get-Command $cmd -ErrorAction SilentlyContinue
            if ($found) { $py = $found.Source; break }
        }
        if (-not $py) {
            Log ERROR "    python not found in PATH -- can't re-register"
            $failureCount++
        } else {
            Push-Location $repoRoot
            try {
                & $py "full_setup.py" --jellyfin-user $JF_USER --jellyfin-password $JF_PASS 2>&1 |
                    ForEach-Object { Log INFO "    | $_" }
                if ($LASTEXITCODE -eq 0) {
                    Log OK "  full_setup.py completed cleanly"
                } else {
                    Log ERROR "  full_setup.py exited with $LASTEXITCODE"
                    $failureCount++
                }
            } finally {
                Pop-Location
            }
        }
    }
}


# --- Step 6: Trigger JF guide refresh -----------------------------------
Log INFO "Step 6: Trigger JF Refresh Channels + Refresh Guide"
try {
    $tasks = Invoke-RestMethod -Uri "$JF_HOST/ScheduledTasks" `
        -Headers @{ "X-Emby-Token" = $tok } -ErrorAction Stop
    # Dedupe: pick at most one task per category by Id
    $triggered = @{}
    foreach ($pattern in @('refresh.*guide|guide.*refresh', 'refresh.*channel|tuner.*refresh')) {
        $task = $tasks | Where-Object { $_.Name -match $pattern } | Select-Object -First 1
        if ($task -and -not $triggered.ContainsKey($task.Id)) {
            try {
                Invoke-RestMethod -Uri "$JF_HOST/ScheduledTasks/Running/$($task.Id)" `
                    -Method POST -Headers @{ "X-Emby-Token" = $tok } -ErrorAction Stop | Out-Null
                Log OK   "  triggered: $($task.Name)"
                $triggered[$task.Id] = $true
            } catch {
                Log WARN "  trigger '$($task.Name)' failed: $_"
            }
        }
    }
    if ($triggered.Count -eq 0) {
        Log WARN "  no matching refresh tasks found"
    }
} catch {
    Log WARN "  could not list scheduled tasks: $_"
}


# --- Summary ------------------------------------------------------------
if ($failureCount -eq 0) {
    Log OK   "=== startup_sync.ps1 finished cleanly ==="
} else {
    Log WARN "=== startup_sync.ps1 finished with $failureCount failure(s) ==="
}
Log INFO ""
exit $failureCount
