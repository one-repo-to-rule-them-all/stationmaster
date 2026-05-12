# Changelog

All notable changes to this repo vs. the upstream `one-repo-to-rule-them-all/tv_creator`.

## [Unreleased] — library reorg + diagnostics + auto-channel hardening

This release is a large pass over the channel-build pipeline + media-library
hygiene, born from running the system against a real 5,500-item WD MyCloud
library and chasing every bug that surfaced.

### Critical bug fixes

- **Substring matcher in `_pat_matches` was matching mid-word**, so e.g. the
  Cartoons channel pattern `"rocko"` matched the movie *Erin Brockovich*.
  Replaced with whole-word-start matching (`\b<pattern>`) that also
  normalizes dots/underscores/dashes to spaces in both pattern and key.
  Pattern forms still supported: substring (default), `^anchored$` regex,
  dot-separated filename variants. Fixes the original "guide says X but
  channel plays Y" symptom on Cartoons.
- **Franchise channels were polluted with TV-show episodes.**
  `auto_generate_channel_defs` correctly filtered out TV-show groups when
  deciding whether a franchise had enough films to warrant a channel, but
  the patterns were re-evaluated in `assign_channels` against all groups
  including shows. Result: Dragon Ball Movies ended up with 124 items (82
  Dragon Ball Z/Super/GT episodes leaking in + 42 actual movies). Fix:
  franchise channel defs now pre-attach `media_ids` at generation time so
  `assign_channels` uses the already-filtered list directly. Dragon Ball
  Movies dropped from 124 -> 42 (real count).
- **`Resident Evil` collision** — auto-show TV channel and franchise channel
  both named "Resident Evil" reused the same Collection by name, so the
  franchise channel showed TV episodes. Franchise renamed to
  "Resident Evil Films" with its own collection.
- **Auto-show channels duplicated manual ones** — `I Love Lucy` appeared at
  both #10 (manual) and #23 (auto-generated). Auto-generator now skips
  shows whose title-cased name matches an existing manual `CHANNEL_DEFS`
  entry by name.
- **Channel numbers shifted between rebuilds** — auto-show ordering was by
  episode count only, so ties (House of Dragons + The Patient at 10 each)
  flipped slots run-to-run. Now sorts by `(episode_count_desc, title_asc)`
  so channel numbers stay deterministic.
- **`verify_schedule.py` schema mismatch** — `Episode.EpisodeNumber` was
  moved to `EpisodeMetadata.EpisodeNumber` in newer ETV builds. Now uses
  PRAGMA-based schema introspection (`_ep_select_clause`) to pick the
  right alias at runtime.
- **`verify_schedule.py` XMLTV channel-id mismatch** — ETV emits e.g.
  `channel="3.etv"` while the script looked up by `"3"`. Added a
  `_xmltv_channel_key()` helper that extracts the leading digits, so any
  suffix variant maps back to the integer channel number.
- **`verify_schedule.py` double-counting flood schedule items** — ETV's
  flood schedule emits each PlayoutItem twice in some configurations.
  `fetch_playout_items` now dedupes on `(start_timestamp, media_item_id)`.
- **Edit-tool / cp1252 output corruption** — Windows Python 3.13 defaults
  to cp1252 stdout and crashed on the box-drawing characters in our
  output. All tools now call `sys.stdout.reconfigure(encoding="utf-8")`
  and use ASCII fallbacks (`--`, `+`, `X`, `!`) for status markers.
- **Defender / `_background.png` file-lock race** — `full_cleanup.py` now
  pre-applies Defender exclusions before launching ETV, detects the
  file-lock crash signature, surfaces the relevant log lines, and gives
  the user exact recovery steps (the only reliable cure on Tamper-
  Protected systems is a reboot OR a UI-side RT-protection toggle).

### New channels

- Restored `I Love Lucy` (#10) and `The Boondocks` (#11) as dedicated
  single-show channels (formerly removed in the bootstrap rewrite).
- New **genre channels** (real-TV-station style):
  `Action` (#12), `Horror` (#13), `Drama` (#14), `Sci-Fi` (#15),
  `Comedy` (#16). All in shuffle mode.
- New **fitness sub-channels** matching the user's actual library:
  `Asylum V1` (#79), `Asylum V2` (#80), `T25 Alpha` (#81),
  `T25 Beta` (#82). Patterns target both filenames and parent folder
  names so files without an explicit version marker still classify.
- Retired `Drama & Horror` (was #4) — replaced by the dedicated Drama
  and Horror genre channels.
- 45-entry `FRANCHISE_DEFS` list for auto-generated movie franchise
  channels (#100+). Supports `^anchored$` regex form for short tokens
  like `cars` and `tron` that would overmatch otherwise.

### New scripts (in `tools/`)

- **`full_cleanup.py`** — single-command end-to-end pipeline. Reorgs
  fitness + standup, removes empty post-reorg folders, wipes ETV
  playout state, restarts ETV with proper timeout + Defender exclusion
  handling, waits for media scan to stabilize, rebuilds channels. Each
  stage idempotent, `--skip-*` flags to resume from any point.
- **`reorg_fitness.py`** — program-aware reorg. Classifies fitness
  files by filename pattern AND parent folder hint. Knows ~30
  Beachbody/Insanity/T25/P90X/etc. programs. Recursive walk with
  per-directory progress.
- **`reorg_standup.py`** — comedian-aware reorg. Curated list of ~60
  comedians, with a "first-2-words" heuristic fallback for unmatched
  filenames.
- **`cleanup_standup_folders.py`** — fixes the heuristic's mistakes
  (e.g. `Arguing With\` -> `George Carlin\`,
  `Spark Of\` -> `Jeff Dunham\`). Hand-curated rename map.
- **`reorg_movies.py`** — bin + folder-per-movie reorganizer. Already
  shipped earlier; bug-fixed during this pass.
- **`list_channel_contents.py`** — dump what's actually in a channel's
  Collection. Use when a channel's item count looks wrong; groups by
  Episode / Movie / OtherVideo.
- **`list_fitness_paths.py`** — print every fitness file's title +
  on-disk path, optionally grouped by parent folder.
- **`delete_channels.py`** — remove stale channels (and their playouts)
  by number. For cleaning up after a `CHANNEL_DEFS` rename / retire.
- **`install_nas_remount_task.ps1`** — installs a Windows scheduled
  task that re-mounts the NAS share at every logon with a 60-second
  retry loop. Fixes the "Z: missing after reboot" gotcha permanently.

### Documentation

- `README.md` — new sections: Repo layout, Tools, Auto-channel
  generation, Media (guest) user.
- `tools/README.md` — full quick-reference card for every helper.
- `.env.example` — added `JELLYFIN_MEDIA_USER` / `JELLYFIN_MEDIA_PASS`
  for the view-only guest account, and `AUTO_SHOWS_MIN` /
  `AUTO_MOVIES_MIN` for bootstrap-side auto-channel control.
- `.gitignore` — new file, ignores `__pycache__/`, `.env`, and
  one-off diagnostic output files.

### Behavioral changes worth knowing

- `discover_media` now also buckets OtherVideos by their **immediate
  parent folder name**, so channel patterns can target a folder
  ("Insanity Asylum V1") in addition to a filename pattern. Same media
  item ends up in multiple buckets; `assign_channels` dedupes per
  channel.
- Fitness items are now bucketed three ways: by title, by parent
  folder name, and by library category. The umbrella `Fitness`
  channel (#8) still works; per-program sub-channels match against
  the folder-name bucket.
- `MediaVersion` join in tools / `discover_media` switched from the
  legacy `MediaItemId` FK to the per-kind FKs (`OtherVideoId`,
  `MovieId`, `EpisodeId`) that current ETV uses.

## [Previous] — channel-expansion + diagnostics

### New scripts

- **`verify_schedule.py`** — guide-vs-playback drift diagnostic. Walks ErsatzTV's `PlayoutItem` rows, the live `/iptv/xmltv.xml` feed, and Jellyfin's cached `/LiveTv/Programs` to flag mismatches per channel. Exits non-zero when drift is detected. Use this when "guide says X, channel plays Y". Flags drift type: DB↔XMLTV (ErsatzTV problem) vs. XMLTV↔Jellyfin (Jellyfin EPG cache stale).
  ```powershell
  python verify_schedule.py                           # all channels, 4h window
  python verify_schedule.py --channel 2 --window 6    # focused
  python verify_schedule.py --check-jellyfin          # include JF cache
  python verify_schedule.py --json                    # machine-readable
  ```
- **`rescan_libraries.py`** — force a fresh ErsatzTV library scan, wait for it to finish, then optionally grep `MediaItem` for a specific show. Built to fix the "Jellyfin sees the show but ErsatzTV doesn't" gap.
  ```powershell
  python rescan_libraries.py --grep "i love lucy"     # confirm Lucy landed
  python rescan_libraries.py --library Shows          # just one library
  ```

### Channel-lineup changes

- **Restored `I Love Lucy` and `The Boondocks`** as dedicated single-show channels (#10 and #11), plus added their patterns to the `Sitcoms` and `Cartoons` category channels respectively so they appear in both places. These had been intentionally removed in the previous rewrite because the test library didn't contain them; they're back now that they're confirmed present in Jellyfin's scan.
- **`FRANCHISE_DEFS`** — new top-level list of 45 curated movie franchises (Marvel, DC, Harry Potter, Star Trek, Indiana Jones, Friday the 13th, etc.) used by the auto-channel generator. Patterns support a `^anchored$` regex form for short franchise names like `cars` or `tron` that would otherwise overmatch.
- **Auto-channel generation** — opt-in via `--auto-shows-min N` / `--auto-movies-min N` on `full_setup.py`, or `AUTO_SHOWS_MIN=N` / `AUTO_MOVIES_MIN=N` env vars when running through `bootstrap.py`. For a ~3,500-item library, `--auto-shows-min 10 --auto-movies-min 2` produces ~72 additional channels (27 per-show + 45 per-franchise), with show channels in the 20-99 range and franchise channels at 100+. Shows already listed in a category channel ALSO get their own channel — these are additive.
- **Pattern matcher refactor** — extracted `_pat_matches()` so both manual `CHANNEL_DEFS` and `FRANCHISE_DEFS` can use the same substring + `^anchored$` matcher. Prevents `tron` matching `astrochimp`-style false positives.

### Behavior surfaced as risks

- **Schedule drift root causes** that `verify_schedule.py` is designed to expose:
  - **Stale XMLTV** — ErsatzTV regenerates the XMLTV feed lazily; if you DB-edited a playout but didn't restart ErsatzTV, the feed still serves the old schedule. Cure: restart ErsatzTV.
  - **Stale Jellyfin EPG** — Jellyfin caches XMLTV for ~60s and only refreshes on explicit "Refresh Guide" or schedule expiry. Cure: Dashboard → Live TV → Refresh Guide.
  - **Drifted PlayoutItem** — `PlayoutAnchor.NextStart` was set in the past, ErsatzTV materialized 4h of `PlayoutItem` rows, then the wall clock advanced past them. Cure: `DELETE FROM PlayoutAnchor; DELETE FROM PlayoutItem;` then restart ErsatzTV to rebuild from now.
  - **TZ skew** — XMLTV timestamps are timezone-anchored; Jellyfin parses them in server TZ; container/host TZ mismatches will render programs at the wrong hour. Cure: align `TZ=` in `.env` with the host's actual zone.

## [Previous] — bootstrap + critical bug fixes

### Critical fixes

- **Fix `SCHEDULE_KIND=None` bug in `full_setup.py`.** Previously set to `0` with a comment claiming "Classic", but `0` is `PlayoutScheduleKind.None` in ErsatzTV's enum and `Classic` is `1`. ErsatzTV logged `Cannot build playout type None using classic playout builder` for every channel forever and refused to materialize playouts. Channels appeared in the UI and M3U/XMLTV served, but tuning in returned `UnableToLocatePlayoutItem`. Changed to `1`. `upsert_playout` now also `UPDATE`s `ScheduleKind` on existing rows so re-runs heal broken playouts in place.
- **Replace hardcoded user paths** (`C:\Users\rbaez\...`) with `%USERPROFILE%`-derived defaults that work for any account.
- **Replace hardcoded LAN IP** (`192.168.68.61`) with socket-based auto-detection.

### New features

- **`bootstrap.py`** — 12-phase end-to-end orchestrator. Takes a fresh Windows box from nothing installed → working IPTV server with channels playing in Jellyfin. Phases:
  1. Mount NAS via `net use` with DNS + SMB port 445 pre-flight
  2. Install Jellyfin via `winget` + start service
  3. Windows networking: flip Wi-Fi to Private + add firewall rules for 8096/TCP, 7359/UDP, 8409/TCP
  4. Run Jellyfin first-run wizard via the Startup API (Configuration → GET User → POST User → RemoteAccess → Complete — the GET is critical because it triggers `InitializeAsync`)
  5. Add Jellyfin libraries (Movies / TV Shows / Fitness / Stand Up) with UNC path translation
  6. Optional: create extra Jellyfin user
  7. Defender exclusions for ErsatzTV directories (pre-empts the `_background.png` file lock race)
  8. Download + install ErsatzTV from GitHub releases
  9. First-run ErsatzTV (creates SQLite DB)
  10. Inject `Library` + `LocalLibrary` + `LibraryPath` rows via schema-aware SQLite (defensive `PRAGMA table_info`-based column introspection)
  11. Wait for ErsatzTV scan to populate `MediaItem` with **stability detection** — exits only after count has been stable for 90s, not on first non-zero count
  12. Build channels (delegates to `full_setup.build_channels`), restart ErsatzTV, wire up Live TV
- **Idempotent everywhere.** `--resume` short-circuits already-done phases without disturbing in-progress scans. `--skip-nas` / `--skip-install` / `--skip-libs` / `--skip-wizard` for finer control. Phase 8 short-circuits if libraries already exist (won't kill ErsatzTV mid-scan).
- **`STEPS.md`** — tight numbered runbook with exact commands.
- **`CHANGELOG.md`** — this file.

### Bug fixes

- **`restart_ersatztv` health check** — was hitting `/api/v1/channels` which returns Blazor SPA HTML even when ErsatzTV is healthy, causing false-negative "did not respond" warnings on what was actually a clean startup. Switched to `/iptv/channels.m3u`.
- **`jellyfin_is_provisioned`** — was checking `GET /Startup/Configuration`, but 10.10.x makes that endpoint POST-only (GET returns 405 regardless of wizard state). Changed to read `StartupWizardCompleted` from `/System/Info/Public`.
- **Jellyfin wizard ordering** — must be `POST Configuration` → `GET /Startup/User` (triggers `InitializeAsync` creating the default user) → `POST /Startup/User` (rename + set password). A single POST against a fresh install returns 404 because `GetFirstUser()` finds nothing until init runs.
- **Jellyfin library paths use UNC** — the Windows service runs as `LocalSystem` which doesn't see per-user mapped 