#!/usr/bin/env python3
r"""
list_fitness_paths.py — dump every fitness video's title + on-disk path.

Why this exists:
  When fitness programs are organized by folder (Asylum/, Asylum 2/, T25/, ...)
  rather than by filename, the OtherVideoMetadata.Title alone can't distinguish
  Asylum Volume 1 from Volume 2. This helper prints each fitness video's
  Title alongside its parent folder so we can write correct patterns.

Usage:
    python tools\list_fitness_paths.py
    python tools\list_fitness_paths.py --grep asylum
"""

import argparse
import os
import sqlite3
import sys
from pathlib import Path
from collections import defaultdict

from dotenv import load_dotenv
load_dotenv()

# Force UTF-8 stdout — Windows defaults to cp1252 which can't
# encode the box-drawing chars and emoji in our output.
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass


def _user_home():
    """Resolve %USERPROFILE% with sane fallback."""
    return os.environ.get("USERPROFILE") or str(Path.home())


def _default_etv_db():
    """ETV's per-user SQLite location."""
    return str(Path(_user_home()) / "AppData" / "Local" / "ersatztv" /
               "ersatztv.sqlite3")


def main():
    """CLI entry point — dump OtherVideo titles + folder paths."""
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=os.environ.get("ETV_DB_PATH",
                                                    _default_etv_db()))
    ap.add_argument("--grep", default=None,
                    help="Filter to paths containing this substring")
    ap.add_argument("--by-folder", action="store_true",
                    help="Group by parent folder instead of listing flat")
    args = ap.parse_args()

    if not os.path.exists(args.db):
        print(f"X DB not found: {args.db}", file=sys.stderr); return 2

    conn = sqlite3.connect(args.db)
    conn.row_factory = sqlite3.Row

    # ETV schema (confirmed via PRAGMA): MediaVersion has per-kind FK
    # columns (OtherVideoId, MovieId, EpisodeId, ...) instead of a single
    # polymorphic MediaItemId. MediaFile then links via MediaVersionId.
    rows = conn.execute("""
        SELECT  ovm.Title  AS title,
                mf.Path    AS file_path,
                lp.Path    AS lib_path
        FROM    OtherVideo ov
        JOIN    MediaItem mi      ON mi.Id = ov.Id
        JOIN    MediaVersion mv   ON mv.OtherVideoId = ov.Id
        JOIN    MediaFile mf      ON mf.MediaVersionId = mv.Id
        LEFT JOIN OtherVideoMetadata ovm ON ovm.OtherVideoId = mi.Id
        JOIN    LibraryPath lp    ON lp.Id = mi.LibraryPathId
        WHERE   LOWER(lp.Path) LIKE '%fitness%'
        ORDER BY mf.Path
    """).fetchall()

    if not rows:
        print("(no fitness videos found)")
        return 0

    if args.grep:
        needle = args.grep.lower()
        rows = [r for r in rows
                if needle in (r["file_path"] or "").lower()
                or needle in (r["title"] or "").lower()]
        print(f"Filtered to {len(rows)} item(s) matching {args.grep!r}\n")

    if args.by_folder:
        # Group by immediate parent folder
        groups = defaultdict(list)
        for r in rows:
            p = (r["file_path"] or "").replace("\\", "/")
            parent = Path(p).parent.name or "<root>"
            groups[parent].append(r)
        for parent in sorted(groups):
            items = groups[parent]
            print(f"\n-- {parent}/  ({len(items)} files) --")
            for r in items[:10]:
                print(f"   {r['title'] or '<no title>'}")
                print(f"     {r['file_path']}")
            if len(items) > 10:
                print(f"   ... and {len(items) - 10} more")
    else:
        for r in rows:
            t = r["title"] or "<no title>"
            p = r["file_path"] or "<no path>"
            print(f"  {t}")
            print(f"      {p}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
