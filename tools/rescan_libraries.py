#!/usr/bin/env python3
"""
rescan_libraries.py — force ErsatzTV to rescan via the SQLite DB.

ErsatzTV legacy's /api/v1/libraries route is Blazor-handled and returns HTML,
not JSON, so we can't use a REST call to trigger scans. Supported path:

    1. Stop ErsatzTV
    2. NULL out LibraryPath.LastScan for the paths you want rescanned
    3. Start ErsatzTV — on startup it scans every path with LastScan = NULL
    4. Poll MediaItem count for stability

Usage:
    python rescan_libraries.py                                  # list libs
    python rescan_libraries.py --grep "i love lucy"             # grep only
    python rescan_libraries.py --force-rescan                   # rescan all
    python rescan_libraries.py --force-rescan --library Shows   # one library
    python rescan_libraries.py --force-rescan --no-restart      # just NULL
"""

import argparse
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

# Force UTF-8 stdout — Windows defaults to cp1252 which can't
# encode the box-drawing chars and emoji in our output.
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass


def _user_home() -> str:
    return os.environ.get("USERPROFILE") or str(Path.home())


def _default_etv_db() -> str:
    return str(Path(_user_home()) / "AppData" / "Local" / "ersatztv" /
               "ersatztv.sqlite3")


def _default_etv_exe() -> str:
    return str(Path(_user_home()) / "ersatztv" / "ErsatzTV.exe")


ETV_DB_PATH  = os.environ.get("ETV_DB_PATH", _default_etv_db())
ETV_EXE_PATH = os.environ.get("ETV_EXE_PATH", _default_etv_exe())
ETV_HOST     = os.environ.get("ETV_HOST", "http://localhost:8409")


def open_db_rw() -> sqlite3.Connection:
    """Open the ErsatzTV SQLite DB read-write. Exits the process if the file is missing."""
    if not os.path.exists(ETV_DB_PATH):
        print(f"X ErsatzTV DB not found at {ETV_DB_PATH}", file=sys.stderr)
        sys.exit(2)
    conn = sqlite3.connect(ETV_DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def table_cols(conn, table):
    """Return set of column names for a SQLite table (used for schema-defensive queries)."""
    return {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}


def list_libraries(conn):
    """Return list of {id, name, kind, paths[]} for every ETV library."""
    lib_cols = table_cols(conn, "Library")
    name_col = "Name" if "Name" in lib_cols else "name"
    if "MediaKind" in lib_cols:
        kind_sel = "l.MediaKind"
    elif "MediaSourceId" in lib_cols:
        kind_sel = "l.MediaSourceId AS MediaKind"
    else:
        kind_sel = "NULL AS MediaKind"

    libs = conn.execute(
        f"SELECT l.Id AS id, l.{name_col} AS name, {kind_sel} FROM Library l"
    ).fetchall()

    lp_cols = table_cols(conn, "LibraryPath")
    has_last_scan = "LastScan" in lp_cols
    out = []
    for r in libs:
        if has_last_scan:
            paths = conn.execute(
                "SELECT Id AS id, Path AS path, LastScan AS last_scan "
                "FROM LibraryPath WHERE LibraryId = ?", (r["id"],)).fetchall()
        else:
            paths = conn.execute(
                "SELECT Id AS id, Path AS path, NULL AS last_scan "
                "FROM LibraryPath WHERE LibraryId = ?", (r["id"],)).fetchall()
        out.append({
            "id": r["id"], "name": r["name"], "kind": r["MediaKind"],
            "paths": [dict(p) for p in paths],
        })
    return out


def grep_media(conn, needle):
    """Search Show/Movie/OtherVideo metadata for titles containing `needle` (case-insensitive)."""
    pat = f"%{needle.lower()}%"
    hits = {"shows": [], "movies": [], "other": []}
    for sql, bucket in (
        ("SELECT Title FROM ShowMetadata       WHERE LOWER(Title) LIKE ?", "shows"),
        ("SELECT Title FROM MovieMetadata      WHERE LOWER(Title) LIKE ?", "movies"),
        ("SELECT Title FROM OtherVideoMetadata WHERE LOWER(Title) LIKE ?", "other"),
    ):
        try:
            for (t,) in conn.execute(sql, (pat,)).fetchall():
                if t:
                    hits[bucket].append(t)
        except sqlite3.OperationalError:
            pass
    return hits


def media_count(conn):
    """COUNT(*) of MediaItem rows, or -1 on error."""
    try:
        return conn.execute("SELECT COUNT(*) FROM MediaItem").fetchone()[0]
    except Exception:
        return -1


def null_last_scan(conn, name_filter=None):
    """Set LibraryPath.LastScan = NULL on matching paths so ETV rescans on next startup."""
    lp_cols = table_cols(conn, "LibraryPath")
    if "LastScan" in lp_cols:
        scan_col = "LastScan"
    elif "LibraryRefreshTime" in lp_cols:
        scan_col = "LibraryRefreshTime"
    else:
        print(f"  X LibraryPath has no LastScan-like column. Cols: {sorted(lp_cols)}")
        return 0

    libs = list_libraries(conn)
    if name_filter:
        libs = [l for l in libs
                if name_filter.lower() in (l["name"] or "").lower()]
        if not libs:
            print(f"  X No library matched name {name_filter!r}")
            return 0

    affected = 0
    for l in libs:
        for p in l["paths"]:
            r = conn.execute(
                f"UPDATE LibraryPath SET {scan_col} = NULL WHERE Id = ?",
                (p["id"],))
            affected += r.rowcount
            print(f"  o {l['name']}/  (path id={p['id']})  {p['path']}")
    conn.commit()
    return affected


def etv_is_running():
    """Return True if an ErsatzTV.exe process is running (Windows-only tasklist check)."""
    try:
        r = subprocess.run(
            ["tasklist", "/FI", "IMAGENAME eq ErsatzTV.exe", "/NH"],
            capture_output=True, text=True, timeout=10)
        return "ErsatzTV.exe" in r.stdout
    except Exception:
        return False


def kill_etv():
    """taskkill /F /IM ErsatzTV.exe. Idempotent (no-op if not running)."""
    if not etv_is_running():
        print("  (ErsatzTV not running)")
        return
    try:
        subprocess.run(["taskkill", "/F", "/IM", "ErsatzTV.exe"],
                       capture_output=True, text=True, timeout=15)
        print("  + ErsatzTV stopped")
    except Exception as e:
        print(f"  ! Could not stop ErsatzTV: {e}")
    time.sleep(3)


def start_etv():
    """Spawn ErsatzTV.exe detached and wait for /iptv/channels.m3u to respond. Returns True on success."""
    if not os.path.exists(ETV_EXE_PATH):
        print(f"  X ErsatzTV.exe not at {ETV_EXE_PATH}")
        return False
    try:
        subprocess.Popen(
            [ETV_EXE_PATH],
            creationflags=(subprocess.DETACHED_PROCESS |
                           subprocess.CREATE_NEW_PROCESS_GROUP))
        print(f"  + ErsatzTV launched")
    except Exception as e:
        print(f"  X Could not launch ErsatzTV: {e}")
        return False

    import requests
    print("  Waiting for ErsatzTV API", end="", flush=True)
    for _ in range(45):
        time.sleep(2)
        try:
            r = requests.get(f"{ETV_HOST}/iptv/channels.m3u", timeout=3)
            if r.ok:
                print(" +")
                return True
        except Exception:
            pass
        print(".", end="", flush=True)
    print(" timed out")
    return False


def wait_for_scan_stable(timeout=1800, poll=15, stable_for=90):
    """Poll MediaItem count until it has been stable for `stable_for` seconds and > 0."""
    conn = sqlite3.connect(ETV_DB_PATH)
    last_count = -1
    stable_since = None
    elapsed = 0
    print(f"  Polling MediaItem count "
          f"(timeout={timeout}s, stable_for={stable_for}s)")
    while elapsed < timeout:
        time.sleep(poll)
        elapsed += poll
        try:
            n = conn.execute("SELECT COUNT(*) FROM MediaItem").fetchone()[0]
        except Exception:
            n = -1
        marker = ""
        if n != last_count:
            stable_since = time.time()
            last_count = n
            marker = " (changed)"
        elif n > 0 and stable_since:
            stable_for_now = int(time.time() - stable_since)
            marker = f" (stable {stable_for_now}s)"
            if stable_for_now >= stable_for:
                print(f"    t={elapsed:>4}s  count={n}  + stable")
                conn.close()
                return n
        print(f"    t={elapsed:>4}s  count={n}{marker}")
    conn.close()
    return -1


def print_library_summary(libs):
    """Pretty-print the library list with paths and LastScan timestamps."""
    if not libs:
        print("  (no libraries -- ETV DB has none)")
        return
    print(f"  {len(libs)} library/libraries:")
    for l in libs:
        print(f"   - id={l['id']:>2}  name={l['name']!r}  "
              f"kind={l['kind']}  ({len(l['paths'])} path(s))")
        for p in l["paths"]:
            print(f"        path id={p['id']:>2}  LastScan={p['last_scan']}")
            print(f"        path     {p['path']}")


def main():
    """CLI entry point — list libraries, optionally grep, optionally force a rescan."""
    ap = argparse.ArgumentParser(
        description="ErsatzTV library rescan helper (SQLite-driven)")
    ap.add_argument("--grep", default=None)
    ap.add_argument("--force-rescan", action="store_true")
    ap.add_argument("--library", default=None)
    ap.add_argument("--no-restart", action="store_true")
    ap.add_argument("--scan-timeout", type=int, default=1800)
    args = ap.parse_args()

    print(f"rescan_libraries.py")
    print(f"  DB     : {ETV_DB_PATH}")
    print(f"  ETV    : {ETV_HOST}")
    print()

    conn = open_db_rw()
    libs = list_libraries(conn)
    print_library_summary(libs)
    before = media_count(conn)
    print(f"\n  MediaItem count: {before}")

    if args.grep:
        hits = grep_media(conn, args.grep)
        n_total = sum(len(v) for v in hits.values())
        print(f"\nGrep for {args.grep!r}: {n_total} hits")
        for bucket, names in hits.items():
            if names:
                print(f"  [{bucket}]")
                for nm in sorted(set(names)):
                    print(f"    {nm}")
        if n_total == 0:
            print(f"  X Nothing matched. Likely causes:")
            print(f"    1. File landed after last ETV scan -- use --force-rescan")
            print(f"    2. Folder isn't covered by any LibraryPath above")
            print(f"    3. Filename format confused ETV -- check ETV logs")

    if args.force_rescan:
        print(f"\n-- Forcing rescan --")
        affected = null_last_scan(conn, name_filter=args.library)
        print(f"  Nulled LastScan on {affected} path(s)")
        conn.close()

        if args.no_restart:
            print("\n  --no-restart: ETV not restarted. "
                  "Restart it manually to trigger the scan.")
            return 0

        print("\n-- Restarting ErsatzTV --")
        kill_etv()
        if not start_etv():
            return 1
        n = wait_for_scan_stable(timeout=args.scan_timeout)
        delta = (n - before) if (n >= 0 and before >= 0) else "?"
        print(f"\n  Scan complete. before={before} after={n} delta={delta}")

        if args.grep:
            print(f"\n-- Re-grep for {args.grep!r} --")
            conn2 = open_db_rw()
            hits = grep_media(conn2, args.grep)
            n_total = sum(len(v) for v in hits.values())
            if n_total:
                for bucket, names in hits.items():
                    if names:
                        print(f"  [{bucket}]")
                        for nm in sorted(set(names)):
                            print(f"    {nm}")
                print(f"  + ErsatzTV now sees {args.grep!r}")
            else:
                print(f"  X Still nothing. The path isn't covered by any "
                      f"ETV library -- check the LibraryPath list above.")
            conn2.close()
    else:
        conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
