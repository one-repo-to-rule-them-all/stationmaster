#!/usr/bin/env python3
r"""
delete_channels.py — remove ETV channels (and their playouts/anchors) by number.

Use cases:
  - A channel def was renamed and you want the stale row gone.
  - A duplicate channel (e.g. I Love Lucy on #10 and #23) needs cleanup
    after you turned on the dedupe filter in full_setup.py.

What it deletes for each channel number:
  1. PlayoutItem rows belonging to the channel's playout
  2. PlayoutAnchor for the playout
  3. The Playout row itself
  4. The Channel row

Does NOT delete shared Collections or Schedules — they may be referenced
by other channels (e.g. when an auto-channel reused a manual channel's
Collection by name).

Usage:
    python tools\delete_channels.py 23 44
    python tools\delete_channels.py 23 44 --dry-run
"""

import argparse
import os
import sqlite3
import sys
from pathlib import Path


def _user_home():
    """Resolve %USERPROFILE% or fall back to ~ (for non-Windows tests)."""
    return os.environ.get("USERPROFILE") or str(Path.home())


def _default_etv_db():
    """Per-user default location of ErsatzTV's SQLite DB."""
    return str(Path(_user_home()) / "AppData" / "Local" / "ersatztv" /
               "ersatztv.sqlite3")


def main():
    """CLI entry point — delete specified channels and their dependent rows."""
    ap = argparse.ArgumentParser()
    ap.add_argument("numbers", nargs="+",
                    help="Channel numbers to delete (e.g. 23 44)")
    ap.add_argument("--dry-run", action="store_true",
                    help="Show what would be deleted without changing the DB")
    ap.add_argument("--db", default=os.environ.get("ETV_DB_PATH",
                                                    _default_etv_db()))
    args = ap.parse_args()

    if not os.path.exists(args.db):
        print(f"X DB not found: {args.db}", file=sys.stderr)
        return 2

    conn = sqlite3.connect(args.db)
    conn.row_factory = sqlite3.Row
    print(f"delete_channels.py")
    print(f"  DB     : {args.db}")
    print(f"  Mode   : {'DRY RUN' if args.dry_run else 'APPLY'}")
    print(f"  Channel: {', '.join(args.numbers)}\n")

    for num in args.numbers:
        ch = conn.execute(
            "SELECT Id, Number, Name FROM Channel WHERE Number = ?",
            (num,)).fetchone()
        if not ch:
            print(f"  - #{num}: not found, skipping")
            continue

        ch_id = ch["Id"]
        playouts = conn.execute(
            "SELECT Id FROM Playout WHERE ChannelId = ?",
            (ch_id,)).fetchall()
        playout_ids = [p["Id"] for p in playouts]
        n_items = 0
        if playout_ids:
            row = conn.execute(
                f"SELECT COUNT(*) AS n FROM PlayoutItem WHERE PlayoutId IN "
                f"({','.join('?'*len(playout_ids))})",
                playout_ids).fetchone()
            n_items = row["n"]

        print(f"  -> Channel #{num} '{ch['Name']}' (id={ch_id})")
        print(f"     playouts:    {len(playout_ids)}")
        print(f"     playoutitems:{n_items}")

        if args.dry_run:
            continue

        if playout_ids:
            placeholders = ",".join("?" * len(playout_ids))
            conn.execute(
                f"DELETE FROM PlayoutItem WHERE PlayoutId IN ({placeholders})",
                playout_ids)
            conn.execute(
                f"DELETE FROM PlayoutAnchor WHERE PlayoutId IN ({placeholders})",
                playout_ids)
            conn.execute(
                f"DELETE FROM Playout WHERE Id IN ({placeholders})",
                playout_ids)
        conn.execute("DELETE FROM Channel WHERE Id = ?", (ch_id,))
        print(f"     ✓ deleted\n")

    if not args.dry_run:
        conn.commit()
    conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
