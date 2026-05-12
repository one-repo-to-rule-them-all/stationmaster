#!/usr/bin/env python3
r"""
cleanup_docs.py - tuck non-video sidecar files into a per-folder _docs/.

The pattern: media folders accumulate PDFs, calendars, Thumbs.db, JPG covers,
schedule PNGs, etc. alongside the actual video files. They aren't garbage --
calendars and playbooks are useful -- but they clutter Explorer and bloat
file-count reports. ETV / Jellyfin already ignore them, so the only purpose
served by them being top-level is human convenience.

What this tool does:
    1. Walks one or more media roots (default: Z:\Videos\Fitness,
       Z:\Videos\Shows, Z:\Videos\Movies, "Z:\Videos\Stand Up Comedy").
    2. For each subdirectory:
        - If it contains BOTH videos AND non-video sidecars,
          create <dir>/_docs/ and move the sidecars there.
        - If it is 100% non-video (a doc-only sibling, e.g.
          "Beachbody Insanity Asylum" with only PDFs/JPGs),
          leave it alone -- it's already isolated.
          With --collapse-doc-only, merge it into the PARENT's _docs/.
    3. With --delete-junk, instead of moving, DELETE files matching the
       junk list (Thumbs.db, .DS_Store, desktop.ini). These regenerate.
    4. Skips directories already named _docs, _assets, or starting with '.'.

File classification:
    VIDEO       -> kept in place (the whole reason the folder exists)
    SIDECAR     -> kept in place (subtitles + .nfo + .sfv -- ETV/JF read them)
    DOC         -> moved into ./_docs/
    JUNK        -> moved into ./_docs/, OR deleted with --delete-junk

Usage:
    # Dry-run across all defaults
    python tools\cleanup_docs.py

    # Apply across all defaults
    python tools\cleanup_docs.py --apply

    # One root only
    python tools\cleanup_docs.py --root "Z:\Videos\Fitness" --apply

    # Also delete Thumbs.db / .DS_Store / desktop.ini
    python tools\cleanup_docs.py --apply --delete-junk

    # Also pull doc-only sibling folders into the parent's _docs/
    python tools\cleanup_docs.py --apply --collapse-doc-only

Safe by default: dry-run, never deletes (only moves) unless --delete-junk.
"""

import argparse
import os
import shutil
import sys
import time
from collections import defaultdict
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass


# --- Classification --------------------------------------------------------

VIDEO_EXTS = {
    ".mp4", ".mkv", ".avi", ".mov", ".m4v", ".wmv", ".flv",
    ".ts", ".webm", ".mpg", ".mpeg", ".mts", ".m2ts", ".vob",
    ".divx", ".3gp", ".ogv", ".rm", ".rmvb",
}

# Sidecars that ETV/Jellyfin read alongside the video -- DO NOT move these.
SIDECAR_EXTS = {
    ".srt", ".ass", ".ssa", ".vtt", ".sub", ".idx", ".smi",
    ".nfo",                          # metadata
    ".sfv", ".md5", ".sha1",         # checksums
    ".jpg-fanart", ".png-fanart",    # paranoia, real ones below
}

# Image sidecars NAMED to pair with a video (poster.jpg, fanart.jpg,
# thumb.jpg, <basename>-thumb.jpg). Anything else .jpg/.png is a DOC.
SIDECAR_IMAGE_NAMES = {
    "poster", "fanart", "banner", "thumb", "landscape",
    "logo", "clearart", "disc", "folder", "season-all-poster",
}

DOC_EXTS = {
    ".pdf", ".jpg", ".jpeg", ".png", ".gif", ".bmp", ".tiff", ".webp",
    ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx",
    ".txt", ".rtf", ".odt", ".html", ".htm",
    ".epub", ".mobi",
}

# These are always safe to delete -- they regenerate.
JUNK_NAMES = {"thumbs.db", ".ds_store", "desktop.ini"}

# Default media roots on the WD MyCloud Public share. These are a fallback;
# the real source of truth is ETV's LibraryPath table -- see
# discover_roots_from_etv() below. The script will use ETV's roots when
# the DB is reachable and fall back to this list otherwise.
DEFAULT_ROOTS = [
    r"Z:\Videos\Fitness",
    r"Z:\Videos\TV Shows",
    r"Z:\Videos\Movies",
    r"Z:\Videos\Stand Up Comedy",
]


def discover_roots_from_etv():
    """Pull media roots from ETV's LibraryPath table so we never drift from
    what ETV is actually scanning. Returns [] if the DB isn't readable."""
    import sqlite3
    db = os.environ.get("ETV_DB_PATH")
    if not db:
        db = str(Path(os.environ.get("USERPROFILE") or str(Path.home()))
                 / "AppData" / "Local" / "ersatztv" / "ersatztv.sqlite3")
    if not Path(db).exists():
        return []
    try:
        conn = sqlite3.connect(db)
        rows = conn.execute("SELECT DISTINCT Path FROM LibraryPath").fetchall()
        conn.close()
        # Only keep paths that actually exist on disk right now.
        out = []
        for (p,) in rows:
            if p and Path(p).exists():
                out.append(p)
        return out
    except Exception:
        return []


def classify(p: Path, video_basenames_in_dir: set) -> str:
    """Return one of: VIDEO, SIDECAR, JUNK, DOC, UNKNOWN."""
    name_lower = p.name.lower()
    if name_lower in JUNK_NAMES:
        return "JUNK"
    ext = p.suffix.lower()
    if ext in VIDEO_EXTS:
        return "VIDEO"
    if ext in SIDECAR_EXTS:
        return "SIDECAR"
    # Image-sidecar heuristics: poster.jpg / fanart.jpg / <basename>-thumb.jpg
    if ext in {".jpg", ".jpeg", ".png", ".webp", ".tbn"}:
        stem = p.stem.lower()
        if stem in SIDECAR_IMAGE_NAMES:
            return "SIDECAR"
        # <basename>-poster / <basename>-thumb etc, where <basename> matches
        # a video file in the same dir.
        for vbase in video_basenames_in_dir:
            if stem == vbase or stem.startswith(vbase + "-"):
                return "SIDECAR"
    if ext in DOC_EXTS:
        return "DOC"
    return "UNKNOWN"


# --- Walking & planning ---------------------------------------------------

SKIP_DIR_NAMES = {"_docs", "_assets", "_meta", ".metadata"}


def _should_skip_dir(d: Path) -> bool:
    if d.name in SKIP_DIR_NAMES:
        return True
    if d.name.startswith("."):
        return True
    return False


def plan_directory_fast(d: Path, delete_junk: bool):
    """Single os.scandir pass: classify everything + plan poster promotions
    + plan doc moves/deletes in one SMB round-trip per directory.

    Returns (promotions, moves, deletes, video_count, doc_count, junk_count).
    On error returns the empty form so the caller can move on.

    os.scandir is dramatically faster than pathlib.iterdir on SMB shares
    because DirEntry.is_file()/is_dir() use stat info already returned by
    the underlying FindFirstFile/FindNextFile call -- no extra round-trips.
    """
    try:
        with os.scandir(d) as it:
            entries = list(it)
    except (PermissionError, FileNotFoundError, OSError):
        return [], [], [], 0, 0, 0

    # Build the name set once (lowercase) so we can answer "does poster.jpg
    # exist here?" in O(1) without re-stating the filesystem.
    files_by_name = {}
    for e in entries:
        try:
            if e.is_file(follow_symlinks=False):
                files_by_name[e.name] = e
        except OSError:
            pass
    if not files_by_name:
        return [], [], [], 0, 0, 0

    names_lower = {n.lower() for n in files_by_name}

    # --- Poster-promotion plan -------------------------------------------
    promotions = []
    art_exts = (".jpg", ".jpeg", ".png", ".webp")
    # Common "cover art" stems people use that aren't the canonical
    # poster.jpg Jellyfin/ETV look for. Lowercased for case-insensitive
    # matching against names_lower.
    COVER_STEMS = ("cover", "folder", "front", "box")
    video_entries = [
        e for e in files_by_name.values()
        if Path(e.name).suffix.lower() in VIDEO_EXTS
    ]
    poster_already = any(f"poster{x}" in names_lower for x in art_exts)
    if video_entries and not poster_already:
        # Rule 1: <foldername>.<ext> -- most specific
        for ext in art_exts:
            cand_name = f"{d.name}{ext}"
            if cand_name in files_by_name:
                promotions.append(
                    (d / cand_name, d / f"poster{ext}")
                )
                break
        # Rule 2: single video, art named after it
        if not promotions and len(video_entries) == 1:
            vstem = Path(video_entries[0].name).stem
            for ext in art_exts:
                cand_name = f"{vstem}{ext}"
                if cand_name in files_by_name:
                    promotions.append(
                        (d / cand_name, d / f"poster{ext}")
                    )
                    break
        # Rule 3: common cover-art names (Cover.jpg, Folder.jpg, etc).
        # Case-insensitive: find the actual filename via names_lower then
        # look up the real-cased name in files_by_name.
        if not promotions:
            real_by_lower = {n.lower(): n for n in files_by_name}
            for stem in COVER_STEMS:
                for ext in art_exts:
                    lower_key = f"{stem}{ext}"
                    if lower_key in real_by_lower:
                        real_name = real_by_lower[lower_key]
                        promotions.append(
                            (d / real_name, d / f"poster{ext}")
                        )
                        break
                if promotions:
                    break

    promotion_src_names = {p[0].name for p in promotions}

    # --- Classification + move/delete plan --------------------------------
    # If we're promoting <X>.jpg -> poster.jpg, treat the future poster.jpg
    # as already present so we don't accidentally move it.
    video_basenames = {
        Path(n).stem.lower() for n in files_by_name
        if Path(n).suffix.lower() in VIDEO_EXTS
    }

    moves, deletes = [], []
    video_count = doc_count = junk_count = 0

    for name, entry in files_by_name.items():
        # Skip files that are being renamed by the poster promotion step.
        if name in promotion_src_names:
            video_count_dummy = 0  # they're SIDECAR-equivalent post-rename
            continue
        path = d / name
        kind = classify(path, video_basenames)
        if kind == "VIDEO":
            video_count += 1
        elif kind == "JUNK":
            junk_count += 1
            if delete_junk:
                deletes.append(path)
            else:
                moves.append((path, d / "_docs" / name))
        elif kind == "DOC":
            doc_count += 1
            moves.append((path, d / "_docs" / name))
        # SIDECAR / UNKNOWN -> leave in place

    return promotions, moves, deletes, video_count, doc_count, junk_count


def walk_roots(roots):
    """Yield every subdirectory under each root, depth-first."""
    for root in roots:
        rp = Path(root)
        if not rp.exists():
            print(f"  WARN: root does not exist, skipping: {root}")
            continue
        for dirpath, dirnames, _filenames in os.walk(rp):
            # Prune skip-dirs in-place so os.walk doesn't descend.
            dirnames[:] = [
                dn for dn in dirnames
                if not _should_skip_dir(Path(dirpath) / dn)
            ]
            d = Path(dirpath)
            if d == rp:
                # Don't process the media root itself, only its subdirs.
                # Actually -- DO process the root: e.g. someone puts a
                # README.pdf right at Z:\Videos\Fitness. Yield it too.
                yield d
                continue
            yield d


# --- Doc-only directory collapse ------------------------------------------

def find_doc_only_dirs(roots):
    """Return list of doc-only directories (non-empty, 0 videos)."""
    result = []
    for root in roots:
        rp = Path(root)
        if not rp.exists():
            continue
        for d in rp.iterdir():
            if not d.is_dir() or _should_skip_dir(d):
                continue
            has_video = False
            doc_files = []
            for sub_dirpath, sub_dirs, sub_files in os.walk(d):
                sub_dirs[:] = [
                    sd for sd in sub_dirs
                    if not _should_skip_dir(Path(sub_dirpath) / sd)
                ]
                for fn in sub_files:
                    ext = Path(fn).suffix.lower()
                    if ext in VIDEO_EXTS:
                        has_video = True
                        break
                    doc_files.append(Path(sub_dirpath) / fn)
                if has_video:
                    break
            if not has_video and doc_files:
                result.append((d, doc_files))
    return result


# --- Main ------------------------------------------------------------------

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument(
        "--root", action="append",
        help="Media root to clean (repeatable). Default: Fitness, Shows, "
             "Movies, Stand Up Comedy under Z:\\Videos.",
    )
    ap.add_argument("--apply", action="store_true",
                    help="Commit changes. Without this, dry-run only.")
    ap.add_argument("--delete-junk", action="store_true",
                    help="DELETE Thumbs.db/.DS_Store/desktop.ini instead of "
                         "moving them to _docs/.")
    ap.add_argument("--collapse-doc-only", action="store_true",
                    help="For directories that are 100%% non-video, move "
                         "their contents into the PARENT's _docs/<dirname>/ "
                         "and remove the original directory.")
    args = ap.parse_args()

    if args.root:
        roots = args.root
        roots_source = "command line"
    else:
        etv_roots = discover_roots_from_etv()
        if etv_roots:
            roots = etv_roots
            roots_source = "ETV LibraryPath table"
        else:
            roots = DEFAULT_ROOTS
            roots_source = "hardcoded defaults"
    print(f"cleanup_docs.py  -- {'APPLY' if args.apply else 'DRY-RUN'}")
    print(f"  delete-junk        : {args.delete_junk}")
    print(f"  collapse-doc-only  : {args.collapse_doc_only}")
    print(f"  roots ({roots_source}):")
    for r in roots:
        print(f"    {r}")
    print()

    # --- Pass 1: mixed-folder cleanup ---------------------------------------
    print("=" * 70)
    print("Pass 1: per-folder sidecar cleanup (mixed-content directories)")
    print("=" * 70)

    total_moves = 0
    total_deletes = 0
    total_promotions = 0
    dirs_touched = 0
    dirs_seen = 0
    progress_every = 100
    t0 = time.time()

    # Inline tracking of doc-only top-level subdirs so we don't have to do a
    # second full walk for Pass 2. Map: top_level_dir -> [doc_files]
    # We only count a dir as "doc-only" if NONE of its descendants had any
    # video. We accumulate doc files we've seen under it during the walk.
    doc_only_candidates = {}   # Path -> bool (has_video so far)
    doc_only_files = {}        # Path -> list of doc Path

    def _top_level_parent(d_path, roots_paths):
        """Return the top-level subdir of one of the roots, or None."""
        for r in roots_paths:
            try:
                rel = d_path.relative_to(r)
            except ValueError:
                continue
            parts = rel.parts
            if not parts:
                return None  # the root itself
            return r / parts[0]
        return None

    roots_paths = [Path(r) for r in roots]

    for d in walk_roots(roots):
        dirs_seen += 1
        promotions, moves, deletes, v, doc, junk = plan_directory_fast(
            d, args.delete_junk
        )

        # Track doc-only top-level dirs.
        if args.collapse_doc_only:
            top = _top_level_parent(d, roots_paths)
            if top is not None:
                if v > 0:
                    doc_only_candidates[top] = True   # has video -> not doc-only
                else:
                    doc_only_candidates.setdefault(top, False)
                    # Add this dir's docs (anything moveable + any sidecars
                    # that are actually doc-shaped). Use the moves list which
                    # already excludes videos/true sidecars.
                    doc_only_files.setdefault(top, []).extend(
                        src for src, _ in moves
                    )
                    doc_only_files[top].extend(deletes)

        if dirs_seen % progress_every == 0:
            elapsed = time.time() - t0
            rate = dirs_seen / elapsed if elapsed else 0
            print(f"  ... scanned {dirs_seen} dirs "
                  f"({rate:.1f}/s, touched {dirs_touched})", flush=True)

        if not moves and not deletes and not promotions:
            continue
        if v == 0 and not promotions:
            # Doc-only dir -- handled in Pass 2 with --collapse-doc-only.
            continue
        dirs_touched += 1
        rel = str(d)
        print(f"\n  [{v} video / {doc} doc / {junk} junk"
              f"{' / ' + str(len(promotions)) + ' poster' if promotions else ''}"
              f"]  {rel}")
        for src, dst in promotions:
            print(f"     P*  {src.name}  ->  {dst.name}")
        for src, dst in moves:
            print(f"     MV  {src.name}  ->  _docs/{dst.name}")
        for f in deletes:
            print(f"     RM  {f.name}")
        if args.apply:
            # Poster promotions first so the destination paths are in place
            # before any sidecar-aware logic runs against them.
            for src, dst in promotions:
                try:
                    if dst.exists():
                        # Defensive -- plan already bailed if poster.*
                        # existed, but a race could still slip through.
                        print(f"     ! poster target exists, skipping: {dst.name}")
                        continue
                    shutil.move(str(src), str(dst))
                    total_promotions += 1
                except Exception as e:
                    print(f"     ! poster promote failed for {src.name}: {e}")
            if moves:
                (d / "_docs").mkdir(exist_ok=True)
            for src, dst in moves:
                try:
                    if dst.exists():
                        # Don't overwrite -- rename with suffix.
                        n = 1
                        while True:
                            alt = dst.with_name(
                                f"{dst.stem}__dup{n}{dst.suffix}"
                            )
                            if not alt.exists():
                                dst = alt
                                break
                            n += 1
                    shutil.move(str(src), str(dst))
                    total_moves += 1
                except Exception as e:
                    print(f"     ! move failed for {src.name}: {e}")
            for f in deletes:
                try:
                    f.unlink()
                    total_deletes += 1
                except Exception as e:
                    print(f"     ! delete failed for {f.name}: {e}")
        else:
            total_moves += len(moves)
            total_deletes += len(deletes)
            total_promotions += len(promotions)

    print(f"\n  Scanned        : {dirs_seen} directories")
    print(f"  Touched        : {dirs_touched} directories")
    print(f"  Posters promoted: {total_promotions}")
    print(f"  Files moved    : {total_moves}")
    print(f"  Files deleted  : {total_deletes}")

    # --- Pass 2: doc-only directory collapse --------------------------------
    if args.collapse_doc_only:
        print()
        print("=" * 70)
        print("Pass 2: doc-only sibling directory collapse")
        print("=" * 70)
        # Use the inline-tracked data from Pass 1 -- no second SMB walk.
        doc_only = [
            (top, doc_only_files.get(top, []))
            for top, has_video in doc_only_candidates.items()
            if not has_video and doc_only_files.get(top)
        ]
        doc_only.sort(key=lambda t: str(t[0]).lower())
        if not doc_only:
            print("  none found.")
        for d, files in doc_only:
            parent = d.parent
            dest_root = parent / "_docs" / d.name
            print(f"\n  [{len(files)} files]  {d}")
            print(f"     -> {dest_root}")
            for f in files[:5]:
                print(f"        {f.name}")
            if len(files) > 5:
                print(f"        ... and {len(files) - 5} more")
            if args.apply:
                try:
                    dest_root.mkdir(parents=True, exist_ok=True)
                    for f in files:
                        rel = f.relative_to(d)
                        target = dest_root / rel
                        target.parent.mkdir(parents=True, exist_ok=True)
                        if target.exists():
                            n = 1
                            while True:
                                alt = target.with_name(
                                    f"{target.stem}__dup{n}{target.suffix}"
                                )
                                if not alt.exists():
                                    target = alt
                                    break
                                n += 1
                        shutil.move(str(f), str(target))
                    # Try to clean the now-empty original tree.
                    for dirpath, _, _ in os.walk(d, topdown=False):
                        try:
                            os.rmdir(dirpath)
                        except OSError:
                            pass  # not empty -- leave it
                    print(f"     OK collapsed.")
                except Exception as e:
                    print(f"     ! collapse failed: {e}")

    print()
    if not args.apply:
        print("DRY-RUN complete. Re-run with --apply to commit.")
    else:
        print("Done.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
