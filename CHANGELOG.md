# Changelog

All notable changes to this repo vs. the upstream `one-repo-to-rule-them-all/tv_creator`.

## [Unreleased] — rewrite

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
- **Jellyfin library paths use UNC** — the Windows service runs as `LocalSystem` which doesn't see per-user mapped drives. `Z:\Videos\Movies` is unreachable from the service context. Bootstrap translates `Z:\...` to `\\host\share\...` before handing it to Jellyfin's API.
- **`add_jellyfin_library` payload fallback** — tries three payload formats (query-only, body PathInfos, full LibraryOptions defaults) and logs each 4xx response body so we can see what Jellyfin's validator is complaining about. Previous single-shot payload was rejected with generic 400.
- **`wait_for_media_items` stability detection** — previously exited on first non-zero `MediaItem` count, which snapshotted the scan mid-run and produced sparse channels. Now requires the count to be stable for 90 seconds AND ≥ 5 items before proceeding.
- **LotR pattern fix** — substring `lord of the ring` only matched `the lord of the rings` (1 file). Dot-separated filenames (`the.lord.of.the.rings.return.of.the.king`) and Hobbit titles were missed. Patterns expanded.
- **`CHANNEL_DEFS` rewrite** — original lineup referenced shows that don't exist in most libraries (Boondocks, I Love Lucy). Replaced with a more representative demo lineup matching common library content (Sitcoms, Cartoons, Drama & Horror, Anime, Lord of the Rings, Fitness, Stand Up). Users are expected to edit this for their own library.

### Documentation

- **`README.md`** rewritten — covers architecture, config reference, exhaustive troubleshooting section (10 distinct failure modes documented with cause + fix).
- **`.env.example`** rewritten — new vars for `NAS_UNC_PATH`, `NAS_USER`/`PASS`, `NAS_*_DIR` overrides, Jellyfin admin/extra-user with auto-generated passwords, `NAS_DRIVE_LETTER`, plus inline comments explaining each.

### Verified against upstream source

- ErsatzTV `LibraryMediaKind` enum: [`ErsatzTV/legacy@main:ErsatzTV.Core/Domain/Library/LibraryMediaKind.cs`](https://github.com/ErsatzTV/legacy/blob/main/ErsatzTV.Core/Domain/Library/LibraryMediaKind.cs) — `Movies=1, Shows=2, MusicVideos=3, OtherVideos=4, Songs=5, Images=6, RemoteStreams=7`
- ErsatzTV `PlayoutScheduleKind` enum — `None=0, Classic=1, Block=2, Yaml=3, ExternalJson=4` (the `0=Classic` mislabel in upstream is the critical fix)
- Jellyfin Startup API flow: [`jellyfin/jellyfin@release-10.10.z:Jellyfin.Api/Controllers/StartupController.cs`](https://github.com/jellyfin/jellyfin/blob/release-10.10.z/Jellyfin.Api/Controllers/StartupController.cs) — confirmed the GET-before-POST `/Startup/User` ordering

### Tested on

Windows 11, fresh box (no Jellyfin, no ErsatzTV, no Python deps), WD MyCloud over guest SMB, ~3,500-item library. End-to-end runtime ~25 minutes (most of which is the initial NAS scan in Phase 11).

### Known follow-ups

Not blocking, would be nice to do:

- **Persistent drive remapping after reboot** — Windows' `/PERSISTENT:YES` flag is best-effort; if the NAS isn't reachable at logon time it stays disconnected. A scheduled task running `net use Z: \\host\share` at logon would fix this for good.
- **Channel logos** — currently auto-generated text logos. ErsatzTV picks up `<show>.jpg` / `poster.jpg` files inside media folders for real art on LocalLibraries. Could bake in a "fetch logo from TVDB" step.
- **XMLTV provider auto-add** — Phase 12 still requires a manual `Save` in Jellyfin's TV Guide Data Providers (known 10.10.x routing quirk on `POST /LiveTv/ListingProviders`). Could be worked around by writing directly to Jellyfin's config XML.
- **Clean up orphan ErsatzTV collections** when CHANNEL_DEFS shrinks — currently leaves stale rows when a channel is renamed/removed. Cosmetic; doesn't affect the user-facing channel list.
