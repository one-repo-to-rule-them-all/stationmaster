# Run-it Steps

End-to-end on a fresh Windows box. ~25 minutes total — most of it waiting for the initial NAS scan in Phase 9.

> Run everything as **Administrator**. The script refuses to start otherwise. `net use /PERSISTENT`, `winget install` for the Jellyfin service, `Set-NetConnectionProfile`, `New-NetFirewallRule`, `Add-MpPreference`, and `taskkill` against system services all require elevation.

---

## 0. Sanity check: is the NAS reachable?

Skip if you already know it works. Otherwise from any PowerShell:

```powershell
Resolve-DnsName wdmycloud                        # should return an IP
Test-NetConnection wdmycloud -Port 445           # TcpTestSucceeded : True
net view \\wdmycloud                             # lists shares
```

If hostname doesn't resolve, find the NAS IP (router admin, or `arp -a` after pinging) and use that IP in `.env`'s `NAS_UNC_PATH` instead of the hostname.

---

## 1. Get the code on the box

```powershell
cd "C:\Users\rbjen\software_repos\Cowork OS\Projects\IoT\stationmaster"
```

(Or clone wherever you keep checkouts.)

## 2. Install Python deps

Python 3.10+ required.

```powershell
python --version    # check
pip install -r requirements.txt
```

## 3. Configure `.env`

```powershell
copy .env.example .env
notepad .env
```

Required edits:

- `JELLYFIN_ADMIN_USER` — defaults to your Windows username, which is usually fine
- `NAS_UNC_PATH` — defaults to `\\wdmycloud\Public`. Change to match your share if different (case-sensitive: `Public` vs `public`)
- `NAS_MOVIES_DIR` / `NAS_SHOWS_DIR` / `NAS_FITNESS_DIR` / `NAS_STANDUP_DIR` — subfolders under the share root. **If your media lives under `\\host\Public\Videos\<kind>` (which is common for WD MyCloud), prefix all four with `Videos\`** (e.g. `Videos\Movies`, `Videos\TV Shows`)

Leave `JELLYFIN_ADMIN_PASS` blank — the script generates a strong password and writes it back to `.env`. Same for `JELLYFIN_EXTRA_PASS` if you set `JELLYFIN_EXTRA_USER`.

## 4. Open an elevated PowerShell

Win+X → "Terminal (Admin)" → confirm UAC.

```powershell
cd "C:\Users\rbjen\software_repos\Cowork OS\Projects\IoT\stationmaster"
```

## 5. Run the bootstrap

```powershell
python bootstrap.py
```

What happens, in order:

| Phase | What's happening                                              | Time     |
|-------|---------------------------------------------------------------|----------|
| 1     | DNS + SMB-port preflight, then `net use Z: \\<host>\<share>`  | ~5s      |
| 2     | `winget install Jellyfin.Server`, service starts              | 2-5 min  |
| 2.5   | Set Wi-Fi to Private + add firewall rules (8096/7359/8409)    | ~5s      |
| 3     | Jellyfin startup wizard (Configuration → User → Complete)     | ~5s      |
| 4     | Add Movies / TV Shows / Fitness / Stand Up libraries to JF    | ~10s     |
| 5     | Optional: create second Jellyfin user                         | ~2s      |
| 5.5   | Add Defender exclusions for ErsatzTV dirs                     | ~5s      |
| 6     | Download + extract ErsatzTV from GitHub releases              | 1-3 min  |
| 7     | First-run ErsatzTV; wait for SQLite DB to appear              | ~30s     |
| 8     | Inject Library + LibraryPath + LocalLibrary rows pointing at NAS | ~2s   |
| 9     | Restart ErsatzTV + wait for scan to populate `MediaItem` (stable for 90s) | 5-30 min |
| 10    | Build 8 channels + collections + schedules + playouts         | ~10s     |
| 11    | Restart ErsatzTV so playouts materialize                      | ~30s-3 min |
| 12    | Add M3U tuner to Jellyfin Live TV                             | ~5s      |

If Phase 9 sits at "MediaItem count: 0" for more than 2 minutes, check `http://localhost:8409` → Libraries → make sure all four libraries are scanning. Click Scan on any that look idle.

## 6. Add the XMLTV guide manually in Jellyfin

Phase 12 wires up the M3U tuner but the XMLTV guide POST returns 404 on Jellyfin 10.10.x (known routing quirk). Add it through the UI — 30 seconds:

1. Browse to `http://localhost:8096`
2. Log in as `rbjen` with the password from `.env`
3. **Dashboard → Live TV → TV Guide Data Providers** → click `+` → **XMLTV**
4. **File or URL:** `http://<your-lan-ip>:8409/iptv/xmltv.xml`
5. Check **Enable for all tuner devices**
6. **Save**, then **Refresh Guide** on the same page

Within 60s, **Live TV → Guide** in the sidebar should show all 8 channels with real program info.

## 7. Verify it works

- **Local browser:** `http://localhost:8096` → Live TV → Guide → click a channel → it plays.
- **Phone / TV client:** open Jellyfin app → Add Server → `http://<your-lan-ip>:8096` → log in.

Find your LAN IP with:

```powershell
(Get-NetIPAddress -AddressFamily IPv4 | Where-Object { $_.IPAddress -notmatch '^(127|169|172\.\d+)' }).IPAddress
```

That returns your actual home-LAN IP (filtering out loopback, link-local, and Hyper-V/WSL virtual adapters).

## 8. If a channel just spins

Almost always one of these:

| Symptom in ErsatzTV log                                       | Fix                                                                                                |
|---------------------------------------------------------------|----------------------------------------------------------------------------------------------------|
| `Cannot build playout type None`                              | Re-run `python full_setup.py` — heals broken playouts in place (the upstream SCHEDULE_KIND bug)    |
| `UnableToLocatePlayoutItem ... from <now> to <future time>`   | First scheduled item is in the future. Either wait, or `DELETE FROM PlayoutAnchor + PlayoutItem`, then restart ErsatzTV |
| `_background.png ... in use by another process`               | Defender locking the cache. `Add-MpPreference -ExclusionPath "$env:LOCALAPPDATA\ersatztv"` + `Restart-Service WinDefend -Force` |
| `FFprobe at ... exited with code 1`                           | That specific media file is corrupt or unreadable. ErsatzTV skips it automatically                 |

Logs at: `http://localhost:8409/logs` (live UI) or `%LOCALAPPDATA%\ersatztv\logs\ersatztv<YYYYMMDD>.log`.

## 9. Re-running

The script is idempotent. To pick up at a specific phase:

```powershell
python bootstrap.py --skip-nas       # NAS already mounted
python bootstrap.py --skip-install   # Jellyfin + ErsatzTV already installed
python bootstrap.py --skip-wizard    # Jellyfin already provisioned
python bootstrap.py --skip-libs      # don't reconfigure libraries
python bootstrap.py --resume         # jump straight to channel-building
```

For Jellyfin-only re-wire after ErsatzTV is healthy:

```powershell
python full_setup.py --jellyfin-only `
  --jellyfin-user rbjen --jellyfin-password "<from-.env>"
```

---

## Phase 13. Autostart ErsatzTV on boot

`bootstrap.py` leaves ErsatzTV as a plain `.exe` you have to click after every reboot. Jellyfin already runs as a service (installed via `winget`), so when the box restarts you've got a silent partial outage — Jellyfin's Live TV channels go dark because the M3U/XMLTV tuner at `:8409` is down — until you manually launch `%USERPROFILE%\ersatztv\ErsatzTV.exe`.

This phase wraps ErsatzTV as a Windows service with [WinSW](https://github.com/winsw/winsw), and (more importantly) eliminates the mapped-drive dependency that would otherwise break the service on cold boot.

### 13.1 Convert LibraryPaths from `Z:\` to UNC

Mapped drives are per-interactive-session. Even when a Windows service runs as your own user account, it doesn't see `net use` drive letters. As long as ErsatzTV's `LibraryPath` rows point at `Z:\Videos\...`, the scanner will report "path not found" the moment we promote it to a service.

The fix: point ErsatzTV directly at `\\wdmycloud\Public\Videos\...`. SMB resolves identically from a service or an interactive session.

```powershell
# 1. Stop ErsatzTV (the migrator refuses to run while it's up).
taskkill /F /IM ErsatzTV.exe

# 2. Dry-run first — confirm what will change without touching the DB.
python tools\migrate_libraries_to_unc.py

# 3. Apply. Snapshots the SQLite DB to ersatztv.sqlite3.<ts>.bak first.
python tools\migrate_libraries_to_unc.py --commit
```

The migrator nulls `LastScan` on every rewritten path so ErsatzTV re-scans against the UNC paths on next start. With ~3,500 MediaItems the rescan finishes in well under 5 minutes (it's just confirming files are still where it expects).

> The Z:\ mapping itself still works for any interactive tooling (`tools\rescan_libraries.py` etc.). We're not removing it, just removing ErsatzTV's dependency on it.

### 13.2 Install the service

Run from an **elevated** PowerShell. The installer prompts for your account password via `Get-Credential` so it's never typed into a command-line history.

```powershell
powershell -ExecutionPolicy Bypass -File tools\install_ersatztv_service.ps1
```

What it does, in order:

| Step | What                                                                                  |
|------|---------------------------------------------------------------------------------------|
| 1    | Stops ErsatzTV if it's running                                                        |
| 2    | Downloads `WinSW.NET4.exe` (cached in `%TEMP%`) from the pinned WinSW release         |
| 3    | Drops `ErsatzTV.Service.exe` + `ErsatzTV.Service.xml` next to `ErsatzTV.exe`          |
| 4    | Runs `WinSW install` to register the service                                          |
| 5    | Prompts for your password, applies `sc.exe config obj=` + grants "Log on as a service" |
| 6    | Starts the service and polls `:8409` until it responds                                |

The service config (`tools/ersatztv-service.xml`) sets `<delayedAutoStart>true</delayedAutoStart>` and depends on `LanmanWorkstation`, so on cold boot the SMB client comes up before ErsatzTV tries to enumerate `\\wdmycloud\Public`.

### 13.3 Verify

```powershell
# Service state
Get-Service ErsatzTV     # StartType: Automatic (Delayed), Status: Running

# HTTP smoke test
Invoke-WebRequest http://localhost:8409/iptv/channels.m3u -UseBasicParsing |
    Select-Object StatusCode, @{N='Bytes';E={$_.RawContentLength}}

# Wrapper log (start/stop events, stdout/stderr capture)
Get-Content "$env:USERPROFILE\ersatztv\logs\ErsatzTV.Service.out.log" -Tail 50

# ETV's own log (scan progress, FFmpeg errors)
Get-Content "$env:LOCALAPPDATA\ersatztv\logs\ersatztv$(Get-Date -Format yyyyMMdd).log" -Tail 50

# Confirm the rescan picked up media on UNC paths
python tools\rescan_libraries.py    # MediaItem count should match pre-migration
```

End-to-end check: reboot the box, log in, and within ~2 minutes (delayed-start window) hit `http://localhost:8096` → Live TV → Guide. Channels should populate without you touching ErsatzTV.

### 13.4 Trade-offs you took on

**Password rotation breaks the service.** If you change your Windows password, the service's stored credential goes stale and it fails to start at next boot with error 1069. Re-run `tools\install_ersatztv_service.ps1` to re-prompt for the new password.

**You're not running as LocalSystem.** That's deliberate — LocalSystem doesn't have access to your `%LOCALAPPDATA%\ersatztv` data, and migrating it to `C:\ProgramData\ersatztv` is a separate cutover. If you want to make that move later, the install script supports `-ServiceAccount LocalSystem -SkipCredentialPrompt` and you'll need to update `ETV_DB_PATH` in `.env` to point at the new location first.

**The NAS remount Task Scheduler entry from STEPS.md §8 is no longer load-bearing for ErsatzTV.** It still helps any interactive tooling that uses `Z:\`. Leave it in place.

### 13.5 Uninstall / reinstall

```powershell
# Remove the service wrapping (leaves ErsatzTV.exe + DB + cache alone)
powershell -ExecutionPolicy Bypass -File tools\uninstall_ersatztv_service.ps1

# Reinstall (e.g. after editing ersatztv-service.xml)
.\tools\install_ersatztv_service.ps1
```
