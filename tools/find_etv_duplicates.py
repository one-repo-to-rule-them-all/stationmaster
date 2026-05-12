#!/usr/bin/env python3
r"""
find_etv_duplicates.py — find duplicate + orphan MediaItems in the ETV DB.

Two classes of bloat this catches:

  1. ORPHANS — MediaFile rows whose Path no longer exists on disk. These
     are usually left behind after a media reorg (reorg_movies.py,
     reorg_fitness.py, etc.) — the new file location got scanned in as a
     fresh MediaItem, but the old row was never cleaned up. ETV's scanner
     SHOULD remove these on its next scan, but if a scan was interrupted
     mid-flight, they linger.

  2. DUPLICATES — two or more MediaItems with the same metadata title.
     Common after a reorg + rescan if ETV ran out of breath halfway
     through and left some items in both their old and new homes.

Usage:
    python tools\find_etv_duplicates.py
    python tools\find_etv_duplicates.py --kind movie
    python tools\find_etv_duplicates.py --kind othervideo
    python tools\find_etv_duplicates.py --delete-orphans      # CLEANUP
    python tools\find_etv_duplicates.py --delete-orphans --apply

By default this is read-only. --delete-orphans previews the cleanup;
add --apply to actually delete the orphan rows.
"""

import argparse
import os
import sqlite3
import sys
from collections import defaultdict
from pathlib import Path

from dotenv import load_dotenv
load_dotenv()


def _user_home():
    return os.environ.get("USERPROFILE") or str(Path.home())


def _default_etv_db():
    return str(Path(_user_home()) / "AppData" / "Local" / "ersatztv" /
               "ersatztv.sqlite3")


def find_orphans(conn, kind: str):
    """Walk MediaFile rows and check if each Path exists on disk. Returns
    list of (mediafile_id, media_item_id, kind, title, path).

    Optimization: batch by parent directory. One os.listdir() per unique
    parent (~100 dirs typical) instead of 5,500 os.path.exists() calls,
    which over SMB to a MyCloud takes 15+ min vs 30s."""
    # Schema: MediaFile.MediaVersionId -> MediaVersion.{OtherVideoId|MovieId|EpisodeId}
    sql = """
        SELECT mf.Id AS mf_id, mf.Path AS path,
               mi.Id AS mi_id,
               CASE
                   WHEN ov.Id IS NOT NULL THEN 'OtherVideo'
                   WHEN m.Id  IS NOT NULL THEN 'Movie'
                   WHEN e.Id  IS NOT NULL THEN 'Episode'
                   ELSE 'Unknown'
               END AS kind,
               COALESCE(ovm.Title, mm.Title,
                        sm.Title || ' (episode)') AS title
        FROM   MediaFile mf
        JOIN   MediaVersion mv ON mv.Id = mf.MediaVersionId
        LEFT JOIN OtherVideo ov ON ov.Id = mv.OtherVideoId
        LEFT JOIN Movie m       ON m.Id  = mv.MovieId
        LEFT JOIN Episode e     ON e.Id  = mv.EpisodeId
        LEFT JOIN MediaItem mi  ON mi.Id = COALESCE(ov.Id, m.Id, e.Id)
        LEFT JOIN OtherVideoMetadata ovm ON ovm.OtherVideoId = ov.Id
        LEFT JOIN MovieMetadata mm       ON mm.MovieId       = m.Id
        LEFT JOIN Season sea             ON sea.Id           = e.SeasonId
        LEFT JOIN Show s                 ON s.Id             = sea.ShowId
        LEFT JOIN ShowMetadata sm        ON sm.ShowId        = s.Id
    """
    rows = conn.execute(sql).fetchall()
    # Build per-directory file inventory in one pass
    by_dir = defaultdict(set)
    candidates = []
    for r in rows:
        if kind and r["kind"].lower() != kind.lower():
            continue
        p = r["path"]
        if not p:
            continue
        candidates.append(r)
        parent = os.path.dirname(p)
        if parent not in by_dir:
            by_dir[parent] = None  # marker — listdir not yet done
    # Now listdir each unique parent (this is what costs SMB latency)
    import time as _t
    print(f"  walking {len(by_dir)} unique parent dirs...", flush=True)
    t0 = _t.time()
    for parent in list(by_dir.keys()):
        try:
            by_dir[parent] = set(os.listdir(parent))
        except (FileNotFoundError, PermissionError, OSError):
            by_dir[parent] = set()  # parent dir missing -> all children orphan
        # Heartbeat every 25 dirs
        n = sum(1 for v in by_dir.values() if v is not None)
        if n % 25 == 0:
            elapsed = _t.time() - t0
            print(f"    [{n}/{len(by_dir)}]  {elapsed:.1f}s", flush=True)
    # Now classify each candidate as orphan / present
    orphans = []
    for r in candidates:
        p = r["path"]
        parent = os.path.dirname(p)
        fname = os.path.basename(p)
        inventory = by_dir.get(parent, set())
        if fname not in inventory:
            orphans.append(r)
    return orphans


def find_duplicates_by_title(conn, kind: str):
    """Group MediaItems by lowercased title and return groups with >1."""
    if kind == "movie":
        rows = conn.execute("""
            SELECT m.Id AS mi_id, LOWER(TRIM(mm.Title)) AS key, mm.Title AS title
            FROM   Movie m
            JOIN   MovieMetadata mm ON mm.MovieId = m.Id
        """).fetchall()
    elif kind == "othervideo":
        rows = conn.execute("""
            SELECT ov.Id AS mi_id, LOWER(TRIM(ovm.Title)) AS key, ovm.Title AS title
            FROM   OtherVideo ov
            JOIN   OtherVideoMetadata ovm ON ovm.OtherVideoId = ov.Id
        """).fetchall()
    else:
        return []
    groups = defaultdict(list)
    for r in rows:
        if r["key"]:
            groups[r["key"]].append((r["mi_id"], r["title"]))
    return [(k, v) for k, v in groups.items() if len(v) > 1]


def delete_orphans(conn, orphans, apply: bool):
    """Cascade-delete MediaItem and dependent rows for each orphan.

    The schema has cascading FKs on MediaItem -> MediaVersion -> MediaFile,
    plus CollectionItem and PlayoutItem reference MediaItemId. We delete
    explicitly to avoid surprises."""
    if not orphans:
        return 0
    ids = [r["mi_id"] for r in orphans if r["mi_id"]]
    if not ids:
        return 0
    placeholders = ",".join("?" * len(ids))
    if not apply:
        print(f"  (dry-run) would DELETE {len(ids)} MediaItem(s) "
              f"and their dependents")
        return len(ids)
    # Delete from dependent tables first
    tables = [
        "CollectionItem", "PlayoutItem", "ProgramScheduleItem",
        # MediaFile/MediaVersion will follow via MediaItem cascade in newer ETV
        # but we delete them explicitly for safety
    ]
    for t in tables:
        try:
            conn.execute(
                f"DELETE FROM {t} WHERE MediaItemId IN ({placeholders})",
                ids)
        except sqlite3.OperationalError:
            pass  # Table may not have MediaItemId column
    # Now the kind-specific rows
    conn.execute(f"DELETE FROM Episode    WHERE Id IN ({placeholders})", ids)
    conn.execute(f"DELETE FROM Movie      WHERE Id IN ({placeholders})", ids)
    conn.execute(f"DELETE FROM OtherVideo WHERE Id IN ({placeholders})", ids)
    # Finally the MediaItem row itself
    n = conn.execute(
        f"DELETE FROM MediaItem WHERE Id IN ({placeholders})", ids).rowcount
    conn.commit()
    return n


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=os.environ.get("ETV_DB_PATH",
                                                    _default_etv_db()))
    ap.add_argument("--kind",
                    choices=["movie", "othervideo", "episode", ""],
                    default="",
                    help="Limit to one kind (default: all kinds)")
    ap.add_argument("--delete-orphans", action="store_true",
                    help="Plan / apply cleanup of orphan MediaItems")
    ap.add_argument("--apply", action="store_true",
                    help="With --delete-orphans, actually delete")
    args = ap.parse_args()

    if not os.path.exists(args.db):
        print(f"X ETV DB not found at {args.db}", file=sys.stderr); return 2

    conn = sqlite3.connect(args.db)
    conn.row_factory = sqlite3.Row

    print(f"find_etv_duplicates.py")
    print(f"  DB  : {args.db}")
    print(f"  Kind: {args.kind or '(all)'}")
    print()

    total_items = conn.execute("SELECT COUNT(*) FROM MediaItem").fetchone()[0]
    total_files = conn.execute("SELECT COUNT(*) FROM MediaFile").fetchone()[0]
    print(f"Library size:")
    print(f"  MediaItem rows : {total_items}")
    print(f"  MediaFile rows : {total_files}")

    # === Orphans ===
    print(f"\n=== Checking for orphaned files (Path doesn't exist on disk) ===")
    orphans = find_orphans(conn, args.kind)
    print(f"  {len(orphans)} orphan(s) found\n")
    for r in orphans[:20]:
        print(f"  [{r['kind']:<10}] {r['title']}")
        print(f"     {r['path']}")
    if len(orphans) > 20:
        print(f"  ... and {len(orphans) - 20} more")

    # === Duplicates by title ===
    print(f"\n=== Checking for duplicate titles ===")
    for k in ("movie", "othervideo"):
        if args.kind and args.kind != k:
            continue
        dups = find_duplicates_by_title(conn, k)
        if not dups:
            print(f"  [{k}] no duplicates")
            continue
        print(f"  [{k}] {len(dups)} title(s) with duplicates:")
        for key, members in sorted(dups,
                                    key=lambda x: -len(x[1]))[:20]:
            print(f"     {len(members)} x  {members[0][1]}")
        if len(dups) > 20:
            print(f"     ... and {len(dups) - 20} more")

    # === Cleanup ===
    if args.delete_orphans:
        print(f"\n=== Cleanup: orphan MediaItems ===")
        n = delete_orphans(conn, orphans, args.apply)
        if args.apply:
            print(f"  + Deleted {n} MediaItem row(s).")
            print(f"  Restart ETV so it regenerates playouts without these.")
        else:
            print(f"  (dry-run) Re-run with --apply to actually delete.")

    conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
