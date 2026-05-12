#!/usr/bin/env python3
r"""
reorg_movies.py — reorganize a Movies library into bin + folder-per-movie.

Target layout, given category bins like Adult\ and kids\:

    Z:\Videos\Movies\
        Adult\
            Big Daddy (1999)\
                Big Daddy.mp4
            The Matrix (1999)\
                The.Matrix.1999.1080p.BrRip.x264.YIFY.mp4
            Fast and Furious (2001)\
                The Fast and The Furious.mp4
            2 Fast 2 Furious (2003)\
                2 Fast 2 Furious.mp4
            ...
        kids\
            Toy Story (1995)\
                Toy.Story.1995.1080p.BRrip.x264.YIFY.mp4
            ...

What the script does:

  1. Walks the library under the bins you specify (default: auto-detect any
     depth-1 directory that contains >= 20 videos under it).
  2. For each video, extracts a clean Title + Year from filename or its
     containing folder, then plans a move to <bin>/<Title (Year)>/<file>.
  3. Detects "Complete Collection" / multi-movie bundles (a single folder
     with 2+ distinct movie titles) and EXPLODES them — each child video
     goes into its own movie folder.
  4. Deletes orphan ad-sidecar files like [www.YTS.MX.jpg] and any
     non-video sidecar in a folder where the corresponding video has gone
     missing.
  5. Cleans up empty bundle/source folders after moves.
  6. Dry-runs by default — re-run with --apply to commit.

Usage:
    python tools\reorg_movies.py "Z:\Videos\Movies"
    python tools\reorg_movies.py "Z:\Videos\Movies" --apply
    python tools\reorg_movies.py "Z:\Videos\Movies" --bins Adult,kids --apply
    python tools\reorg_movies.py "Z:\Videos\Movies" --no-delete-orphans

Caveats / what this script will NOT do:
  - Will not rename the video file itself — only its containing folder.
    The filename can be ugly (full release tag etc.); ETV's parser is
    happy as long as the folder is clean.
  - Will not move videos OUT of their bin. Adult\ stays Adult\.
  - Will not try to fetch metadata or contact TMDB.
"""

import argparse
import os
import re
import shutil
import sys
import time
from collections import defaultdict
from pathlib import Path

VIDEO_EXTS = {".mkv", ".mp4", ".avi", ".m4v", ".ts", ".wmv", ".mov",
              ".webm", ".mpg", ".mpeg", ".flv", ".iso"}
SIDECAR_EXTS = {".srt", ".sub", ".idx", ".ass", ".ssa", ".nfo", ".jpg",
                ".jpeg", ".png", ".tbn", ".xml", ".vtt"}

NOISE_TOKENS = [
    r"\b(720p|1080p|2160p|480p|4k|hd|hdr|sdr|10\s?bit|8\s?bit)\b",
    r"\b(brrip|bluray|blu-ray|web-?dl|webrip|hdrip|hdtv|dvdrip|dvd|amzn|nf|hulu|cam|telesync|hdts|ts)\b",
    r"\b(x264|x265|h264|h265|hevc|xvid|divx|av1)\b",
    r"\bh[\s.]?\d{3}\b",                   # h.264 / h 264
    r"\b\d{2,4}\s?mb\b",                   # file-size tags: 999MB, 800MB
    r"\b\d{2,4}\s?gb\b",
    r"\b(hq|hr|lq|sd|ld)\b",                 # quality grades
    r"\baac\d*(?:[.\s]?\d+)?\b",
    r"\bac3\b",
    r"\bdts(?:-?hd)?\b",
    r"\btruehd\b",
    r"\batmos\b",
    r"\bddp?\d*(?:[.\s]?\d+)?\b",
    r"\b(?:5|7|2)[.\s]?[01]\b",
    r"\b(stereo|mono)\b",
    r"\b(remastered|extended|unrated|imax|director.?s.?cut|theatrical|"
    r"open.?matte|repack|proper|internal|v\d)\b",
    r"[-\s.](?:rarbg|yify|yts|sparks|kogi|jyk|fgt|ozlem|mgb|bone|joy|crypt|"
    r"blitzkrieg|publichd|playhd|cmrg|geckos|hushrips|mzabi|m2tv|vyndros|"
    r"etrg|handjob|mkvking|toxic\d?|anon|anoxmous|bokutox|deceit|gaz|"
    r"badass|edge2020|cinefile|reveille|esir|lama|nezu|psa|x0r|stuttershit"
    r"|sunscreen|fuckads|sampa|sleshing|s-less|mitke|kbh|qcf|qrips|c1nem4|"
    r"eve|evo|ebx|galaxyrg|galaxyrg265|rbg|amzn|ettv|fgt|nezu|tigole|joy|"
    r"hdclub|deflate|silence|d3g|nogrp|cmrg|axxo|fum|trial|yg|qrips|spark|"
    r"obit\d*|anoxmous_?|thumperdc|revolution|sujaidr|pimprg|mircrew|"
    r"shaanig|qrips|reveille|cinephiles|reaktor)\b",
    r"\[.*?\]",
    r"\{.*?\}",
    r"【.*?】",          # JP-style brackets
    r"「.*?」",          # KR/JP-style brackets
    r"〔.*?〕",
]

YEAR_RE = re.compile(r"\b(19\d{2}|20\d{2})\b")

# Names that look like collection bundles (lowercase substring match)
BUNDLE_HINTS = (
    "complete collection", "complete movie collection", "complete saga",
    "anthology", "box set", "boxset", "trilogy box", "complete series",
    "the complete", "all the movies", "all movies",
)

# Patterns for orphan/ad sidecars that should be deleted outright
ORPHAN_DELETE_PATTERNS = [
    re.compile(r"^\[?www\..*?\.(com|mx|am|ag|lt)\]?\..*$", re.I),
    re.compile(r"^rarbg.*\.txt$", re.I),
    re.compile(r"^\.padding_file$", re.I),
]


def normalize_title(raw: str) -> tuple[str, str]:
    """Returns (title, year_or_empty) — strips noise tokens."""
    s = re.sub(r"\.[a-z0-9]{2,4}$", "", raw, flags=re.I)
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
    # Title-case if it's mostly lowercase or mostly UPPER
    if s and (s == s.lower() or s == s.upper()):
        s = " ".join(w.capitalize() for w in s.split())
    return s, year


def sanitize_folder_name(name: str) -> str:
    """Strip characters that Windows / SMB don't like in folder names."""
    name = re.sub(r'[<>:"/\\|?*]', "", name)
    name = name.strip(" .")
    return name or "Untitled"


def walk_library(root: Path, max_depth: int):
    """Single-pass walk. Returns (videos, sidecars, videos_per_parent, dirs)."""
    videos, sidecars = [], []
    videos_per_parent = defaultdict(int)
    dirs_seen = 0
    t0 = time.time()

    def walk(p: Path, depth: int):
        nonlocal dirs_seen
        if depth > max_depth:
            return
        dirs_seen += 1
        try:
            _t_pre = time.time()
            entries = list(p.iterdir())
            _t_dir = time.time() - _t_pre
        except (PermissionError, OSError) as e:
            print(f"  ! cannot read {p}: {e}", file=sys.stderr)
            return
        # Print on every "slow" dir (>1s to enumerate or >100 entries),
        # plus periodic ticks every 10 dirs as a fallback heartbeat.
        if _t_dir > 1.0 or len(entries) > 100:
            print(f"    [dir {dirs_seen}] {p.name!r}  "
                  f"{len(entries)} entries, {_t_dir:.1f}s", flush=True)
        elif dirs_seen % 10 == 0:
            rate = dirs_seen / max(time.time() - t0, 0.001)
            print(f"    scanned {dirs_seen} dirs, {len(videos)} videos "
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

    walk(root, 0)
    return videos, sidecars, videos_per_parent, dirs_seen


def detect_bins(root: Path, videos_per_parent: dict, min_videos: int = 20):
    """Auto-detect category bins: depth-1 subdirs with >= min_videos descendants."""
    bin_counts = defaultdict(int)
    for parent, n in videos_per_parent.items():
        try:
            rel = parent.relative_to(root)
        except ValueError:
            continue
        if not rel.parts:
            continue
        bin_counts[rel.parts[0]] += n
    return sorted([b for b, n in bin_counts.items() if n >= min_videos])


def is_collection_bundle(folder: Path, video_count: int) -> bool:
    """True if this folder is a multi-movie bundle that should be exploded."""
    # Normalize folder name first — bundle indicators often have dots/dashes
    # between words: "Fast.and.Furious.The.Complete.Collection.2001.2011"
    name_norm = re.sub(r"[._-]+", " ", folder.name.lower())
    if any(h in name_norm for h in BUNDLE_HINTS):
        return True
    if video_count < 2:
        return False
    # 2+ videos in folder with 2+ distinct normalized titles = bundle
    titles = set()
    try:
        for entry in folder.iterdir():
            if entry.is_file() and entry.suffix.lower() in VIDEO_EXTS:
                t, _ = normalize_title(entry.name)
                if t:
                    titles.add(t.lower())
    except Exception:
        return False
    return len(titles) >= 2


def plan_video_target(video: Path, root: Path, bins: set,
                     videos_per_parent: dict) -> tuple:
    """
    Determine (target_folder_name, source_for_title) for a video.

    Returns (bin_name | None, folder_name, original_filename).
    bin_name=None means video is outside any known bin — left alone.
    """
    try:
        rel = video.relative_to(root)
    except ValueError:
        return None, None, None
    parts = rel.parts

    bin_name = parts[0] if parts and parts[0] in bins else None
    if bin_name is None:
        return None, None, None

    parent = video.parent
    sibling_count = videos_per_parent.get(parent, 1)

    # Case A: directly under the bin — Adult\Movie.mkv
    if len(parts) == 2:
        title, year = normalize_title(video.name)

    # Case B: deeper — Adult\<folder>\Movie.mkv (or deeper)
    else:
        bundle = is_collection_bundle(parent, sibling_count)
        if bundle:
            # Use the filename as the title source for each child
            title, year = normalize_title(video.name)
        else:
            # Use the immediate parent folder name as the title source
            title, year = normalize_title(parent.name)
            # If folder gave no year, try to harvest from filename
            if not year:
                _, file_year = normalize_title(video.name)
                year = file_year

    if not title:
        title = video.stem
    folder_name = f"{title} ({year})" if year else title
    folder_name = sanitize_folder_name(folder_name)
    return bin_name, folder_name, video.name


def is_orphan_sidecar(name: str) -> bool:
    """Match files that should be deleted on sight (no matching video)."""
    return any(p.match(name) for p in ORPHAN_DELETE_PATTERNS)


def stray_sidecars(sidecars: list, videos: list) -> list:
    """Return sidecars whose stem has no matching video in the same parent."""
    by_parent = defaultdict(set)
    for v in videos:
        by_parent[v.parent].add(v.stem)
    return [s for s in sidecars if s.stem not in by_parent[s.parent]]


def main():
    """CLI entry point — walk library, plan moves to bin+folder-per-movie, optionally apply."""
    ap = argparse.ArgumentParser(
        description="Reorganize Movies library to bin + folder-per-movie")
    ap.add_argument("path", help="Movies library root, e.g. Z:\\Videos\\Movies")
    ap.add_argument("--apply", action="store_true",
                    help="Actually move/delete (default: dry run)")
    ap.add_argument("--bins", default=None,
                    help="Comma-separated bin names (default: auto-detect)")
    ap.add_argument("--max-depth", type=int, default=4,
                    help="Walk depth (default 4 — bin/bundle/movie/file)")
    ap.add_argument("--no-delete-orphans", action="store_true",
                    help="Don't delete orphan/ad sidecars")
    ap.add_argument("--no-bundle-explode", action="store_true",
                    help="Skip exploding Complete Collection bundles")
    args = ap.parse_args()

    root = Path(args.path)
    if not root.exists():
        print(f"X path does not exist: {root}", file=sys.stderr)
        return 2

    print(f"reorg_movies.py")
    print(f"  Root  : {root}")
    print(f"  Mode  : {'APPLY' if args.apply else 'dry-run'}")
    print()

    print("Walking library...", flush=True)
    _walk_t0 = time.time()
    videos, sidecars, videos_per_parent, dir_count = walk_library(
        root, args.max_depth)
    _walk_elapsed = time.time() - _walk_t0
    print(f"  Scanned {dir_count} dirs, {len(videos)} videos, "
          f"{len(sidecars)} sidecars in {_walk_elapsed:.1f}s.\n",
          flush=True)

    if args.bins:
        bins = set(b.strip() for b in args.bins.split(",") if b.strip())
    else:
        bins = set(detect_bins(root, videos_per_parent))
        print(f"Auto-detected bins: {sorted(bins) or '<none>'}\n")

    if not bins:
        print(f"X No bins detected. Pass --bins explicitly if your library "
              f"has no category split.")
        return 2

    # --- Plan moves --------------------------------------------------------
    print("Planning moves...", flush=True)
    moves = []        # (src, dst)
    untouched = 0
    skipped_outside = 0
    _plan_t0 = time.time()
    _total = len(videos)
    for i, v in enumerate(videos, 1):
        bin_name, folder, fname = plan_video_target(
            v, root, bins, videos_per_parent)
        if bin_name is None:
            skipped_outside += 1
        else:
            dst = root / bin_name / folder / fname
            if dst == v:
                untouched += 1
            else:
                moves.append((v, dst))
        if i % 100 == 0 or i == _total:
            rate = i / max(time.time() - _plan_t0, 0.001)
            print(f"    planned {i}/{_total}  ({rate:.0f} videos/s)",
                  flush=True)

    # --- Plan sidecar handling --------------------------------------------
    strays = stray_sidecars(sidecars, videos)
    to_delete = []
    to_leave = []
    for s in strays:
        if is_orphan_sidecar(s.name) or not args.no_delete_orphans:
            to_delete.append(s)
        else:
            to_leave.append(s)

    # Legitimate sidecars (paired with a video) — follow that video's move
    paired = []
    video_path_to_dst = {v: d for v, d in moves}
    by_parent_videos = defaultdict(list)
    for v in videos:
        by_parent_videos[v.parent].append(v)
    for s in sidecars:
        if s in strays:
            continue
        # Match stem prefix or exact
        for v in by_parent_videos.get(s.parent, []):
            if v.stem == s.stem or s.stem.startswith(v.stem):
                dst_v = video_path_to_dst.get(v)
                if dst_v:
                    paired.append((s, dst_v.parent / s.name))
                break

    # --- Print plan summary -----------------------------------------------
    print(f"Plan:")
    print(f"  videos to move           : {len(moves)}")
    print(f"  videos already in place  : {untouched}")
    print(f"  videos outside known bins: {skipped_outside}")
    print(f"  sidecars to move with vid: {len(paired)}")
    print(f"  orphan sidecars to delete: {len(to_delete)}")
    print(f"  orphan sidecars to keep  : {len(to_leave)}")

    print(f"\nSample moves (first 10):")
    for src, dst in moves[:10]:
        rel_src = src.relative_to(root)
        rel_dst = dst.relative_to(root)
        print(f"  {rel_src}")
        print(f"      ->  {rel_dst}")

    if to_delete:
        print(f"\nSample orphan deletes (first 10):")
        for s in to_delete[:10]:
            print(f"  {s.relative_to(root)}")

    if not args.apply:
        print(f"\nDRY RUN — no changes made. Re-run with --apply to commit.")
        return 0

    # --- Apply ---------------------------------------------------------
    print(f"\nApplying...")
    t0 = time.time()
    moved = 0
    failed = 0
    created_dirs = set()
    PROGRESS_EVERY = 25
    total = len(moves)

    for i, (src, dst) in enumerate(moves, 1):
        try:
            if dst.parent not in created_dirs:
                dst.parent.mkdir(parents=True, exist_ok=True)
                created_dirs.add(dst.parent)
            if dst.exists():
                print(f"    ! dst exists, skipping: {dst.relative_to(root)}")
                continue
            os.rename(src, dst)
            moved += 1
        except Exception as e:
            failed += 1
            print(f"    X {src.name} -> {dst}: {e}")
        if i % PROGRESS_EVERY == 0 or i == total:
            rate = i / max(time.time() - t0, 0.001)
            eta = (total - i) / max(rate, 0.001)
            print(f"    [{i:>4}/{total}]  {rate:>5.1f} files/s  "
                  f"eta {eta:>5.0f}s", flush=True)

    # Move paired sidecars
    sidecar_moved = 0
    for src, dst in paired:
        try:
            dst.parent.mkdir(parents=True, exist_ok=True)
            if not dst.exists() and src.exists():
                os.rename(src, dst)
                sidecar_moved += 1
        except Exception as e:
            print(f"    ! sidecar {src.name}: {e}")

    # Delete orphan sidecars
    deleted = 0
    for s in to_delete:
        try:
            s.unlink()
            deleted += 1
        except Exception as e:
            print(f"    ! could not delete {s}: {e}")

    # Clean up empty source folders
    empties = 0
    seen_parents = set()
    for src, _ in moves:
        p = src.parent
        if p in seen_parents:
            continue
        seen_parents.add(p)
        try:
            if p != root and p.exists() and not any(p.iterdir()):
                p.rmdir()
                empties += 1
        except Exception:
            pass

    elapsed = time.time() - t0
    print(f"\nDone in {elapsed:.1f}s")
    print(f"  videos moved           : {moved}")
    print(f"  videos failed          : {failed}")
    print(f"  sidecars moved with vid: {sidecar_moved}")
    print(f"  orphan sidecars deleted: {deleted}")
    print(f"  empty folders removed  : {empties}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
