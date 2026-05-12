#!/usr/bin/env python3
r"""
audit_movies.py — survey the Movies library and classify what's there.

Why: movie folder conventions are messy. Some files are flat under the root,
others are in a single-movie folder, some are nested two levels deep, some
have edition tags, some have garbage quality strings. ETV's parser usually
copes but not always. Before we reorganize, let's see what we have.

What this prints:
  1. Per-file classification:
       FLAT_ROOT   : single video directly under Movies\          (Some.Movie.2020.mkv)
       FOLDER_PAIR : folder w/ one video                          (Some Movie (2020)\Some.Movie.2020.mkv)
       FOLDER_MULTI: folder w/ multiple videos                    (Some Movie\disc1.mkv, disc2.mkv)
       NESTED      : video deeper than one level under Movies\    (A\Avatar.mkv)
       STRAY       : non-video file with no matching video sibling
  2. Counts by classification
  3. Top "weird" cases that probably need attention:
       - folders that don't contain a Year
       - filenames with quality/codec tags that confuse parsers
       - sidecars (.srt/.nfo/.jpg) without their video
       - duplicate titles
  4. A normalized title+year extraction for each video — so you can spot
     wrong matches before any reorg.

Run as:
    python audit_movies.py "Z:\Videos\Movies"
    python audit_movies.py "Z:\Videos\Movies" --csv movies_audit.csv
    python audit_movies.py "Z:\Videos\Movies" --max-depth 3       # default 2
"""

import argparse
import csv
import os
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path

VIDEO_EXTS = {".mkv", ".mp4", ".avi", ".m4v", ".ts", ".wmv", ".mov",
              ".webm", ".mpg", ".mpeg", ".flv", ".iso"}
SIDECAR_EXTS = {".srt", ".sub", ".idx", ".ass", ".ssa", ".nfo", ".jpg",
                ".jpeg", ".png", ".tbn", ".xml", ".vtt"}

# Quality / codec / source tokens that should be stripped from extracted titles
NOISE_TOKENS = [
    r"\b(720p|1080p|2160p|480p|4k|hd|hdr|sdr|10\s?bit|8\s?bit)\b",
    r"\b(brrip|bluray|blu-ray|web-?dl|webrip|hdrip|hdtv|dvdrip|dvd|amzn|nf|hulu|cam|telesync|hdts|ts)\b",
    r"\b(x264|x265|h264|h265|hevc|xvid|divx|av1)\b",
    r"\b(aac|ac3|dts|dts-hd|truehd|atmos|ddp[0-9.]*|dd[0-9.]*)\b",
    r"\b(5\.1|7\.1|2\.0|stereo|mono)\b",
    r"\b(remastered|extended|unrated|imax|director.?s.?cut|theatrical|"
    r"open.?matte|repack|proper|internal|v\d)\b",
    # Release-group tags — dash-prefix OR end-of-string after space
    r"[-\s.](?:rarbg|yify|yts|sparks|kogi|jyk|fgt|ozlem|mgb|bone|joy|crypt|"
    r"blitzkrieg|publichd|playhd|cmrg|geckos|hushrips|mzabi|m2tv|vyndros|"
    r"etrg|handjob|mkvking|toxic\d?)\b",
    r"\[.*?\]",   # bracket-wrapped tags
    r"\{.*?\}",   # brace-wrapped tags
]

YEAR_RE = re.compile(r"\b(19\d{2}|20\d{2})\b")


def normalize_title(raw: str) -> tuple[str, str]:
    """Extract (title, year_or_empty) from a movie filename/foldername."""
    s = raw
    s = re.sub(r"\.[a-z0-9]{2,4}$", "", s, flags=re.I)   # strip extension
    year = ""
    ym = YEAR_RE.search(s)
    if ym:
        year = ym.group(1)
        s = s[:ym.start()] + s[ym.end():]
    for pat in NOISE_TOKENS:
        s = re.sub(pat, " ", s, flags=re.I)
    s = re.sub(r"[._-]", " ", s)
    s = re.sub(r"[()]", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s, year


def classify_file(video_path: Path, library_root: Path,
                  videos_per_parent: dict) -> str:
    """One of: FLAT_ROOT, FOLDER_PAIR, FOLDER_MULTI, NESTED.
    videos_per_parent: precomputed dict {parent_Path: count_of_videos}."""
    rel = video_path.relative_to(library_root)
    parts = rel.parts
    if len(parts) == 1:
        return "FLAT_ROOT"
    if len(parts) == 2:
        siblings = videos_per_parent.get(video_path.parent, 1)
        return "FOLDER_PAIR" if siblings == 1 else "FOLDER_MULTI"
    return "NESTED"


def walk_library(library_root: Path, max_depth: int):
    """Single-pass walk. Returns:
        videos:            list[Path]
        sidecars:          list[Path]
        videos_per_parent: dict[Path, int]  (# of videos in each dir)
        dir_count:         int (for progress)
    Emits a progress line every 100 directories.
    """
    videos = []
    sidecars = []
    videos_per_parent = defaultdict(int)
    dirs_seen = 0
    import time as _t
    t0 = _t.time()

    def walk(p: Path, depth: int):
        nonlocal dirs_seen
        if depth > max_depth:
            return
        dirs_seen += 1
        try:
            _t_pre = _t.time()
            entries = list(p.iterdir())
            _t_dir = _t.time() - _t_pre
        except (PermissionError, OSError) as e:
            print(f"  ! cannot read {p}: {e}", file=sys.stderr)
            return
        if _t_dir > 1.0 or len(entries) > 100:
            print(f"    [dir {dirs_seen}] {p.name!r}  "
                  f"{len(entries)} entries, {_t_dir:.1f}s", flush=True)
        elif dirs_seen % 10 == 0:
            rate = dirs_seen / max(_t.time() - t0, 0.001)
            print(f"    scanned {dirs_seen} dirs, {len(videos)} videos so far "
                  f"({rate:.1f} dirs/s)", flush=True)
        for entry in entries:
            if entry.is_dir():
                walk(entry, depth + 1)
            elif entry.is_file():
                ext = entry.suffix.lower()
                if ext in VIDEO_EXTS:
                    videos.append(entry)
                    videos_per_parent[entry.parent] += 1
                elif ext in SIDECAR_EXTS:
                    sidecars.append(entry)
    walk(library_root, 0)
    return videos, sidecars, videos_per_parent, dirs_seen


def stray_sidecars(sidecars: list, videos: list) -> list:
    """Return sidecars whose stem has no matching video in the same parent."""
    video_stems_by_parent = defaultdict(set)
    for v in videos:
        video_stems_by_parent[v.parent].add(v.stem)
    return [s for s in sidecars
            if s.stem not in video_stems_by_parent[s.parent]]


def main():
    """CLI entry point — walk the Movies library and print the classification report."""
    ap = argparse.ArgumentParser()
    ap.add_argument("path", help="Library root, e.g. Z:\\Videos\\Movies")
    ap.add_argument("--max-depth", type=int, default=2,
                    help="How deep to walk (default 2)")
    ap.add_argument("--csv", default=None,
                    help="Optional path to dump per-file detail as CSV")
    ap.add_argument("--show-all", action="store_true",
                    help="Print every file (default: just summary + samples)")
    args = ap.parse_args()

    root = Path(args.path)
    if not root.exists():
        print(f"X path does not exist: {root}", file=sys.stderr)
        return 2

    print(f"audit_movies.py")
    print(f"  Root      : {root}")
    print(f"  Max depth : {args.max_depth}")
    print()

    print("Walking files (progress shown every 100 dirs)...")
    videos, sidecars, videos_per_parent, dir_count = walk_library(
        root, args.max_depth)
    print(f"  Scanned {dir_count} directories.")
    print(f"  {len(videos)} video file(s), {len(sidecars)} sidecar file(s).\n")

    # Classify each
    by_class = defaultdict(list)
    extracted = []   # (video, title, year, class)
    for v in videos:
        klass = classify_file(v, root, videos_per_parent)
        # Title source: folder if FOLDER_PAIR/MULTI/NESTED, filename if FLAT
        source = v.stem if klass == "FLAT_ROOT" else v.parent.name
        title, year = normalize_title(source)
        by_class[klass].append(v)
        extracted.append((v, title, year, klass))

    # --- Counts -----------------------------------------------------------
    print("Classification counts:")
    for k in ("FLAT_ROOT", "FOLDER_PAIR", "FOLDER_MULTI", "NESTED"):
        print(f"  {k:<14}  {len(by_class[k]):>5}")
    total = sum(len(v) for v in by_class.values())
    print(f"  {'TOTAL':<14}  {total:>5}")

    # --- Samples per class ------------------------------------------------
    print("\nSamples per class:")
    for k in ("FLAT_ROOT", "FOLDER_PAIR", "FOLDER_MULTI", "NESTED"):
        files = by_class[k][:5]
        if not files:
            continue
        print(f"  [{k}]")
        for v in files:
            rel = v.relative_to(root)
            print(f"    {rel}")

    # --- Year-extraction failures ---------------------------------------
    no_year = [t for t in extracted if not t[2]]
    print(f"\nMovies with no year detected: {len(no_year)}")
    for v, title, _, klass in no_year[:10]:
        rel = v.relative_to(root)
        print(f"  ({klass:<12})  title={title!r:<40}  path={rel}")
    if len(no_year) > 10:
        print(f"  ... and {len(no_year) - 10} more")

    # --- Duplicate titles ------------------------------------------------
    titles = defaultdict(list)
    for v, title, year, klass in extracted:
        key = (title.lower(), year)
        titles[key].append((v, klass))
    dups = {k: vs for k, vs in titles.items() if len(vs) > 1}
    print(f"\nDuplicate titles (same title+year, multiple files): {len(dups)}")
    for (title, year), vs in list(dups.items())[:10]:
        print(f"  {title!r} ({year or '?'}):")
        for v, klass in vs:
            rel = v.relative_to(root)
            print(f"    ({klass:<12})  {rel}")
    if len(dups) > 10:
        print(f"  ... and {len(dups) - 10} more")

    # --- Stray sidecars --------------------------------------------------
    strays = stray_sidecars(sidecars, videos)
    print(f"\nStray sidecars (no matching video): {len(strays)}")
    for s in strays[:10]:
        rel = s.relative_to(root)
        print(f"  {rel}")
    if len(strays) > 10:
        print(f"  ... and {len(strays) - 10} more")

    # --- CSV dump --------------------------------------------------------
    if args.csv:
        with open(args.csv, "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(["class", "title", "year", "rel_path", "abs_path"])
            for v, title, year, klass in extracted:
                rel = v.relative_to(root)
                w.writerow([klass, title, year, str(rel), str(v)])
        print(f"\nWrote {args.csv}")

    # --- Show-all mode --------------------------------------------------
    if args.show_all:
        print("\n--- ALL FILES ---")
        for v, title, year, klass in extracted:
            rel = v.relative_to(root)
            print(f"  [{klass:<12}]  {title!r:<40}  ({year or '?'})  {rel}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
