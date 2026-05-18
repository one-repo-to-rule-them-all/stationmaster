# stationmaster

> WD MyCloud (or any SMB NAS) -> Jellyfin -> ErsatzTV -> 100+ live IP channels in Jellyfin's Live TV. One Windows box. One command. ~25 minutes wall-clock from a fresh clone.

## What you get

- **Jellyfin** installed, configured, with admin + media-only users, generated passwords saved to `.env`
- **ErsatzTV** installed, libraries pointing at your NAS, scanned, with auto-generated channels (one per show with 10+ episodes, one per movie franchise with 2+ films, plus 8 manual category channels)
- **Live TV in Jellyfin** with EPG guide, M3U tuner registered at `localhost`, simultaneous-stream cap raised to 4
- **Self-healing logon script** that re-mounts the NAS, starts ETV if down, and reconciles JF tuner state — runs on every login via Windows Task Scheduler
- **`tools/diagnose.py`** — one-shot health checker that tells you exactly what's broken and how to fix it

## Quick start (fresh clone)

```powershell
# 1. Clone
git clone https://github.com/your-org/stationmaster.git
cd stationmaster

# 2. Python deps
pip install -r requirements.txt

# 3. One-command setup (elevated PowerShell — needs admin for service install,
#    drive mapping, firewall rules, Defender exclusions)
python bootstrap.py
```

That's it. On first run `bootstrap.py` will:

1. Auto-create `.env` from `.env.example` and prompt you for the NAS UNC path
2. Mount the NAS to `Z:`
3. Install Jellyfin via `winget`
4. Install ErsatzTV (downloads native Windows build)
5. Run Jellyfin first-run wizard, **generate a strong admin password**, save it back to `.env`
6. Add Jellyfin media libraries (Movies, TV Shows, Fitness, Stand Up Comedy)
7. Provision ErsatzTV libraries via direct DB write (pointing at your NAS)
8. Wait for ETV to scan everything
9. Build channels (`full_setup.py`)
10. Register the M3U tuner + XMLTV provider in Jellyfin (both pointing at `localhost`)
11. Print a summary with your generated admin password + URLs

After completion: open `http://localhost:8096`, sign in as the admin user, Live TV is configured.

## Tested versions

This stack is validated end-to-end on the **exact** versions below. Both auto-install via `bootstrap.py` — these are what we test against.

| Component | Version | Notes |
|---|---|---|
| Jellyfin Server | **10.11.8** | Installed via `winget`. <https://jellyfin.org/downloads/server> |
| ErsatzTV | **v26.5.1 (legacy)** for `win-x64` | Auto-downloaded from <https://github.com/ErsatzTV/legacy/releases> |
| Python | **3.10+** (tested 3.11, 3.13) | <https://www.python.org/downloads/windows/> |
| Windows | **10 or 11**, x64 | |

> **Why ErsatzTV "legacy"?** The legacy branch produces a native Windows build with a stable SQLite schema this repo's tools target. The new `ErsatzTV/ErsatzTV` mainline branch has diverged significantly and is not supported here.

## When something's wrong: `diagnose.py`

Single command tells you the health of every layer and prints fix commands for each failure:

```powershell
python tools\diagnose.py
```

Output looks like:

```
stationmaster diagnose
  Repo : C:\...\stationmaster
  ETV  : http://localhost:8409
  JF   : http://localhost:8096

  [+] ENV       .env loaded
  [+] NAS       Z: mounted, accessible
  [+] FFMPEG    ffmpeg present + libx264 available
  [+] ETV       process running
  [+] ETVAPI    API up, 98 channels in M3U
  [+] ETVDB     healthy: 4 libraries, 5294 media items, 98 channels
  [+] JFAPI     Jellyfin up, version 10.11.8
  [+] JFCFG     tuner: http://localhost:8409/iptv/channels.m3u (TunerCount=4)
  [+] JFEPG     provider: http://localhost:8409/iptv/xmltv.xml
  [+] STREAM    streaming at ~262 KB/s (8041324 bytes/5s)
  [+] EPG       XMLTV 2,247,372 bytes (2,194 KB)

Summary:  12 ok  0 warn  0 fail  0 skip
Stack is healthy.
```

When something fails, each failure prints a `try:` line with the exact fix command. Common patterns:

| Symptom | What diagnose says | Fix |
|---|---|---|
| Live TV won't play | `[X] ETV   process not running` | Start `ErsatzTV.exe` (diagnose tells you the path) |
| Wrong EPG / mismatched programs | `[!] JFCFG  N duplicate ETV tuners` | `python tools\jf_cleanup_dups.py --apply ...` |
| 0 channels, 0 media | `[X] ETVDB  no libraries configured` | `python tools\factory_reset.py --yes ...` |
| "Playback Error" in JF | `[X] STREAM only N bytes in 5s — FFmpeg or playout broken` | Check ETV log; if persistent, run `tools\fix_playout_crash.py` |

`diagnose --fix` will run safe automatic fixes (mount NAS, start ETV) inline. Anything destructive (touching the DB, JF config) requires the explicit tool.

## Day-2 operations

After the initial bootstrap, the only commands you'll ever run:

| Situation | Command |
|---|---|
| Added new media to the NAS — want it in channels | `python tools\full_cleanup.py --apply` |
| Something is broken, want to know what | `python tools\diagnose.py` |
| Everything is broken, want a clean rebuild | `python tools\factory_reset.py --yes --jf-user $USER --jf-pass $PASS` |
| Just JF channels disappeared (likely tuner dups) | `python tools\jf_cleanup_dups.py --apply --user $USER --password $PASS` |

`full_cleanup.py` is the 7-stage maintenance pipeline:

1. Reorg fitness library into per-program folders
2. Reorg stand-up library into per-comedian folders
3. Cleanup docs (PDFs/JPGs into `_docs/`, promote `Cover.jpg` -> `poster.jpg`, delete junk)
4. Remove empty folders
5. Reset ETV playout state (force rebuild)
6. Restart ETV, wait for scan
7. Rebuild channels with current media

Idempotent — re-runnable at any time.

## Self-healing on every login

Install the startup task once:

```powershell
# Elevated PowerShell
powershell -ExecutionPolicy Bypass -File .\tools\install_startup_sync_task.ps1
```

After this, every time you log in:

- NAS remounts if missing (waits up to 90s for SMB to be reachable — handles slow Wi-Fi at logon)
- ETV starts if down, waits for its API
- JF tuner URLs get reconciled if `JF_ETV_URL` changed
- Refresh Channels + Refresh Guide tasks fire so EPG re-syncs

All actions log to `%LOCALAPPDATA%\stationmaster\startup_sync.log`.

## How the schedule and EPG actually work

When something goes wrong with Live TV, the failure is almost always in the chain between three things: what ErsatzTV streams, what shows up in Jellyfin's channel list, and what the guide displays.

### Data flow inside ErsatzTV

```
Channel #N "Animaniacs"
   └── ProgramSchedule  (defines play order: in-order OR shuffle)
         └── Collection "Animaniacs Collection"
               └── CollectionItems -> MediaItems (the 99 Animaniacs episodes)
                                     ↑
                                     scoped by patterns in CHANNEL_DEFS
                                     or by auto-show / auto-franchise rules
   └── Playout (computed timeline: program X plays 9:00pm-9:30pm, etc.)
         └── PlayoutItems (one row per scheduled program slot)
```

`full_setup.py` writes the first three (Channel, ProgramSchedule, Collection + items). ETV's background service computes the `Playout` — a concrete sequence of `(start_time, end_time, media_item_id)` rows — by walking the Collection in the order the Schedule says.

- **TV shows (`ORDER_IN_ORDER`)**: walks episodes by `(Season, Episode)` ascending. Animaniacs starts at S1E1, plays through, loops. No randomization.
- **Generic / catch-all channels (`ORDER_SHUFFLE`)**: random pick from the Collection.

### How that reaches Jellyfin

ETV exposes two HTTP endpoints:

| Endpoint | Drives | Contents |
|---|---|---|
| `/iptv/channels.m3u` | JF's channel list | One `#EXTINF` line per channel + a stream URL |
| `/iptv/xmltv.xml` | JF's EPG | `<channel>` + many `<programme>` entries |

The wire that ties them together is the **channel id**. ETV emits the same string for both — typically `C<channel-number>.<channel-id>.ersatztv.org`. As long as those two match, the guide is correct.

### Common breakage modes (in rough order of likelihood)

1. **Duplicate tuners in Jellyfin** — JF 10.11 moved configured-tuner reads off `/LiveTv/Info`, so older `full_setup.py` builds added duplicates each run. `tools/jf_cleanup_dups.py` cleans up; `full_setup.py` now auto-prunes.
2. **Channel numbers with gaps** — JF's internal channel-row index drifts when numbers aren't sequential. `full_setup.py` now renumbers 1..N as a final step.
3. **Stale JF channel cache** — JF doesn't fully purge old channel rows when a tuner is deleted. Fix: `factory_reset.py`.
4. **Never refreshed the guide** — `full_setup.py` triggers both `Refresh Channels` and `Refresh Guide` after wiring.

If the guide ever shows wrong programmes again, the diagnostic is: compare `tvg-id` in the M3U against `<channel id>` in the XMLTV for that channel — if they don't match, it's an ETV emission bug; if they do match, it's a JF cache problem.

## Repo layout

```
stationmaster/
├── bootstrap.py                  # 12-phase one-command installer (Windows)
├── full_setup.py                 # ErsatzTV channel builder + JF wire-up
├── tools/
│   ├── diagnose.py               # health check — START HERE when broken
│   ├── factory_reset.py          # clean-slate rebuild
│   ├── full_cleanup.py           # 7-stage maintenance pipeline
│   ├── cleanup_docs.py           # poster promotion + doc tucking + junk delete
│   ├── jf_cleanup_dups.py        # prune duplicate JF tuners/providers
│   ├── fix_playout_crash.py      # recover from UNIQUE constraint crash loops
│   ├── find_etv_duplicates.py    # orphan + dup MediaItem cleanup
│   ├── verify_schedule.py        # guide-vs-playout drift diagnostic
│   ├── reorg_fitness.py          # bin fitness videos by program
│   ├── reorg_standup.py          # bin standup videos by comedian
│   ├── reorg_movies.py           # bin movies into <bin>/<Title>/<file>
│   ├── reorg_into_seasons.py     # flatten TV episodes into Season NN/
│   ├── list_channel_contents.py
│   ├── list_fitness_paths.py
│   ├── diagnose_show.py          # why did ETV scan show X then drop it
│   ├── audit_movies.py
│   ├── rescan_libraries.py
│   ├── delete_channels.py
│   ├── create_media_user.py
│   ├── startup_sync.ps1          # logon-time self-healer
│   ├── install_startup_sync_task.ps1
│   ├── install_nas_remount_task.ps1
│   └── README.md
├── archive/                      # superseded / one-off scripts (kept for reference)
├── docs/
│   └── discovered.txt            # snapshot of `python full_setup.py --discover`
├── .env.example
├── requirements.txt
└── README.md   CHANGELOG.md
```

## Configuration

All settings live in `.env` (auto-created from `.env.example` on first run).

### Key settings

| Variable | Default | Notes |
|---|---|---|
| `NAS_UNC_PATH` | `\\wdmycloud\Public` | SMB share root. Prompted on first `bootstrap.py` run. |
| `NAS_DRIVE_LETTER` | `Z:` | Where the NAS gets mapped. Per-user, not system. |
| `NAS_MOVIES_DIR` etc. | `Movies`, `TV Shows`, `Fitness`, `Stand Up Comedy` | Subfolders under share root. If your media is at `\\host\share\Videos\Movies`, set `NAS_MOVIES_DIR=Videos\Movies`. `factory_reset.py` auto-detects this. |
| `JELLYFIN_ADMIN_USER` | `%USERNAME%` | Admin user. |
| `JELLYFIN_ADMIN_PASS` | _generated_ | Leave blank for auto-generated strong password; bootstrap writes it back to `.env`. |
| `JELLYFIN_MEDIA_USER` | `media` | View-only Live TV user for TV/phone clients. Password `media123` by default. |
| `JF_ETV_URL` | `http://localhost:8409` | URL JF uses to fetch M3U/XMLTV. Localhost insulates from DHCP rotations. Only override if JF and ETV are on different machines. |
| `JF_TUNER_COUNT` | `4` | Simultaneous stream cap. 4 prevents "M3U simultaneous stream limit reached". |
| `AUTO_SHOWS_MIN` | unset | Per-show channels for shows with N+ episodes. Set to `10` for typical use. |
| `AUTO_MOVIES_MIN` | unset | Per-franchise channels for franchises with N+ films. Set to `2` for typical use. |

## Re-running and partial flows

```powershell
python bootstrap.py --skip-nas       # NAS already mounted
python bootstrap.py --skip-install   # JF + ETV already installed
python bootstrap.py --skip-wizard    # JF already initialized
python bootstrap.py --skip-libs      # libraries already configured
python bootstrap.py --resume         # skip NAS + install + wizard, keep libs
```

Every script in `tools/` is dry-run by default. Add `--apply` to commit.

## Troubleshooting

The first command is always:

```powershell
python tools\diagnose.py
```

It tells you which layer is broken and prints the exact fix command. Below are the most-likely fixes for each `[X]` from diagnose, in the order they'd typically appear.

### `[X] NAS  drive Z: not mounted`

```powershell
net use Z: \\wdmycloud\Public /PERSISTENT:YES
```

If `net use` says "device name already in use" but `Test-Path Z:\` is False, you have a zombie mapping:

```powershell
net use Z: /delete /yes
net use Z: \\wdmycloud\Public /PERSISTENT:YES
```

### `[X] FFMPEG  ffmpeg not found`

```powershell
winget install --id Gyan.FFmpeg
```

Note that ErsatzTV ships its own `ffmpeg.exe` in its install directory — `diagnose.py` checks there first, so this only triggers if both that and PATH are missing.

### `[X] ETV  process not running` after a recent reboot

ErsatzTV doesn't auto-start. The installed startup task handles this on next logon. Manually:

```powershell
Start-Process "$env:USERPROFILE\ersatztv\ErsatzTV.exe"
```

### `[X] ETVDB  no libraries configured` (DB was wiped)

```powershell
python tools\factory_reset.py --yes --jf-user $USER --jf-pass $PASS
```

This re-creates libraries pointing at the NAS without touching your media files.

### `[!] JFCFG  N duplicate ETV tuners`

```powershell
python tools\jf_cleanup_dups.py --apply --user $USER --password $PASS
```

### `[X] STREAM  only N bytes in 5s`

ETV is producing zero or tiny output for the test channel. Most often this means:

- **FFmpeg can't transcode the current playout item** — check ETV log for `ffmpeg ... exited with code N`. If it's one bad source file, ETV will move past it after a few seconds; or run `tools\fix_playout_crash.py` to clear the playout state and rebuild fresh
- **The stream slot is locked** in JF — restart JF or delete + re-add the tuner

### JF says "M3U simultaneous stream limit has been reached"

Stuck stream slot from an earlier session. Easiest fix:

```powershell
python full_setup.py --jellyfin-user $USER --jellyfin-password $PASS
```

`full_setup.py` now defaults to `TunerCount=4`, so even with one stuck slot, three remain.

### EPG shows wrong programs for the right channel

Stale JF channel cache from a previous tuner. Full reset:

```powershell
python tools\factory_reset.py --yes --jf-user $USER --jf-pass $PASS
```

### Windows Defender locks `_background.png` on ETV startup

```powershell
Add-MpPreference -ExclusionPath "$env:LOCALAPPDATA\ersatztv"
Add-MpPreference -ExclusionPath "$env:USERPROFILE\ersatztv"
```

If the lock is from an in-flight scan with a stuck handle, a reboot clears it. `bootstrap.py` Phase 5.5 pre-emptively adds the exclusions.

### Z: drive missing after reboot

The startup sync task fixes this automatically on next logon. To install it:

```powershell
# Elevated PowerShell
powershell -ExecutionPolicy Bypass -File .\tools\install_startup_sync_task.ps1
```

Or manually:

```powershell
net use Z: /delete /yes
net use Z: \\wdmycloud\Public /PERSISTENT:YES
```

### Phone / TV client can't reach the server

Network profile + firewall. `bootstrap.py` Phase 2.5 handles both:

```powershell
Get-NetConnectionProfile | Set-NetConnectionProfile -NetworkCategory Private
New-NetFirewallRule -DisplayName "Jellyfin HTTP" -Direction Inbound -Protocol TCP -LocalPort 8096 -Action Allow
New-NetFirewallRule -DisplayName "ErsatzTV HTTP" -Direction Inbound -Protocol TCP -LocalPort 8409 -Action Allow
```

## License

MIT.
