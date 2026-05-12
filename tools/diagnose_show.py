#!/usr/bin/env python3
r"""
diagnose_show.py — figure out why ErsatzTV scanned a TV show and then dropped it.

Run AFTER a --force-rescan that ended with delta=0 but you saw the show in ETV
for a moment before it disappeared.

What it does:
  1. Reads %LOCALAPPDATA%\ersatztv\logs\ersatztv<today>.log and prints every
     line mentioning the show name (case-insensitive) during the most recent
     scan window.
  2. Walks the show's folder on the NAS and prints its layout — flat vs.
     Season XX vs. weird — so you can see what ETV's parser is choking on.
  3. Suggests the fix.

Usage:
    python diagnose_show.py "i love lucy"
    python diagnose_show.py "boondocks" --nas-base "Z:\Videos\TV Shows"
"""

import argparse
import datetime as dt
import os
import sys
from pathlib import Path

from dotenv import load_dotenv
load_dotenv()

# Force UTF-8 stdout — Windows defaults to cp1252 which can't
# encode the box-drawing chars and emoji in our output.
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass


def _user_home():
    return os.environ.get("USERPROFILE") or str(Path.home())


ETV_LOG_DIR = Path(_user_home()) / "AppData" / "Local" / "ersatztv" / "logs"
DEFAULT_NAS_SHOWS = "Z:\\Videos\\TV Shows"


def find_log_files():
    """Return ErsatzTV log files newest-first, or [] if the log dir is missing."""
    if not ETV_LOG_DIR.exists():
        return []
    return sorted(ETV_LOG_DIR.glob("ersatztv*.log"),
                  key=lambda p: p.stat().st_mtime, reverse=True)


def grep_log(needle, max_lines=200):
    """Print log lines mentioning `needle` from the most recent ETV log."""
    needle_l = needle.lower()
    files = find_log_files()
    if not files:
        print(f"  X No ETV log files in {ETV_LOG_DIR}")
        return
    # Just grep the most recent log
    log = files[0]
    print(f"  Reading: {log}")
    hits = []
    try:
        with open(log, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                if needle_l in line.lower():
                    hits.append(line.rstrip())
    except Exception as e:
        print(f"  X Could not read log: {e}")
        return
    if not hits:
        print(f"  (no log lines mentioning {needle!r})")
        print(f"  Try a shorter substring or check {log} manually.")
        return
    print(f"  {len(hits)} matching log line(s) (showing last {min(max_lines, len(hits))}):")
    for h in hits[-max_lines:]:
        print(f"     {h}")


def find_show_folder(needle, nas_base):
    """Locate the show's folder under the NAS root by substring match."""
    base = Path(nas_base)
    if not base.exists():
        print(f"  X NAS path not accessible: {base}")
        print(f"  (is Z: mounted? net use Z:)")
        return None
    needle_l = needle.lower()
    matches = []
    try:
        for entry in base.iterdir():
            if entry.is_dir() and needle_l in entry.name.lower():
                matches.append(entry)
    except PermissionError as e:
        print(f"  X PermissionError walking {base}: {e}")
        return None
    if not matches:
        print(f"  X No folder matching {needle!r} under {base}")
        print(f"  Folders containing similar words:")
        try:
            for entry in sorted(base.iterdir()):
                if not entry.is_dir():
                    continue
                # show any dir whose first word starts with needle's first char
                if entry.name[:1].lower() == needle_l[:1]:
                    print(f"     {entry.name}")
        except Exception:
            pass
        return None
    if len(matches) > 1:
        print(f"  Multiple folder matches:")
        for m in matches:
            print(f"     {m}")
    return matches[0]


def describe_layout(folder):
    """Print folder layout to 2 levels deep, summarizing structure."""
    print(f"\n  Layout of {folder}:")
    try:
        children = sorted(folder.iterdir(), key=lambda p: p.name.lower())
    except Exception as e:
        print(f"     X cannot enumerate: {e}")
        return None

    subdirs = [c for c in children if c.is_dir()]
    files = [c for c in children if c.is_file()]
    print(f"     {len(subdirs)} subdir(s), {len(files)} file(s) at root")

    season_pattern_strict = 0
    season_pattern_loose = 0
    other_subdirs = []
    for d in subdirs:
        n = d.name.lower()
        # ETV strict: "Season XX" (e.g. Season 01)
        import re
        if re.match(r"^season\s+\d+$", n):
            season_pattern_strict += 1
        elif re.match(r"^s\s*\d+$|^season.*\d+", n):
            season_pattern_loose += 1
        else:
            other_subdirs.append(d.name)

    print(f"     subdirs matching strict 'Season NN': {season_pattern_strict}")
    print(f"     subdirs matching loose 'Season..NN' / 'sN': {season_pattern_loose}")
    if other_subdirs[:8]:
        print(f"     other subdirs: {other_subdirs[:8]}")

    # Show first few files at root level
    video_exts = {".mkv", ".mp4", ".avi", ".m4v", ".ts", ".wmv", ".mov", ".webm"}
    root_videos = [f for f in files if f.suffix.lower() in video_exts]
    if root_videos:
        print(f"     ! {len(root_videos)} video files at ROOT (no season folder)")
        for f in root_videos[:5]:
            print(f"        {f.name}")

    return {
        "strict_season_count": season_pattern_strict,
        "loose_season_count": season_pattern_loose,
        "root_video_count": len(root_videos),
        "other_subdirs": other_subdirs,
    }


def diagnose_and_advise(layout):
    """Look at the layout summary and print the most likely fix."""
    print("\n  Diagnosis:")
    if layout is None:
        print("     (can't diagnose -- couldn't read folder)")
        return
    if layout["strict_season_count"] > 0 and layout["root_video_count"] == 0:
        print("     + Looks correct: 'Season NN' subfolders, no stray videos at root.")
        print("       If ETV still drops these, it's likely an FFprobe parse error.")
        print("       Search the log output above for 'FFprobe' or 'failed' lines.")
    elif layout["root_video_count"] > 0:
        print("     ! Video files at the ROOT of the show folder.")
        print("       ErsatzTV requires Season NN/ subfolders.")
        print("       Fix: organize files into Season 01/, Season 02/ etc.")
    elif layout["loose_season_count"] > 0:
        print("     ! Subfolders look like seasons but don't match the strict")
        print("       'Season NN' regex ETV expects.")
        print(f"       Rename them to 'Season 01', 'Season 02', ...")
    elif layout["other_subdirs"]:
        print("     ! No Season-pattern subfolders -- ETV won't parse this as a show.")
        print(f"       Subdirs present: {layout['other_subdirs']}")
        print(f"       Reorganize episodes under Season NN/ folders.")


def main():
    """CLI entry point — grep the ETV log for the show, walk its NAS folder, advise on the fix."""
    ap = argparse.ArgumentParser()
    ap.add_argument("show", help="Show name substring (case-insensitive)")
    ap.add_argument("--nas-base", default=os.environ.get(
        "NAS_SHOWS_FULL_PATH", DEFAULT_NAS_SHOWS),
        help="Root TV-shows folder on the NAS (default Z:\\Videos\\TV Shows)")
    args = ap.parse_args()

    print(f"diagnose_show.py")
    print(f"  Looking for: {args.show!r}")
    print(f"  NAS root  : {args.nas_base}")

    print(f"\n-- ErsatzTV log scan --")
    grep_log(args.show)

    print(f"\n-- NAS folder layout --")
    folder = find_show_folder(args.show, args.nas_base)
    layout = describe_layout(folder) if folder else None

    diagnose_and_advise(layout)
    print()
    return 0


if __name__ == "__main__":
    sys.exit(main())
