#!/usr/bin/env python3
"""
migrate_libraries_to_unc.py — rewrite ErsatzTV LibraryPath rows from a mapped
drive letter (e.g. Z:\\) to a UNC path (\\\\wdmycloud\\Public\\...).

Why:
    Mapped drive letters (`net use Z: \\\\host\\share`) are per-interactive-session
    in Windows. They are not visible to a Windows *service* even when that
    service runs under the same user account that mapped the drive. As soon as
    we wrap ErsatzTV in a service for autostart, every LibraryPath that points
    at Z:\\... starts resolving to "path not found" and the scanner reports
    MediaItem count = 0.

    The fix is to point ErsatzTV directly at the UNC path. SMB is reached the
    same way whether you're a service or an interactive user — no drive
    mapping required.

What it touches:
    LibraryPath.Path                              -- always
    Library.LastScan / LastScanned (if present)   -- NULLed so ETV rescans

What it does NOT touch:
    MediaItem.Path / MediaFile.Path / etc.        -- ETV re-derives these on
    rescan from LibraryPath, so leaving them alone is fine. They get
    overwritten the next time the scanner runs.

Usage:
    python tools\\migrate_libraries_to_unc.py                       # dry-run
    python tools\\migrate_libraries_to_unc.py --commit               # apply
    python tools\\migrate_libraries_to_unc.py --commit --no-rescan   # don't null LastScan
    python tools\\migrate_libraries_to_unc.py --commit \\
        --drive Z: --unc "\\\\wdmycloud\\Public"                       # override

Idempotent: safe to re-run. Paths already in UNC form are left alone.
"""

import argparse
import os
import re
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass


def _user_home() -> str:
    return os.environ.get("USERPROFILE") or str(Path.home())


def _default_etv_db() -> str:
    return str(Path(_user_home()) / "AppData" / "Local" / "ersatztv" /
               "ersatztv.sqlite3")


ETV_DB_PATH = os.environ.get("ETV_DB_PATH", _default_etv_db())


def _table_cols(conn: sqlite3.Connection, table: str) -> set[str]:
    """Return set of column names for `table`. Empty set if table missing."""
    try:
        return {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
    except sqlite3.OperationalError:
        return set()


def _build_rewrite(drive: str, unc: str):
    """
    Return a function that rewrites a single path string.

    Handles:
      Z:\\Videos\\Movies                  -> \\\\host\\share\\Videos\\Movies
      z:/videos/tv shows                  -> \\\\host\\share/videos/tv shows
      Z:                                  -> \\\\host\\share
    Leaves untouched:
      already-UNC paths
      paths on a different drive letter
      relative paths (shouldn't appear in this table, but defensive)
    """
    drive_letter = drive.rstrip(":").rstrip("\\").upper()
    # Anchor on start-of-string + drive letter + optional colon + optional separator.
    # Capture group 1 is the rest of the path (may be empty, may start with \ or /).
    pat = re.compile(rf"^{re.escape(drive_letter)}:(.*)$", re.IGNORECASE)
    unc_root = unc.rstrip("\\").rstrip("/")

    def rewrite(p: str) -> str:
        if not p:
            return p
        if p.startswith("\\\\") or p.startswith("//"):
            return p  # already UNC
        m = pat.match(p)
        if not m:
            return p  # different drive, leave alone
        tail = m.group(1)
        # Normalize separator at the join — UNC root + (\ or empty) + tail
        if not tail:
            return unc_root
        if tail[0] not in ("\\", "/"):
            tail = "\\" + tail
        return unc_root + tail

    return rewrite


def list_paths(conn: sqlite3.Connection):
    """Return list of (id, path, library_name) tuples for every LibraryPath."""
    lib_cols = _table_cols(conn, "Library")
    name_col = "Name" if "Name" in lib_cols else "name"
    rows = conn.execute(
        f"SELECT lp.Id AS id, lp.Path AS path, l.{name_col} AS lib_name "
        f"FROM LibraryPath lp "
        f"LEFT JOIN Library l ON l.Id = lp.LibraryId "
        f"ORDER BY l.{name_col}, lp.Id"
    ).fetchall()
    return [(r[0], r[1], r[2]) for r in rows]


def plan_changes(rows, rewrite):
    """Return list of (id, old, new, lib_name) for rows whose path would change."""
    out = []
    for (lp_id, old, lib_name) in rows:
        new = rewrite(old)
        if new != old:
            out.append((lp_id, old, new, lib_name))
    return out


def apply_changes(conn: sqlite3.Connection, changes, null_lastscan: bool):
    """Write the path changes (and optionally null LastScan) in a single transaction."""
    cur = conn.cursor()
    cur.execute("BEGIN")
    try:
        for (lp_id, _old, new, _lib) in changes:
            cur.execute("UPDATE LibraryPath SET Path = ? WHERE Id = ?",
                        (new, lp_id))

        if null_lastscan:
            lp_cols = _table_cols(conn, "LibraryPath")
            scan_col = None
            for cand in ("LastScan", "LibraryRefreshTime"):
                if cand in lp_cols:
                    scan_col = cand
                    break
            if scan_col:
                ids = [lp_id for (lp_id, *_rest) in changes]
                if ids:
                    qmarks = ",".join("?" * len(ids))
                    cur.execute(
                        f"UPDATE LibraryPath SET {scan_col} = NULL "
                        f"WHERE Id IN ({qmarks})", ids)
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def backup_db(db_path: str) -> str:
    """Copy the DB to a timestamped .bak file next to it. Returns the new path."""
    import shutil
    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    bak = f"{db_path}.{ts}.bak"
    shutil.copy2(db_path, bak)
    # Also copy WAL/SHM siblings if present so the backup is consistent.
    for suffix in ("-wal", "-shm"):
        sib = db_path + suffix
        if os.path.exists(sib):
            shutil.copy2(sib, f"{bak}{suffix}")
    return bak


def check_etv_not_running() -> bool:
    """Refuse to run if ErsatzTV.exe is up — we don't want to fight the WAL."""
    import subprocess
    try:
        r = subprocess.run(
            ["tasklist", "/FI", "IMAGENAME eq ErsatzTV.exe", "/NH"],
            capture_output=True, text=True, timeout=10)
        return "ErsatzTV.exe" not in r.stdout
    except Exception:
        # Non-Windows or tasklist unavailable — best-effort; caller still gets
        # the row locking error from SQLite if ETV is actually running.
        return True


def main():
    ap = argparse.ArgumentParser(
        description="Rewrite ErsatzTV LibraryPath rows from Z:\\ to UNC.")
    ap.add_argument("--commit", action="store_true",
                    help="Actually apply changes (default is dry-run).")
    ap.add_argument("--drive", default=os.environ.get("NAS_DRIVE_LETTER", "Z:"),
                    help="Drive letter to rewrite (default: $NAS_DRIVE_LETTER or Z:).")
    ap.add_argument("--unc", default=os.environ.get("NAS_UNC_PATH",
                                                    "\\\\wdmycloud\\Public"),
                    help="UNC root to substitute (default: $NAS_UNC_PATH).")
    ap.add_argument("--db", default=ETV_DB_PATH,
                    help=f"ErsatzTV SQLite DB path (default: {ETV_DB_PATH}).")
    ap.add_argument("--no-backup", action="store_true",
                    help="Skip the timestamped DB snapshot (NOT recommended).")
    ap.add_argument("--no-rescan", action="store_true",
                    help="Do NOT null LastScan on rewritten paths. By default "
                         "rewritten paths get rescanned on next ETV start.")
    args = ap.parse_args()

    if not os.path.exists(args.db):
        print(f"X DB not found: {args.db}", file=sys.stderr)
        return 2

    if args.commit and not check_etv_not_running():
        print("X ErsatzTV.exe appears to be running. Stop it first:",
              file=sys.stderr)
        print("    taskkill /F /IM ErsatzTV.exe", file=sys.stderr)
        print("  ...or, once the service exists:", file=sys.stderr)
        print("    Stop-Service ErsatzTV", file=sys.stderr)
        return 3

    print(f"migrate_libraries_to_unc.py  ({'COMMIT' if args.commit else 'DRY-RUN'})")
    print(f"  DB     : {args.db}")
    print(f"  Drive  : {args.drive}")
    print(f"  UNC    : {args.unc}")
    print()

    rewrite = _build_rewrite(args.drive, args.unc)
    conn = sqlite3.connect(args.db)
    try:
        rows = list_paths(conn)
        if not rows:
            print("  (no LibraryPath rows in DB — nothing to do)")
            return 0

        print(f"  {len(rows)} LibraryPath row(s) total:")
        for (lp_id, path, lib_name) in rows:
            print(f"    id={lp_id:>3}  [{lib_name or '?'}]  {path}")

        changes = plan_changes(rows, rewrite)
        print()
        if not changes:
            print("  + Nothing to rewrite. All paths already on UNC or "
                  "different drive.")
            return 0

        print(f"  {len(changes)} path(s) to rewrite:")
        for (lp_id, old, new, lib_name) in changes:
            print(f"    id={lp_id:>3}  [{lib_name or '?'}]")
            print(f"           - {old}")
            print(f"           + {new}")

        if not args.commit:
            print()
            print("  (dry-run) Re-run with --commit to apply.")
            return 0

        if not args.no_backup:
            bak = backup_db(args.db)
            print(f"\n  + DB snapshot: {bak}")

        apply_changes(conn, changes,
                      null_lastscan=(not args.no_rescan))
        print(f"\n  + Wrote {len(changes)} path rewrite(s).")
        if not args.no_rescan:
            print("  + LastScan nulled — ETV will rescan these on next start.")
        print()
        print("  Next: start the ErsatzTV service and tail the log to confirm")
        print("        the scanner finds media at the new UNC paths.")
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
