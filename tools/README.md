# tools/

Helper scripts for diagnosing, reorganizing, and operating the stationmaster
stack. Every script is self-contained and supports `--help`.

## End-to-end orchestrator

| Script | Use it when |
|---|---|
| [`full_cleanup.py`](./full_cleanup.py) | You want one command that reorgs Fitness + Stand Up, removes empty folders, wipes ETV playout state, restarts ETV, waits for the scan, and rebuilds channels. `--skip-*` flags to resume from any stage. |

```powershell
python tools\full_cleanup.py                     # whole pipeline
python tools\full_cleanup.py --dry-run           # preview only
python tools\full_cleanup.py --skip-fitness --skip-standup --skip-cleanup
```

## Diagnostics

| Script | Use it when |
|---|---|
| [`verify_schedule.py`](./verify_schedule.py) | Guide vs. playback drift. Walks ETV's `PlayoutItem`, the live `/iptv/xmltv.xml` feed, and Jellyfin's cached `/LiveTv/Programs` and flags any disagreement. |
| [`list_channel_contents.py`](./list_channel_contents.py) | A channel's item count looks wrong. Dumps every MediaItem in a channel's Collection, grouped by Episode / Movie / OtherVideo. |
| [`list_fitness_paths.py`](./list_fitness_paths.py) | You need to see which fitness files live where on disk (helpful when writing program-detection patterns). |
| [`diagnose_show.py`](./diagnose_show.py) | ETV scanned a TV show and then dropped it. Greps the ETV log + walks the show's NAS folder + advises on the fix. |
| [`audit_movies.py`](./audit_movies.py) | You want to know what shape your Movies library is actually in before reorganizing. |

## Library reorganization

| Script | Use it when |
|---|---|
| [`reorg_into_seasons.py`](./reorg_into_seasons.py) | A TV show has flat files at the show root. Moves them into `Season NN/` so ETV stops dropping them. Parses `s1ep01`, `S01E02`, `1x05`, etc. |
| [`reorg_movies.py`](./reorg_movies.py) | Your Movies library is a mix of flat files, per-movie folders, and Complete Collection bundles. Reorganizes everything into `<bin>/<Title (Year)>/<file>` layout. |
| [`reorg_fitness.py`](./reorg_fitness.py) | Fitness DVDs got dumped into one big folder. Sorts by program (Insanity / Asylum / T25 / P90X / Body Beast / 21 Day Fix / Cize / TapouT / ...) into one folder per program. |
| [`reorg_standup.py`](./reorg_standup.py) | Stand-up files need to be sorted into per-comedian folders. |
| [`cleanup_standup_folders.py`](./cleanup_standup_folders.py) | After `reorg_standup`, fix folders that got the wrong name (e.g. `Spark Of\` -> `Jeff Dunham\`). Hand-curated rename map. |

## Operations

| Script | Use it when |
|---|---|
| [`rescan_libraries.py`](./rescan_libraries.py) | Force ErsatzTV to do a fresh library scan. NULLs `LastScan` in the SQLite DB (since ETV legacy's `/api/v1/libraries` route is Blazor HTML, not REST), restarts ETV, and waits for the scan to stabilize. |
| [`delete_channels.py`](./delete_channels.py) | A `CHANNEL_DEFS` entry was renamed or retired. Removes the stale Channel row and its Playout / PlayoutItem dependents. |
| [`create_media_user.py`](./create_media_user.py) | Provision (or re-apply policy on) a Jellyfin view-only "media" account that can play everything and watch Live TV but can't delete content. |
| [`install_nas_remount_task.ps1`](./install_nas_remount_task.ps1) | The NAS drive (Z:) disconnects after reboot. Installs a Windows scheduled task that retries the mount at every logon. **Run from an elevated PowerShell.** |
| [`migrate_libraries_to_unc.py`](./migrate_libraries_to_unc.py) | Rewrite ErsatzTV `LibraryPath` rows from `Z:\...` to `\\wdmycloud\Public\...`. Prereq for running ETV as a Windows service (services don't see mapped drives). Dry-run by default, snapshots the DB before writing. |
| [`install_ersatztv_service.ps1`](./install_ersatztv_service.ps1) | Wrap ErsatzTV in a Windows service via WinSW so it autostarts on boot. Prompts for the service account password (defaults to current user). See STEPS.md §13. **Run from an elevated PowerShell.** |
| [`uninstall_ersatztv_service.ps1`](./uninstall_ersatztv_service.ps1) | Reverse `install_ersatztv_service.ps1`. Leaves `ErsatzTV.exe` and its data untouched — only removes the service wrapping. **Run from an elevated PowerShell.** |
| [`ersatztv-service.xml`](./ersatztv-service.xml) | WinSW service descriptor consumed by `install_ersatztv_service.ps1`. Edit and reinstall to change service behavior (delayed-start, logon account, restart policy, log rotation, FFmpeg priority). |

## Common workflows

### "Cartoons is showing the wrong show on the guide"

```powershell
python tools\verify_schedule.py --channel 3 --check-jellyfin `
    --jellyfin-user rbjen --jellyfin-password <pw>
```

### "I just added a bunch of media — refresh everything"

```powershell
python tools\full_cleanup.py
```

### "ETV scanned my show but I don't see it in the lineup"

```powershell
python tools\diagnose_show.py "show name here"
# If the diagnosis says "files at the root, no Season folder":
python tools\reorg_into_seasons.py "Z:\Videos\TV Shows\Show Name" --apply
python tools\rescan_libraries.py --force-rescan --library Shows
```

### "A channel's item count looks wrong"

```powershell
python tools\list_channel_contents.py 134 --group-by-kind   # by number
python tools\list_channel_contents.py "Dragon Ball Movies"  # or by name
```

### "I want a guest account on Jellyfin"

```powershell
python tools\create_media_user.py
# Default creds: media / media123 (override via --name / --password)
```

### "Z: drive keeps disappearing after reboot"

```powershell
# From an elevated PowerShell, one-time install:
powershell -ExecutionPolicy Bypass -File tools\install_nas_remount_task.ps1
```

### "I want ErsatzTV to autostart on boot"

```powershell
# 1. Migrate LibraryPaths off Z: so the service can find media without the drive map.
python tools\migrate_libraries_to_unc.py            # dry-run
python tools\migrate_libraries_to_unc.py --commit   # apply

# 2. Install the service (elevated PowerShell). Prompts for your password.
powershell -ExecutionPolicy Bypass -File tools\install_ersatztv_service.ps1
```

See STEPS.md §13 for the full walkthrough, verification, and trade-offs.
