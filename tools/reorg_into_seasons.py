#!/usr/bin/env python3
r"""
reorg_into_seasons.py — move flat-layout TV show files into Season NN/ subfolders.

ErsatzTV's show parser requires:
    <Library>/<Show Name>/Season NN/<episode file>

Jellyfin is more permissive and accepts a flat layout. If you set the show
up Jellyfin-first you can end up with files like:
    Z:\Videos\TV Shows\I love Lucy\s1ep01 the girls want to go to a nightclub.avi

ETV ingests these initially, fails Season/Episode parsing, then deletes them.

This script fixes that by:
    1. Reading each video file's name
    2. Parsing the season number (handles s1ep01 / S01E02 / 1x01 / Season 1 Ep 03 / etc.)
    3. Creating Season NN/ subfolders
    4. Moving files (os.rename -> atomic, same volume on SMB)

Usage:
    python reorg_into_seasons.py "Z:\Videos\TV Shows\I love Lucy"            # dry run
    python reorg_into_seasons.py "Z:\Videos\TV Shows\I love Lucy" --apply    # do it
    python reorg_into_seasons.py "Z:\Videos\TV Shows\The boondocks" --apply
    python reorg_into_seasons.py "Z:\Videos\TV Shows" --recursive --apply    # all shows
"""

import argparse
import os
import re
import shutil
import sys
from pathlib import Path

VIDEO_EXTS = {".mkv", ".mp4", ".avi", ".m4v", ".ts", ".wmv", ".mov",
              ".webm", ".mpg", ".mpeg", ".flv"}

# Order matters: most specific first.
SEASON_PATTERNS = [
    # S01E02 / s01e02 / S1E2 (most common)
    re.compile(r"(?:^|[^a-z0-9])[sS](\d{1,3})[eE]\d{1,3}"),
    # s1ep01 / S01EP02 (Lucy style)
    re.compile(r"(?:^|[^a-z0-9])[sS](\d{1,3})\s*[eE][pP]\d{1,3}"),
    # 1x01 / 01x02
    re.compile(r"(?:^|[^a-z0-9])(\d{1,3})x\d{1,3}(?:[^a-z0-9]|$)"),
    # Season 1 / Season.01
    re.compile(r"[sS]eason[\s._-]+(\d{1,3})"),
]


def parse_season(filename: str):
    """Returns the season number as int, or None if unparseable."""
    name = filename.rsplit("/", 1)[-1]
    name_noext = re.sub(r"\.[a-z0-9]{2,4}$", "", name, flags=re.I)
    for pat in SEASON_PATTERNS:
        m = pat.search(name_noext)
        if m:
            return int(m.group(1))
    return None


def plan_moves(show_folder: Path):
    """Returns (moves: [(src, dst)], skipped: [(path, reason)])."""
    moves = []
    skipped = []
    if not show_folder.exists() or not show_folder.is_dir():
        return moves, [(show_folder, "not a directory")]

    for entry in sorted(show_folder.iterdir()):
        if entry.is_dir():
            continue
        if entry.suffix.lower() not in VIDEO_EXTS:
            # Carry along sidecars (subs, nfo) when their video moves
            continue
        season = parse_season(entry.name)
        if season is None:
            skipped.append((entry, "no season pattern in filename"))
            continue
        season_dir = show_folder / f"Season {season:02d}"
        moves.append((entry, season_dir / entry.name))

    return moves, skipped


def build_sidecar_index(folder: Path) -> dict:
    """One-pass scan of folder; returns { stem: [non-video Path, ...] }.
    Used to avoid O(N^2) re-enumeration on slow SMB shares."""
    index = {}
    try:
        for entry in folder.iterdir():
            if entry.is_dir():
                continue
            if entry.suffix.lower() in VIDEO_EXTS:
                continue
            index.setdefault(entry.stem, []).append(entry)
    except Exception:
        pass
    return index


def reorg_show(show_folder: Path, apply: bool, with_sidecars: bool = True):
    """Plan (and optionally apply) Season NN/ moves for one show folder."""
    moves, skipped = plan_moves(show_folder)

    if not moves and not skipped:
        print(f"  (no video files in {show_folder})")
        return 0, 0

    # Group by destination season for a tidy preview
    by_season = {}
    for src, dst in moves:
        season_dir = dst.parent
        by_season.setdefault(season_dir, []).append((src, dst))

    print(f"  {len(moves)} file(s) -> {len(by_season)} season folder(s)")
    for season_dir in sorted(by_season):
        items = by_season[season_dir]
        print(f"    {season_dir.name} ← {len(items)} file(s)")
        for src, dst in items[:3]:
            print(f"        {src.name}")
        if len(items) > 3:
            print(f"        ... and {len(items) - 3} more")

    if skipped:
        print(f"  Skipped (unparseable): {len(skipped)}")
        for p, reason in skipped[:10]:
            print(f"    {p.name}  ({reason})")
        if len(skipped) > 10:
            print(f"    ... and {len(skipped) - 10} more")

    if not apply:
        print(f"\n  DRY RUN — no files moved. Re-run with --apply to commit.")
        return len(moves), len(skipped)

    print(f"\n  Applying moves...")
    sidecar_index = build_sidecar_index(show_folder) if with_sidecars else {}
    if sidecar_index:
        print(f"  ({sum(len(v) for v in sidecar_index.values())} potential "
              f"sidecar file(s) indexed)")
    # Create season folders up front (one mkdir each instead of per-file)
    for season_dir in by_season:
        season_dir.mkdir(parents=True, exist_ok=True)
    import time as _t
    t0 = _t.time()
    moved = 0
    total = len(moves)
    PROGRESS_EVERY = 10
    for i, (src, dst) in enumerate(moves, 1):
        try:
            if dst.exists():
                print(f"    ! dst exists, skipping: {dst.name}")
                continue
            os.rename(src, dst)
            moved += 1
            # Move any sidecars (.srt, .nfo, etc.) that share this file's stem
            if with_sidecars:
                for sc in sidecar_index.get(src.stem, []):
                    sc_dst = dst.parent / sc.name
                    if not sc_dst.exists():
                        try:
                            os.rename(sc, sc_dst)
                        except Exception:
                            pass
            if i % PROGRESS_EVERY == 0 or i == total:
                rate = i / max(_t.time() - t0, 0.001)
                eta = (total - i) / max(rate, 0.001)
                print(f"    [{i:>4}/{total}]  {rate:>5.1f} files/s  "
                      f"eta {eta:>5.1f}s")
        except Exception as e:
            print(f"    X move failed: {src.name} -> {dst}: {e}")
    elapsed = _t.time() - t0
    print(f"  {moved} of {len(moves)} files moved in {elapsed:.1f}s "
          f"({moved/max(elapsed,0.001):.1f} files/s).")
    return moved, len(skipped)


def main():
    """CLI entry point — runs reorg_show against one folder or every show under a library root."""
    ap = argparse.ArgumentParser(
        description="Reorganize flat TV-show folders into Season NN/ subdirs")
    ap.add_argument("path", help="Show folder (or library root with --recursive)")
    ap.add_argument("--apply", action="store_true",
                    help="Actually move files (default: dry run)")
    ap.add_argument("--recursive", action="store_true",
                    help="Treat `path` as a library root and process every "
                         "show subfolder under it")
    ap.add_argument("--no-sidecars", action="store_true",
                    help="Don't move .srt/.nfo/etc sidecar files with videos")
    args = ap.parse_args()

    root = Path(args.path)
    if not root.exists():
        print(f"X path does not exist: {root}")
        return 2

    print(f"reorg_into_seasons.py")
    print(f"  Target : {root}")
    print(f"  Mode   : {'APPLY' if args.apply else 'dry-run'}")
    print()

    if args.recursive:
        shows = [d for d in sorted(root.iterdir()) if d.is_dir()]
        print(f"  Found {len(shows)} potential show folder(s)\n")
        total_moves = 0
        total_skipped = 0
        for s in shows:
            # Only reorg if the show looks flat (has root-level videos)
            has_root_video = any(
                f.is_file() and f.suffix.lower() in VIDEO_EXTS
                for f in s.iterdir()
            )
            if not has_root_video:
                continue
            print(f"-- {s.name} --")
            moved, skipped = reorg_show(s, args.apply,
                                         with_sidecars=not args.no_sidecars)
            total_moves += moved
            total_skipped += skipped
            print()
        print(f"\nTotal: moves={'planned' if not args.apply else 'applied'}="
              f"{total_moves}  skipped={total_skipped}")
    else:
        reorg_show(root, args.apply, with_sidecars=not args.no_sidecars)

    return 0


if __name__ == "__main__":
    sys.exit(main())
