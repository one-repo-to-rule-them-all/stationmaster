# archive/

Files in this directory are kept for historical reference but are **not** part
of the active stack. They were either:

- One-off cleanup scripts already applied (won't help in a fresh setup)
- Alternative install paths superseded by simpler ones in `tools/`
- Migration helpers for issues that no longer exist

Nothing here is referenced by `bootstrap.py`, `full_setup.py`, `tools/full_cleanup.py`,
`tools/factory_reset.py`, or `tools/diagnose.py`. Safe to ignore.

| File | Why it's here |
|---|---|
| `cleanup_standup_folders.py` | One-off rename map applied during initial reorg. The fix is baked into `tools/reorg_standup.py` now. |
| `migrate_libraries_to_unc.py` | One-off migration from drive-letter to UNC library paths. Current setup uses `Z:\` from the start, so no migration needed. |
| `install_ersatztv_service.ps1` | Alternative path: install ETV as a Windows service. The supported path is user-mode launch via Start-Process, which avoids LocalSystem permission issues with the NAS mount. |
| `uninstall_ersatztv_service.ps1` | Pair of the above. |
| `ersatztv-service.xml` | WinSW config for the above. |

If you ever need to reference one of these, you can — but the active tooling in `tools/` is the maintained path forward.
