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
