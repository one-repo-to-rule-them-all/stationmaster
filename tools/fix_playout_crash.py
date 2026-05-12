#!/usr/bin/env python3
r"""
fix_playout_crash.py - recover ETV from a ScheduleItemsEnumeratorState crash loop.

After an orphan-cleanup pass (find_etv_duplicates.py --delete-orphans --apply)
ETV can end up in a tight crash loop spitting:

    SQLite Error 19: 'UNIQUE constraint failed:
    ScheduleItemsEnumeratorState.PlayoutAnchorPlayoutId'

This happens because the cleanup nuked MediaItems referenced by Playouts but
left the PlayoutAnchor / ScheduleItemsEnumeratorState / PlayoutItem rows in
place. When ETV starts up the rebuild service tries to INSERT a fresh
enumerator-state row for each Playout and trips the PK uniqueness check.

What this script does:
    1. Kills ErsatzTV.exe if running (otherwise the DB is locked).
    2. Reports which Collections are empty (likely cause of the orphan
       deletes) so you know what's broken.
    3. Deletes Playouts that point at empty Collections (they'll just keep
       crashing otherwise).
    4. Clears ScheduleItemsEnumeratorState + PlayoutAnchor + PlayoutItem for
       the surviving playouts so ETV rebuilds them cleanly on next start.
    5. Optionally restarts ETV.

Dry-run by default. Pass --apply to commit. --restart starts ETV after.

Usage:
    python tools\fix_playout_crash.py
    python tools\fix_playout_crash.py --apply
    python tools\fix_playout_crash.py --apply --restart
"""

import argparse
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

from dotenv import load_dotenv
load_dotenv()


def _user_home():
    return os.environ.get("USERPROFILE") or str(Path.home())


def _default_etv_db():
    return str(Path(_user_home()) / "AppData" / "Local" / "ersatztv" /
               "ersatztv.sqlite3")


def _default_etv_exe():
    p = os.environ.get("ETV_EXE_PATH")
    if p:
        return p
    return str(Path(_user_home()) / "ersatztv" / "ErsatzTV.exe")


def kill_etv():
    """Hard-kill ErsatzTV so we can write to the DB."""
    print("[1/5] Killing ErsatzTV.exe (if running)...")
    try:
        r = subprocess.run(
            ["taskkill", "/F", "/IM", "ErsatzTV.exe"],
            capture_output=True, text=True, timeout=15,
        )
        if r.returncode == 0:
            print("      killed.")
        elif "not found" in (r.stderr or "").lower() or "not found" in (r.stdout or "").lower():
            print("      not running.")
        else:
            print(f"      taskkill rc={r.returncode}: {r.stdout.strip()} {r.stderr.strip()}")
    except Exception as e:
        print(f"      taskkill failed: {e}")
    # Give Windows a moment to release the SQLite file handle.
    time.sleep(2)


def report_empty_collections(conn):
    """List Collections with zero items + the Playouts that depend on them."""
    print("\n[2/5] Empty Collections (these cause the empty-items warnings):")
    rows = conn.execute("""
        SELECT c.Id, c.Name, COUNT(ci.Id) AS items
        FROM Collection c
        LEFT JOIN CollectionItem ci ON ci.CollectionId = c.Id
        GROUP BY c.Id, c.Name
        HAVING COUNT(ci.Id) = 0
        ORDER BY c.Name
    """).fetchall()
    if not rows:
        print("      none. (good)")
        return []
    empty_ids = [r[0] for r in rows]
    for cid, name, _ in rows:
        print(f"      [{cid:>4}] {name}")
    return empty_ids


def find_doomed_playouts(conn, empty_collection_ids):
    """Playouts whose ProgramSchedule references one of the empty Collections."""
    if not empty_collection_ids:
        return []
    placeholders = ",".join("?" * len(empty_collection_ids))
    q = f"""
        SELECT DISTINCT p.Id, p.ProgramScheduleId, ps.Name
        FROM Playout p
        JOIN ProgramSchedule ps ON ps.Id = p.ProgramScheduleId
        JOIN ProgramScheduleItem psi ON psi.ProgramScheduleId = ps.Id
        WHERE psi.CollectionId IN ({placeholders})
    """
    rows = conn.execute(q, empty_collection_ids).fetchall()
    return rows


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true",
                    help="commit changes (default: dry-run)")
    ap.add_argument("--restart", action="store_true",
                    help="start ETV after fixing (only with --apply)")
    ap.add_argument("--db", default=_default_etv_db(), help="path to ersatztv.sqlite3")
    args = ap.parse_args()

    print(f"DB: {args.db}")
    if not Path(args.db).exists():
        print(f"ERROR: DB not found at {args.db}")
        return 2

    if args.apply:
        kill_etv()
    else:
        print("[1/5] DRY-RUN: not killing ETV (run with --apply to actually fix)")

    conn = sqlite3.connect(args.db)
    conn.execute("PRAGMA foreign_keys = ON")

    empty_ids = report_empty_collections(conn)
    doomed = find_doomed_playouts(conn, empty_ids)

    print("\n[3/5] Playouts that will be DELETED (empty-collection):")
    if not doomed:
        print("      none.")
    for pid, psid, psname in doomed:
        print(f"      Playout {pid}  ProgramSchedule {psid}  ({psname})")

    # Count stale state rows
    sies_count = conn.execute("SELECT COUNT(*) FROM ScheduleItemsEnumeratorState").fetchone()[0]
    anchor_count = conn.execute("SELECT COUNT(*) FROM PlayoutAnchor").fetchone()[0]
    item_count = conn.execute("SELECT COUNT(*) FROM PlayoutItem").fetchone()[0]
    print(f"\n[4/5] Playout state tables BEFORE clear:")
    print(f"      ScheduleItemsEnumeratorState : {sies_count}")
    print(f"      PlayoutAnchor                : {anchor_count}")
    print(f"      PlayoutItem                  : {item_count}")

    if not args.apply:
        print("\n[5/5] DRY-RUN complete. Re-run with --apply to commit.")
        conn.close()
        return 0

    print("\n[5/5] Applying fixes...")
    cur = conn.cursor()

    # Delete doomed playouts (cascade should handle child rows, but be explicit)
    for pid, _, _ in doomed:
        cur.execute("DELETE FROM ScheduleItemsEnumeratorState WHERE PlayoutAnchorPlayoutId = ?", (pid,))
        cur.execute("DELETE FROM PlayoutAnchor WHERE PlayoutId = ?", (pid,))
        cur.execute("DELETE FROM PlayoutItem WHERE PlayoutId = ?", (pid,))
        cur.execute("DELETE FROM Playout WHERE Id = ?", (pid,))
    if doomed:
        print(f"      deleted {len(doomed)} doomed playout(s) and their state rows.")

    # Clear stale playout state for the SURVIVORS so ETV regenerates clean.
    cur.execute("DELETE FROM ScheduleItemsEnumeratorState")
    cur.execute("DELETE FROM PlayoutAnchor")
    cur.execute("DELETE FROM PlayoutItem")
    print("      cleared ScheduleItemsEnumeratorState / PlayoutAnchor / PlayoutItem.")

    conn.commit()

    # Force-rescan everything so anything that came back to disk gets re-picked up.
    cur.execute("UPDATE LibraryPath SET LastScan = NULL")
    conn.commit()
    print("      reset LibraryPath.LastScan = NULL (forces rescan on next ETV start).")

    conn.close()

    if args.restart:
        exe = _default_etv_exe()
        print(f"\n[+] Starting ETV: {exe}")
        if not Path(exe).exists():
            print(f"    ERROR: not found at {exe}")
            return 3
        # Detach so this script doesn't hang waiting on the process.
        subprocess.Popen(
            [exe],
            cwd=str(Path(exe).parent),
            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP | 0x00000008,  # DETACHED_PROCESS
            close_fds=True,
        )
        print("    started.")
        print("    Tail the log to confirm clean startup:")
        print(r'      Get-Content "$env:LOCALAPPDATA\ersatztv\logs\ersatztv.log" -Wait -Tail 30')

    print("\nDone.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
