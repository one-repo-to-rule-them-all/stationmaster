#!/usr/bin/env python3
r"""
list_channel_contents.py — dump what's actually in a channel's Collection.

When a channel reports "124 items" but you think there shouldn't be that
many, this tells you exactly which MediaItems are in the collection and
what kind each one is (Episode / Movie / OtherVideo). Useful for finding
TV show files that ETV mis-classified as movies due to folder layout.

Usage:
    python tools\list_channel_contents.py 134
    python tools\list_channel_contents.py "Dragon Ball Movies"
    python tools\list_channel_contents.py 134 --group-by-kind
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
    """CLI entry point — dump Collection contents grouped or flat."""
    ap = argparse.ArgumentParser()
    ap.add_argument("channel",
                    help="Channel number (e.g. 134) or name (e.g. 'Dragon Ball Movies')")
    ap.add_argument("--db", default=os.environ.get("ETV_DB_PATH",
                                                    _default_etv_db()))
    ap.add_argument("--group-by-kind", action="store_true",
                    help="Group by Episode / Movie / OtherVideo")
    args = ap.parse_args()

    if not os.path.exists(args.db):
        print(f"X DB not found: {args.db}", file=sys.stderr); return 2

    conn = sqlite3.connect(args.db)
    conn.row_factory = sqlite3.Row

    # Find channel by number or name
    if args.channel.isdigit():
        ch = conn.execute(
            "SELECT Id, Number, Name FROM Channel WHERE Number = ?",
            (args.channel,)).fetchone()
    else:
        ch = conn.execute(
            "SELECT Id, Number, Name FROM Channel WHERE LOWER(Name) = LOWER(?)",
            (args.channel,)).fetchone()
    if not ch:
        print(f"X Channel {args.channel!r} not found", file=sys.stderr)
        return 1

    print(f"Channel #{ch['Number']} '{ch['Name']}' (id={ch['Id']})\n")

    # Find Collection via Playout -> ProgramSchedule -> ProgramScheduleItem
    coll = conn.execute("""
        SELECT c.Id, c.Name
        FROM   Channel ch
        JOIN   Playout p              ON p.ChannelId = ch.Id
        JOIN   ProgramSchedule ps     ON ps.Id = p.ProgramScheduleId
        JOIN   ProgramScheduleItem psi ON psi.ProgramScheduleId = ps.Id
        JOIN   Collection c           ON c.Id = psi.CollectionId
        WHERE  ch.Id = ?
        LIMIT 1
    """, (ch["Id"],)).fetchone()
    if not coll:
        print("X No Collection wired to this channel"); return 1

    print(f"Collection: '{coll['Name']}' (id={coll['Id']})\n")

    # Pull every MediaItem in the collection + classify it
    rows = conn.execute("""
        SELECT mi.Id AS mid,
               CASE
                   WHEN ov.Id IS NOT NULL THEN 'OtherVideo'
                   WHEN m.Id IS NOT NULL  THEN 'Movie'
                   WHEN e.Id IS NOT NULL  THEN 'Episode'
                   ELSE 'Unknown'
               END AS kind,
               COALESCE(ovm.Title, mm.Title,
                        sm.Title || ' (episode)') AS display_title,
               NULL AS file_path
        FROM   CollectionItem ci
        JOIN   MediaItem mi ON mi.Id = ci.MediaItemId
        LEFT JOIN OtherVideo ov         ON ov.Id = mi.Id
        LEFT JOIN OtherVideoMetadata ovm ON ovm.OtherVideoId = mi.Id
        LEFT JOIN Movie m               ON m.Id = mi.Id
        LEFT JOIN MovieMetadata mm      ON mm.MovieId = m.Id
        LEFT JOIN Episode e             ON e.Id = mi.Id
        LEFT JOIN Season sea            ON sea.Id = e.SeasonId
        LEFT JOIN Show s                ON s.Id = sea.ShowId
        LEFT JOIN ShowMetadata sm       ON sm.ShowId = s.Id
        WHERE  ci.CollectionId = ?
        ORDER BY kind, display_title
    """, (coll["Id"],)).fetchall()

    if not rows:
        print("(collection is empty)"); return 0

    if args.group_by_kind:
        by_kind = defaultdict(list)
        for r in rows:
            by_kind[r["kind"]].append(r)
        for kind in sorted(by_kind):
            items = by_kind[kind]
            print(f"\n-- {kind} ({len(items)}) --")
            for r in items[:30]:
                print(f"   {r['display_title']}")
                if r['file_path']:
                    print(f"     {r['file_path']}")
            if len(items) > 30:
                print(f"   ... and {len(items) - 30} more")
        print(f"\nTotal: {len(rows)}")
    else:
        kind_counts = defaultdict(int)
        for r in rows:
            kind_counts[r["kind"]] += 1
            print(f"  [{r['kind']:<10}] {r['display_title']}")
            if r['file_path']:
                print(f"      {r['file_path']}")
        print(f"\nKind summary: " +
              ", ".join(f"{k}={v}" for k, v in sorted(kind_counts.items())))

    return 0


if __name__ == "__main__":
    sys.exit(main())
