# stationmaster

> End-to-end automation: WD MyCloud (or any SMB NAS) → Jellyfin → ErsatzTV → 100+ live IP channels in Jellyfin's Live TV. One Windows machine, one command, ~25 minutes wall-clock.

## Tested versions

This stack is validated end-to-end on the **exact** versions below. Newer versions of either side may work but have not been verified — Jellyfin in particular has shifted its Live TV API path in minor releases (10.10 → 10.11 moved configured-tuner reads off `/LiveTv/Info`), so pin to these unless you have a reason not to.

| Component | Version | Where to get it |
|---|---|---|
| Jellyfin Server | **10.11.8** (Windows installer) | <https://jellyfin.org/downloads/server> — pick "Stable, x64, Windows Installer" |
| ErsatzTV | **v26.5.1 (legacy)** for `win-x64` | <https://github.com/ErsatzTV/legacy/releases> — download `ErsatzTV-v26.5.1-win-x64.zip` and extract to `%USERPROFILE%\ersatztv\` |
| Python | **3.10+** (tested 3.11, 3.13) | <https://www.python.org/downloads/windows/> |
| Windows | **10 or 11**, x64 | bootstrap uses `net use`, `winget`, `taskkill`, `Set-NetConnectionProfile`, `Add-MpPreference` |

`bootstrap.py` will download ErsatzTV automatically from `ErsatzTV/legacy` releases if it isn't installed. Jellyfin is installed via `winget` (auto-finds the right MSI). You don't need to download either manually if you run the orchestrator — but the version pins above are what we tested against.

> **Why ErsatzTV "legacy"?** The legacy branch produces a native Windows build with a stable SQLite schema this repo's tools target. The new `ErsatzTV/ErsatzTV` mainline branch has diverged significantly (different DB schema, new playout types) and is not supported here.

## What this is

A 12-phase orchestrator (`bootstrap.py`) that turns a fresh Windows box into a fully configured media server with Live TV channels streaming from your NAS. Plus a channel-builder (`full_setup.py`) that you can re-run any time to refresh your channel lineup against the current state of your library, and a pipeline orchestrator (`tools/full_cleanup.py`) that runs the whole reorg-and-rebuild cycle in one command.

Built and tested end-to-end on Windows 11, against a WD MyCloud over SMB, with a 3,500-item library. The original upstream `full_setup.py` had a critical bug that made it produce channels nothing could actually play — see **What changed vs. the original repo** below.

## Repo layout

```
stationmaster/
├── bootstrap.py                      # 12-phase end-to-end orchestrator (Windows-only)
├── full_setup.py                     # ErsatzTV channel builder, runnable standalone
├── tools/
│   ├── full_cleanup.py               # 7-step pipeline: reorg + cleanup + rebuild
│   ├── verify_schedule.py            # guide-vs-playout drift diagnostic
│   ├── list_channel_contents.py
│   ├── list_fitness_paths.py
│   ├── diagnose_show.py
│   ├── audit_movies.py
│   ├── find_etv_duplicates.py        # orphan + duplicate MediaItem cleanup
│   ├── fix_playout_crash.py          # recover from UNIQUE constraint crash loops
│   ├── reorg_into_seasons.py
│   ├── reorg_movies.py
│   ├── reorg_fitness.py
│   ├── reorg_standup.py
│   ├── cleanup_standup_folders.py
│   ├── cleanup_docs.py               # docs/posters/junk per-folder cleanup
│   ├── rescan_libraries.py
│   ├── delete_channels.py
│   ├── create_media_user.py
│   ├── jf_cleanup_dups.py            # prune duplicate JF tuners/providers
│   └── install_nas_remount_task.ps1
├── docs/
│   └── discovered.txt                # snapshot of `python full_setup.py --discover`
├── .env.example
├── requirements.txt
├── README.md   STEPS.md   CHANGELOG.md
```

`bootstrap.py` and `full_setup.py` are the only files you need for a fresh install. Everything in `tools/` is for diagnosing problems and reorganizing media after the fact — none of it is required for the happy path.

## End-to-end flow

```
                                bootstrap.py
                                     │
   ┌─────────────────────────────────┼─────────────────────────────────┐
   │                                 │                                 │
 NAS                              Jellyfin                          ErsatzTV
 mount                            install + wizard                  install + DB
 (Z:)                             + libraries + users               + libraries (SQLite)
                                                                       │
                                                                       │ scan
                                                                       ▼
                                full_setup.build_channels()  ←─── MediaItem rows
                                  channels / collections /          populated
                                  schedules / playouts
                                                                       │
                                                                       ▼
                                full_setup.restart_ersatztv()    plays out, exposes
                                                                  M3U + XMLTV
                                                                       │
                                                                       ▼
                            full_setup.configure_jellyfin()  ──→  Jellyfin Live TV
                              (tuner + guide provider)
```

## Default channel lineup

Edit `CHANNEL_DEFS` at the top of `full_setup.py` to customize. The default lineup matched against a ~3,500-item library produced:

| #  | Name              | Content                                           | Playback   |
| -- | ----------------- | ------------------------------------------------- | ---------- |
| 1  | All My Media      | Catch-all — everything in the library             | Shuffle    |
| 2  | Sitcoms           | Big Bang, Raymond, King of Queens, Family Guy, Parks & Rec, That 70's, Always Sunny, Silicon Valley, Kenan & Kel, Wonder Years, Rick and Morty, South Park | Shuffle |
| 3  | Cartoons          | Animaniacs, Beakman's, Rocko's, Tiny Toon, Are You Afraid of the Dark, Rugrats, Hey Arnold, Powerpuff | Shuffle |
| 4  | Drama & Horror    | Walking Dead, AHS, Ozark, Tales from the Crypt, Man in the High Castle | Shuffle |
| 5  | Anime             | Sailor Moon, Boku no Hero, Dragon Ball, Seven Deadly Sins, Demon Slayer, Sword Art Online | In-order |
| 6  | Lord of the Rings | LotR + Hobbit films                               | In-order   |
| 8  | Fitness           | Anything under `Z:\<your-base>\Fitness`           | Shuffle    |
| 9  | Stand Up          | Anything under `Z:\<your-base>\Stand Up Comedy`   | Shuffle    |

Matching: TV/movie titles use lowercase substring against `patterns`. Fitness + Stand Up match by NAS folder path so they pick up `OtherVideo` items regardless of title metadata.

## Tools

The repo ships with a set of helpers in `tools/` for diagnosing problems, reorganizing media, and operating the stack. See [`tools/README.md`](./tools/README.md) for the full catalog with example invocations.

**End-to-end orchestrator**

| Script | Purpose |
|---|---|
| `tools/full_cleanup.py` | Single command — 7-step pipeline: reorg fitness + standup, cleanup docs (poster promotion + junk delete + doc-only folder collapse), clean empty folders, reset ETV playout state, restart ETV, wait for scan, rebuild channels. `--skip-*` flags to resume from any stage. |

**Diagnostics**

| Script | Purpose |
|---|---|
| `tools/verify_schedule.py` | "Guide says X, channel plays Y" — walks DB / XMLTV / JF and flags drift |
| `tools/list_channel_contents.py` | Dump what's in a channel's Collection, grouped by Episode / Movie / OtherVideo |
| `tools/list_fitness_paths.py` | Every fitness file's title + on-disk path, optionally grouped by folder |
| `tools/diagnose_show.py` | Why did ETV scan show X and then drop it? Tails the log + walks the folder |
| `tools/audit_movies.py` | Survey the Movies library — flat / folder-pair / nested classification |
| `tools/find_etv_duplicates.py` | Find duplicate MediaItems + orphan MediaFile rows (paths that no longer exist on disk). `--delete-orphans --apply` cleans them up. |

**Library reorganization** (all dry-run by default)

| Script | Purpose |
|---|---|
| `tools/reorg_into_seasons.py` | Flat TV-show files -> `Season NN/` subfolders |
| `tools/reorg_movies.py` | Movies -> `<bin>/<Title (Year)>/<file>` with bundle explosion |
| `tools/reorg_fitness.py` | Fitness library -> per-program folders (Asylum, T25, P90X, ...) |
| `tools/reorg_standup.py` | Stand-up library -> per-comedian folders |
| `tools/cleanup_standup_folders.py` | Fix the standup reorg's wrong-comedian buckets |
| `tools/cleanup_docs.py` | Per-folder docs cleanup: tuck PDFs/JPGs into `_docs/`, promote `<foldername>.jpg` / `Cover.jpg` / `<videostem>.jpg` to `poster.jpg`, delete junk (Thumbs.db / .DS_Store / desktop.ini). Reads media roots straight from ETV's `LibraryPath` table so it stays in sync with whatever ETV is scanning. `--collapse-doc-only` merges 100%-non-video sibling folders into the parent's `_docs/`. |

**Operations**

| Script | Purpose |
|---|---|
| `tools/rescan_libraries.py` | Force ETV to re-scan a library + grep for a title |
| `tools/delete_channels.py` | Remove stale channels (and their playouts) by number |
| `tools/create_media_user.py` | Provision a Jellyfin view-only "media" account |
| `tools/install_nas_remount_task.ps1` | Install a Windows scheduled task that auto-remounts the NAS at logon (fixes Z: missing after reboot) |
| `tools/jf_cleanup_dups.py` | Prune duplicate ETV tuners + XMLTV listing providers from Jellyfin. Necessary on JF 10.11+ where the configured-tuner list moved to `/System/Configuration/livetv` and older versions of `full_setup.py` couldn't dedup correctly. |
| `tools/fix_playout_crash.py` | Recover ETV from a `ScheduleItemsEnumeratorState UNIQUE constraint` crash loop after an orphan cleanup. Deletes Playouts pointing at empty Collections, clears stale enumerator state, restarts ETV cleanly. |

Each script is self-contained, supports `--help`, and is safe to dry-run.

## Media (guest) user

A view-only Jellyfin account for TV / phone clients. The account can:

- Play everything in every library
- Watch Live TV and see the guide
- **Cannot** delete content, manage Live TV, change server settings, or impersonate other users

Default credentials (from `.env.example`):

| | |
|---|---|
| Username | `media` |
| Password | `media123` |

Create or reconfigure the account at any time:

```powershell
python tools\create_media_user.py                                    # use defaults
python tools\create_media_user.py --name family --password welcome   # custom
python tools\create_media_user.py --force-password-reset             # reset existing
```

The script is idempotent — if the user already exists it just re-applies the policy. To have `bootstrap.py` provision it as part of a fresh install, set `JELLYFIN_MEDIA_USER` and `JELLYFIN_MEDIA_PASS` in `.env` before running.

## Auto-channel generation

`full_setup.py` can synthesize additional per-show and per-franchise channels on top of the manual `CHANNEL_DEFS` lineup:

```powershell
# A dedicated channel for every TV show with 10+ episodes, plus one for
# every movie franchise (see FRANCHISE_DEFS) with 2+ films.
python full_setup.py --auto-shows-min 10 --auto-movies-min 2
```

Channel numbers: 1–9 manual category channels, 10–99 per-show, 100+ per-franchise. Same flags can be set via `AUTO_SHOWS_MIN` / `AUTO_MOVIES_MIN` env vars (honored by `bootstrap.py` Phase 10).

## How the schedule and EPG actually work

When something goes wrong with Live TV, the failure is almost always in the chain between three things: what ErsatzTV streams, what shows up in Jellyfin's channel list, and what the guide displays. The three are linked but generated from different tables, and getting any of the links wrong produces "channel plays X, guide says Y" mismatches.

### Data flow inside ErsatzTV

For each channel, four DB tables compose into a stream:

```
Channel #N "Animaniacs"
   └── ProgramSchedule  (defines play order: in-order OR shuffle)
         └── Collection "Animaniacs Collection"
               └── CollectionItems → MediaItems (the 99 Animaniacs episodes)
                                     ↑
                                     scoped by patterns in CHANNEL_DEFS
                                     or by auto-show / auto-franchise rules
   └── Playout (computed timeline: program X plays 9:00pm–9:30pm, etc.)
         └── PlayoutItems (one row per scheduled program slot)
```

`full_setup.py` writes the first three (Channel, ProgramSchedule, Collection + items). ETV's background service computes the `Playout` — a concrete sequence of `(start_time, end_time, media_item_id)` rows — by walking the Collection in the order the Schedule says.

- **TV shows (`ORDER_IN_ORDER`)**: walks episodes by `(Season, Episode)` ascending. Animaniacs starts at S1E1, plays through to series end, then loops. No randomization, no cross-pollination from other shows.
- **Generic / catch-all channels (`ORDER_SHUFFLE` — Comedy, Drama, All My Media)**: random pick from the Collection. By design — they're meant to be lucky-dip channels.

### How that data reaches Jellyfin

ETV exposes two HTTP endpoints that Jellyfin reads from:

| Endpoint | Drives | Contents |
|---|---|---|
| `/iptv/channels.m3u` | JF's channel list | One `#EXTINF` line per channel with `tvg-id`, `tvg-chno`, `tvg-name` + a stream URL |
| `/iptv/xmltv.xml` | JF's EPG | One `<channel id="...">` per channel + many `<programme channel="<id>" start="..." stop="...">` entries |

The wire that ties them together is the **channel id**. ETV emits the same string for both — typically `C<channel-number>.<channel-id>.ersatztv.org`. Jellyfin imports the M3U, sees each `tvg-id`, and when it parses XMLTV it groups every `<programme>` under the matching `<channel id>`. As long as those two strings match, the guide is correct.

### Where the "channel plays X, guide shows Y" bug comes from

We hit this during development. Root causes, in rough order of likelihood:

1. **Duplicate tuners in Jellyfin.** If JF has two M3U tuners pointing at the same ETV instance (easy to accumulate across re-runs because JF 10.11 moved configured-tuner reads off `/LiveTv/Info`), JF imports each one's channel set separately and gets confused about which entry "owns" the guide programmes. `tools/jf_cleanup_dups.py` handles this; `full_setup.py` now auto-prunes on each run.
2. **Channel numbers with gaps.** When the M3U has channels at 1, 2, 3, 5, 6, 8 (gaps at 4, 7) and the XMLTV has the same gaps, JF's *internal* channel-row index can desync from the channel number, producing off-by-one symptoms (channel N's row label, channel N-1's programmes). `full_setup.py` now renumbers all channels sequentially as a final step.
3. **Stale JF channel cache from previous tuners.** JF doesn't fully purge old channel rows when you delete a tuner — they linger and can collide with new tuner imports. The fix is a full `tools/factory_reset.py` cycle, which deletes JF Live TV state via API before re-adding.
4. **JF never refreshed the guide.** Adding a listing provider doesn't auto-refresh — the "Refresh Guide" scheduled task has to run. `full_setup.py` now triggers both `Refresh Channels` and `Refresh Guide` after wiring the tuner.

### What you should expect after a clean rebuild

After `factory_reset.py` finishes (or after `full_setup.py` on a clean state):

- **Channels in JF**: exactly the number ETV built, in sequential order, each row labeled correctly.
- **Guide programmes**: a few thousand entries (ETV emits ~2 weeks ahead, ~5–10 programmes per channel per day). Beyond 2 weeks the guide shows blank — that's not a bug, ETV just doesn't pre-compute further. The "Refresh Guide" task pulls fresh data as time advances.
- **TV show channels**: episodes in `(Season, Episode)` order, no foreign content mixed in.
- **Generic channels**: shuffled selection from the genre Collection. Programmes change every time the guide refreshes.

If the guide ever shows wrong programmes for a channel again, the first diagnostic is to compare `tvg-id` in the M3U against `<channel id>` in the XMLTV for that channel — if they don't match, it's an ETV emission bug; if they do match, it's a JF cache problem and a `factory_reset.py` is the cure.

## What changed vs. the original repo

The upstream `full_setup.py` had real bugs. The most important:

- **`SCHEDULE_KIND` was `0` (PlayoutScheduleKind.None) but commented as "Classic".** This makes ErsatzTV log `"Cannot build playout type None using classic playout builder"` for every channel forever and refuse to materialize playouts. Channels appear in the UI and M3U/XMLTV serve, but tuning in returns `UnableToLocatePlayoutItem`. Fixed to `1` (Classic). `upsert_playout` also now `UPDATE`s `ScheduleKind` on existing rows so re-runs heal broken playouts in place.
- **Hardcoded paths** (`C:\Users\rbaez\...`) — replaced with `%USERPROFILE%`-derived defaults.
- **Hardcoded LAN IP** (`192.168.68.61`) — replaced with socket-based auto-detection.
- **`restart_ersatztv` health check** — was hitting `/api/v1/channels` which returns Blazor SPA HTML even when ErsatzTV is healthy, causing false negatives. Switched to `/iptv/channels.m3u`.
- **Lord of the Rings pattern** — `lord of the ring` only matched `the lord of the rings` (1 file). Dot-separated filenames and Hobbit titles were missed. Patterns expanded.

And `bootstrap.py` is entirely new — the upstream only handled the channel-building stage, assuming everything else was already configured.

## Prerequisites

See **[Tested versions](#tested-versions)** above for exact version pins. Beyond those:

| Requirement | Notes |
|---|---|
| Administrator PowerShell | required for service install, persistent drive mapping, firewall rules, Defender exclusions |
| `winget` | comes with App Installer on recent Win10/11 — fallback is manual MSI install of Jellyfin |
| LAN access to NAS | SMB reachable on port 445 from this Windows box |
| ~5 GB free disk | Jellyfin metadata + ErsatzTV cache (transcoded frames, generated logos) |

## Quick start

See **[STEPS.md](./STEPS.md)** for the exact commands in order. Short version (fresh install):

```powershell
# 1. Clone & install Python deps
pip install -r requirements.txt
copy .env.example .env
notepad .env                 # set JELLYFIN_ADMIN_USER, NAS_UNC_PATH, NAS_*_DIR

# 2. Full Windows bootstrap (Jellyfin + ETV install, NAS mount, libraries,
#    Defender exclusions, firewall rules, channel build). Elevated PowerShell.
python bootstrap.py

# 3. (Optional) clean up media folders and rebuild against the cleaned tree
python tools\full_cleanup.py        # dry-run preview
python tools\full_cleanup.py --apply
```

### Day-2 / ongoing operations

The fresh install is a one-time event. After that, the loop is:

```powershell
# Reorg media, clean docs, restart ETV, rebuild channels, re-register JF tuner
# + guide (idempotent — safe to run repeatedly).
python tools\full_cleanup.py --apply

# Or just rebuild channels (no reorg) — useful after dropping new media in
python full_setup.py --auto-shows-min 10 --auto-movies-min 2 `
    --jellyfin-user <user> --jellyfin-password <pw>
```

`full_cleanup.py` is the one command to run after a content drop or any structural change. It is a 7-step pipeline: reorg fitness → reorg standup → cleanup docs (poster promotion + sidecar tucking + junk delete) → cleanup empty folders → reset ETV playout state → restart ETV + wait for scan → rebuild channels.

## Config reference

All settings live in `.env` (copy from `.env.example`).

### NAS

| Variable | Default | Notes |
|---|---|---|
| `NAS_UNC_PATH` | `\\wdmycloud\Public` | SMB UNC path to your share |
| `NAS_DRIVE_LETTER` | `Z:` | Where to map the share |
| `NAS_USER` | _empty_ | Set if share isn't guest-accessible. For WD MyCloud `Public`, leave blank |
| `NAS_PASS` | _empty_ | Paired with `NAS_USER` |
| `NAS_MOVIES_DIR` | `Movies` | Subfolder under the share root. Common gotcha: if your media lives at `\\host\Public\Videos\Movies`, set this to `Videos\Movies` |
| `NAS_SHOWS_DIR` | `Shows` | Same — yours might be `Videos\TV Shows` |
| `NAS_FITNESS_DIR` | `Fitness` | |
| `NAS_STANDUP_DIR` | `Stand Up Comedy` | |

### Jellyfin

| Variable | Default | Notes |
|---|---|---|
| `JELLYFIN_HOST` | `http://localhost:8096` | |
| `JELLYFIN_ADMIN_USER` | `%USERNAME%` | Admin account created during first-run wizard |
| `JELLYFIN_ADMIN_PASS` | _generated_ | Leave blank → strong random pw written back to `.env` |
| `JELLYFIN_EXTRA_USER` | _empty_ | Optional second account |
| `JELLYFIN_EXTRA_PASS` | _generated_ | Auto-gen if `EXTRA_USER` set and this is blank |
| `JELLYFIN_INSTALL_TIMEOUT` | `900` | Seconds; bump if winget is slow |

### ErsatzTV

| Variable | Default | Notes |
|---|---|---|
| `ETV_HOST` | `http://localhost:8409` | |
| `ETV_DB_PATH` | `%USERPROFILE%\AppData\Local\ersatztv\ersatztv.sqlite3` | |
| `ETV_EXE_PATH` | `%USERPROFILE%\ersatztv\ErsatzTV.exe` | Downloaded here if missing |
| `ETV_GITHUB_REPO` | `ErsatzTV/legacy` | Native Windows build releases |
| `ERSATZTV_LAN` | _auto-detected_ | LAN URL that Jellyfin uses to pull M3U/XMLTV |
| `FFMPEG_PROFILE_ID` | `1` | Default FFmpeg profile ID in fresh ErsatzTV |

## Re-running and partial runs

```powershell
python bootstrap.py --skip-nas       # already mounted
python bootstrap.py --skip-install   # already installed
python bootstrap.py --skip-wizard    # Jellyfin already provisioned
python bootstrap.py --skip-libs      # don't reconfigure libraries
python bootstrap.py --resume         # jump to channel-building (skips nas/install/wizard, keeps libs)
```

## Standalone usage of `full_setup.py`

```powershell
python full_setup.py --discover                       # preview discovered media groups
python full_setup.py --dry-run                        # show planned channel creates
python full_setup.py                                  # rebuild channels against current DB
python full_setup.py --jellyfin-only `
    --jellyfin-user rbjen --jellyfin-password <pw>    # just re-wire Jellyfin Live TV
```

## Troubleshooting

The full list of things you may hit, ordered by frequency we saw them.

### Channels exist but won't play — Jellyfin shows infinite spinner

**Symptom:** Click any channel → spins forever. ErsatzTV log shows:
```
[WRN] Skipping playout build with type "None" on channel N
[WRN] Cannot build playout type None using classic playout builder.
[INF] Starting ts stream for channel N
[WRN] Error locating playout item {"$type":"UnableToLocatePlayoutItem"}
```

**Cause:** `Playout.ScheduleKind` is `0` (None) instead of `1` (Classic). The upstream `full_setup.py` had this bug — this repo fixes it. If you're seeing it after pulling this repo's fix, your existing playout rows were created by the broken code and weren't updated. Re-run `python full_setup.py` — `upsert_playout` will UPDATE the broken rows to `ScheduleKind=1`.

### Channel won't play — but ErsatzTV says "next item at <future time>"

**Symptom:** ErsatzTV log says `Error locating playout item ... from <now> to <future timestamp>`.

**Cause:** Playout's first scheduled item is in the future (anchor + clock-boundary alignment). Either wait until that timestamp, or force a fresh rebuild from "now":

```powershell
python -c "import sqlite3,os; c=sqlite3.connect(os.path.expandvars(r'%LOCALAPPDATA%\ersatztv\ersatztv.sqlite3')); c.execute('DELETE FROM PlayoutAnchor'); c.execute('DELETE FROM PlayoutItem'); c.commit()"
taskkill /F /IM ErsatzTV.exe 2>$null
Start-Sleep -Seconds 2
& "$env:USERPROFILE\ersatztv\ErsatzTV.exe"
```

ErsatzTV will rebuild all playouts with anchors set to current time.

### Phone / TV client can't reach the server

**Symptom:** `http://192.168.x.x:8096` loads in your browser on the same Windows box, but your phone or smart TV can't connect.

**Cause:** Windows Firewall + network profile. Two things to fix:

1. **Network profile is Public** — Public profile blocks inbound by default:
   ```powershell
   Get-NetConnectionProfile  # check NetworkCategory
   Get-NetConnectionProfile | Set-NetConnectionProfile -NetworkCategory Private
   ```
2. **No firewall rule for 8096/8409** — the Jellyfin installer doesn't add one:
   ```powershell
   New-NetFirewallRule -DisplayName "Jellyfin HTTP"      -Direction Inbound -Protocol TCP -LocalPort 8096 -Action Allow
   New-NetFirewallRule -DisplayName "Jellyfin Discovery" -Direction Inbound -Protocol UDP -LocalPort 7359 -Action Allow
   New-NetFirewallRule -DisplayName "ErsatzTV HTTP"      -Direction Inbound -Protocol TCP -LocalPort 8409 -Action Allow
   ```

`bootstrap.py` Phase 2.5 does both of these automatically. Run it if you skipped that phase.

### ErsatzTV crashes on startup with `_background.png` file lock

**Symptom:**
```
[ERR] BackgroundService failed
System.IO.IOException: The process cannot access the file 'C:\Users\<you>\AppData\Local\ersatztv\cache\resources\_background.png' because it is being used by another process.
```

**Cause:** Windows Defender's real-time scanner is holding the file handle while ErsatzTV's RunOnce extractor tries to overwrite it. Kernel-level race — no user-space process shows in `handle.exe`.

**Fix:**
```powershell
# Exclude both ErsatzTV directories from Defender real-time scanning
Add-MpPreference -ExclusionPath "$env:LOCALAPPDATA\ersatztv"
Add-MpPreference -ExclusionPath "$env:USERPROFILE\ersatztv"

# Restart Defender so the exclusions take effect
Restart-Service WinDefend -Force

# Now relaunch ErsatzTV
& "$env:USERPROFILE\ersatztv\ErsatzTV.exe"
```

If the lock is from an in-flight scan with a stuck handle (rare), a full reboot is the surest cure — it clears the handle and lets Defender's exclusion list apply cleanly from boot. `bootstrap.py` Phase 5.5 pre-emptively adds the exclusions before ErsatzTV ever starts.

### Z: drive missing after reboot

**Symptom:** You ran `bootstrap.py` successfully, rebooted, and now `dir Z:\` says "drive not found" even though we used `/PERSISTENT:YES`.

**Cause:** Windows tries to reconnect mapped drives at logon, but the NAS may not be reachable yet (Wi-Fi not connected, NAS still booting). Once that initial reconnect fails, the drive sits "disconnected" forever until you log out / log in or manually remap.

**Fix:**
```powershell
net use Z: /delete /yes
net use Z: \\wdmycloud\Public /PERSISTENT:YES
```

For a durable fix you can add a logon scheduled task that runs `net use` — let me know and I'll add that to bootstrap.

### Jellyfin libraries POST returns 400

**Symptom:** During Phase 4 (Configure Jellyfin media libraries):
```
✗ Add library 'Movies' failed: 400 Error processing request.
```

**Cause:** Jellyfin's Windows service runs as **LocalSystem**, which doesn't see per-user mapped drives like `Z:`. The API rejects path arguments the service can't actually resolve.

**Fix:** `bootstrap.py`'s `add_jellyfin_library` translates `Z:\Videos\Movies` to the underlying UNC `\\wdmycloud\Public\Videos\Movies` before sending it to the API. If you somehow still hit a 400, check that:
- `NAS_UNC_PATH` in `.env` matches the actual UNC root
- The path translation is happening — look for `(mapped Z:\... -> \\host\share\...)` lines in the output

### Jellyfin XMLTV guide returns 404 from the script

**Symptom:** Phase 12 says `✗ XMLTV guide failed (404): Error processing request.`

**Cause:** Jellyfin 10.10+ moved the listing-provider POST schema. The `Url` field used in older builds was replaced by `Path`, and the endpoint requires `?validateLogin=false&validateListings=false&pw=` query params.

**Fix:** Already in this repo — `configure_jellyfin()` posts the modern body shape first and falls back to the legacy shape on 404. If you're still seeing it, either pin Jellyfin to 10.10.x / 10.11.8 (the versions we've validated) or add the provider manually:

1. `Jellyfin → Dashboard → Live TV → TV Guide Data Providers → + → XMLTV`
2. **File or URL:** `http://<your-lan-ip>:8409/iptv/xmltv.xml`
3. Check **Enable for all tuner devices**
4. **Save**, then click **Refresh Guide** on the same page

### Jellyfin shows duplicate M3U tuners or XMLTV providers

**Symptom:** Dashboard → Live TV shows 2+ M3U tuners and/or 2+ XMLTV providers pointing at the same ErsatzTV instance (sometimes one with a stale LAN IP).

**Cause:** Jellyfin 10.11 moved the configured-tuner list off `/LiveTv/Info` to `/System/Configuration/livetv`. Older versions of `full_setup.py` queried the wrong endpoint, saw zero entries, and happily appended duplicates each run.

**Fix:** Already in this repo — `configure_jellyfin()` now queries `/System/Configuration/livetv` and prunes duplicates whose URL contains `/iptv/channels.m3u` or `/iptv/xmltv.xml`. To clean up the duplicates you already have:

```powershell
# Dry-run first
python tools\jf_cleanup_dups.py --user <admin> --password <pw> --prefer-host 192.168.x.x

# Apply
python tools\jf_cleanup_dups.py --apply --user <admin> --password <pw> --prefer-host 192.168.x.x
```

`--prefer-host` keeps the tuner pointing at the given LAN IP (instead of the default "keep first match" behavior) when you've had IP rotations.

### ErsatzTV stuck in a UNIQUE constraint crash loop

**Symptom:** ErsatzTV's log spits hundreds of lines:
```
SqliteException (0x80004005): SQLite Error 19:
'UNIQUE constraint failed: ScheduleItemsEnumeratorState.PlayoutAnchorPlayoutId'
```

**Cause:** An orphan cleanup (`find_etv_duplicates.py --delete-orphans --apply`) removed MediaItems referenced by Playouts but left the `ScheduleItemsEnumeratorState` / `PlayoutAnchor` / `PlayoutItem` rows behind. On next start, ETV's background rebuild tries to INSERT a fresh enumerator-state row for each Playout and trips the PK uniqueness check.

**Fix:**
```powershell
python tools\fix_playout_crash.py             # dry-run
python tools\fix_playout_crash.py --apply --restart
```

That deletes Playouts pointing at empty Collections, clears stale enumerator state for the survivors, sets `LibraryPath.LastScan = NULL` to force a rescan, and restarts ETV cleanly.

### ErsatzTV scan misses some shows

**Symptom:** A show exists at `Z:\Videos\TV Shows\<Show>\` but `python full_setup.py --discover` doesn't list it.

**Cause:** ErsatzTV's scan didn't reach it (scan still running, was interrupted, or the show folder uses a structure ErsatzTV's parser doesn't recognize like Season-less flat layouts).

**Fix:** In ErsatzTV's web UI (`http://localhost:8409`) → Libraries → click the Shows library → click Scan. Wait for it to complete (5-15 min on SMB depending on library size). Then re-run `python full_setup.py --discover | findstr <show-name>`.

### Channels appear in Jellyfin Live TV but with default logos / no program info

**Symptom:** Guide loads but channels look generic — placeholder logos, no episode titles.

**Causes:**
- **Logos:** ErsatzTV serves auto-generated text logos by default. To add real logos: `ErsatzTV → Channels → click channel → Logo → Upload`.
- **Program info:** Most program metadata comes from ErsatzTV's scrape. For LocalLibraries (the kind `bootstrap.py` creates), ErsatzTV picks up `poster.jpg` / `<show>.jpg` files inside the media folders. Drop those into your NAS folders for rich poster/episode art.
- **Guide cache:** Jellyfin caches XMLTV. After channel changes: Dashboard → Live TV → Refresh Guide.

### Persistent drive mapping shows the same NAS twice

**Symptom:** Both `Z:` and `\\wdmycloud\Public` show up — looks like a duplicate.

**Cause:** It's not a duplicate. A mapped drive (`Z:`) is an alias for the same network location. Files at `Z:\Videos\Movies\Friday.mp4` and `\\wdmycloud\Public\Videos\Movies\Friday.mp4` are literally the same file on the NAS, accessed two ways. Free space, deletions, etc. all reflect a single underlying share. Nothing is duplicated on disk.

## License

MIT.
