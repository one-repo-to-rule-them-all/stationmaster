#!/usr/bin/env python3
r"""
cleanup_standup_folders.py — fix the misnamed comedian folders left
behind by reorg_standup's heuristic when the comedian's name doesn't
appear at the start of the filename.

This consolidates known-wrong folder names into the right comedian
bucket based on a manual mapping. Idempotent — safe to re-run.

Usage:
    python tools\cleanup_standup_folders.py
    python tools\cleanup_standup_folders.py --apply
"""

import argparse
import os
import shutil
import sys
import time
from pathlib import Path

# (wrong folder name, correct comedian/category, why)
RENAMES = [
    ("Arguing With",     "George Carlin",      "Arguing with Myself (2001)"),
    ("Beside Himself",   "Eddie Izzard",       "Beside Himself (1990s)"),
    ("Relative Disaster","Eddie Izzard",       "Relative Disaster (1996)"),
    ("Spark Of",         "Jeff Dunham",        "Spark of Insanity (2007)"),
    ("Comic Relief",     "Robin Williams",     "Comic Relief 1987 (Robin Williams set)"),
    ("Unhinged In",      "Eddie Griffin",      "Unhinged in Hollywood"),
    ("Def Comedy",       "Def Comedy Jam",     "Def Comedy Jam (multi-comedian)"),
    ("Latin Kings",      "Kings of Comedy",    "Latin Kings of Comedy (multi-comedian)"),
    ("The Original",     "Kings of Comedy",    "The Original Kings of Comedy (multi-comedian)"),
    ("Very Special",     "Multi-Artist Specials","A Very Special Christmas Special"),
    ("All Over",         "Multi-Artist Specials","All Over the Map (unclear attribution)"),
]


def main():
    """CLI entry — consolidate misnamed standup folders into correct buckets."""
    ap = argparse.ArgumentParser()
    ap.add_argument("path",
        nargs="?",
        default=str(Path(os.environ.get("NAS_CONTAINER_PATH", "Z:\\")) /
                    "Videos" / "Stand Up Comedy"),
        help="Stand Up Comedy library root")
    ap.add_argument("--apply", action="store_true",
                    help="Actually move folders (default: dry run)")
    args = ap.parse_args()

    root = Path(args.path)
    if not root.exists():
        print(f"X path not found: {root}", file=sys.stderr); return 2

    print(f"cleanup_standup_folders.py")
    print(f"  Root  : {root}")
    print(f"  Mode  : {'APPLY' if args.apply else 'dry-run'}")
    print()

    print(f"Planned consolidations:")
    moves = []
    for wrong, correct, note in RENAMES:
        src_dir = root / wrong
        dst_dir = root / correct
        if not src_dir.exists():
            print(f"  -  '{wrong}' not present (skip)")
            continue
        files = [f for f in src_dir.iterdir() if f.is_file()]
        if not files:
            print(f"  -  '{wrong}' empty (skip)")
            continue
        print(f"  ** '{wrong}\\' -> '{correct}\\'  ({len(files)} files)  [{note}]")
        for f in files[:3]:
            print(f"        {f.name}")
        if len(files) > 3:
            print(f"        ... and {len(files) - 3} more")
        for f in files:
            moves.append((f, dst_dir / f.name))

    if not moves:
        print("\nNothing to do.")
        return 0

    if not args.apply:
        print(f"\nDRY RUN -- re-run with --apply to commit.")
        return 0

    print(f"\nApplying...")
    t0 = time.time()
    moved = 0
    failed = 0
    created = set()
    for src, dst in moves:
        if dst.parent not in created:
            try:
                dst.parent.mkdir(parents=True, exist_ok=True)
                created.add(dst.parent)
            except Exception as e:
                print(f"  X mkdir {dst.parent}: {e}"); failed += 1; continue
        try:
            if dst.exists():
                print(f"    ! dst exists, skipping: {dst.name}")
                continue
            os.rename(src, dst)
            moved += 1
        except Exception as e:
            print(f"    X {src.name}: {e}"); failed += 1

    # Now remove the old (empty) wrong-name folders
    removed_dirs = 0
    for wrong, _, _ in RENAMES:
        d = root / wrong
        if d.exists():
            try:
                if not any(d.iterdir()):
                    d.rmdir()
                    removed_dirs += 1
            except Exception:
                pass

    print(f"\nDone in {time.time()-t0:.1f}s")
    print(f"  moved   : {moved}")
    print(f"  failed  : {failed}")
    print(f"  cleaned : {removed_dirs} empty dirs")
    return 0


if __name__ == "__main__":
    sys.exit(main())
