#!/usr/bin/env python3
r"""
reorg_standup.py — sort the Stand Up Comedy library into per-comedian folders.

Stand-up filenames usually take one of two forms:
  "Dave Chappelle - The Closer (2021).mkv"
  "Dave.Chappelle.The.Closer.2021.1080p.WEBRip.mkv"

In either form the comedian's name comes first. This script:
  1. Tries a curated list of known comedians first (case-insensitive
     substring match against the filename). High confidence.
  2. Falls back to "extract the first 2-3 words before any year /
     quality tag" and uses that as the comedian name. Lower confidence
     but works for most files.
  3. Moves files into: <library>/<Comedian>/<original filename>.

Files that can't be classified at all are left in place (or moved to
"Uncertain\" with --bin-unmatched).

Usage:
    python tools\reorg_standup.py "Z:\Videos\Stand Up Comedy"
    python tools\reorg_standup.py "Z:\Videos\Stand Up Comedy" --apply
"""

import argparse
import os
import re
import sys
import time
from collections import defaultdict
from pathlib import Path

VIDEO_EXTS = {".mkv", ".mp4", ".avi", ".m4v", ".ts", ".wmv", ".mov",
              ".webm"}

# Curated list of comedians (canonical Title Case + lowercase aliases).
# Add to this as you encounter more in your library. Order doesn't matter —
# longest match wins so "Sebastian Maniscalco" beats "Sebastian".
COMEDIAN_NAMES = sorted([
    "Dave Chappelle", "Chris Rock", "Kevin Hart", "Bill Burr",
    "Jim Gaffigan", "John Mulaney", "Ricky Gervais", "Jerry Seinfeld",
    "Trevor Noah", "Hasan Minhaj", "Ali Wong", "Amy Schumer",
    "Sebastian Maniscalco", "Tom Segura", "Bert Kreischer",
    "Joe Rogan", "Theo Von", "Andrew Schulz",
    "Anthony Jeselnik", "Hannibal Buress", "Patton Oswalt",
    "Aziz Ansari", "Louis CK", "Louis C.K.", "Mike Birbiglia",
    "Daniel Tosh", "Anjelah Johnson", "Gabriel Iglesias",
    "George Lopez", "Russell Peters", "Aries Spears",
    "Eddie Murphy", "Eddie Griffin", "Martin Lawrence",
    "Dane Cook", "Bo Burnham", "Pete Davidson",
    "Nate Bargatze", "Iliza Shlesinger", "Sarah Silverman",
    "Marc Maron", "Doug Stanhope", "Hannah Gadsby",
    "Mitch Hedberg", "Tig Notaro", "Bill Maher",
    "Demetri Martin", "Larry The Cable Guy", "Larry the Cable Guy",
    "Ron White", "Jeff Foxworthy", "Bill Engvall",
    "Adam Sandler", "Jim Jefferies", "Dan Cummins",
    "Bill Hicks", "George Carlin", "Robin Williams",
    "Eddie Izzard", "Tom Papa", "Whitney Cummings",
    "Wanda Sykes", "Tiffany Haddish", "Mike Epps",
    "Bobcat Goldthwait", "Steven Wright", "Norm Macdonald",
    "Norm MacDonald", "Demetri Martin", "Maria Bamford",
    "Greg Fitzsimmons", "Doug Loves Movies",
    "DL Hughley", "D.L. Hughley", "Steve Harvey",
    "Cedric the Entertainer", "Bernie Mac", "Katt Williams",
    "Earthquake", "Sommore", "Mike Yard",
    "Ari Shaffir", "Bobby Lee", "Andrew Dice Clay",
    "Sam Kinison", "Rodney Dangerfield", "Andy Kaufman",
    "Lenny Bruce", "Richard Pryor", "Redd Foxx",
    "Roy Wood Jr", "Roy Wood Jr.", "Chappelle's Show",
], key=len, reverse=True)  # longest first so multi-word names win


# Tokens we want to strip when extracting a comedian via fallback heuristic
NOISE_RE = re.compile(
    r"\b(720p|1080p|2160p|hd|hdr|bluray|webrip|web-?dl|hdrip|dvdrip|"
    r"x264|x265|h264|h265|hevc|aac|ac3|dts|truehd|atmos|"
    r"5\.?1|7\.?1|2\.?0|remastered|extended|unrated|"
    r"\[.*?\]|\{.*?\}|\(.*?\))\b",
    re.IGNORECASE,
)
YEAR_RE = re.compile(r"\b(19|20)\d{2}\b")


def _norm(s: str) -> str:
    """Lowercase + replace separators with single spaces."""
    s = s.lower()
    s = re.sub(r"[._\-]+", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def classify_curated(filename: str) -> str | None:
    """Try the curated list — return canonical comedian name if filename
    contains it (case-insensitive whole-word at start of filename)."""
    name_l = _norm(re.sub(r"\.[a-z0-9]{2,4}$", "", filename))
    for comedian in COMEDIAN_NAMES:
        c_norm = _norm(comedian)
        # Require the comedian name to appear at the START of the filename
        # — otherwise random text matches would route files into wrong bins
        if name_l.startswith(c_norm + " ") or name_l == c_norm:
            return comedian
    return None


def classify_heuristic(filename: str) -> str | None:
    """Fallback: extract the first 2-3 words from the filename (stripped of
    noise tags + year) and use that as the comedian name."""
    base = re.sub(r"\.[a-z0-9]{2,4}$", "", filename)
    s = base
    # Cut at year
    ym = YEAR_RE.search(s)
    if ym:
        s = s[:ym.start()]
    # Strip noise
    s = NOISE_RE.sub(" ", s)
    s = re.sub(r"[._\-]+", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    # First word(s) — keep 2 words if available, else 1
    words = s.split()
    if not words:
        return None
    # Drop trailing "-" or ":" residue
    candidate = " ".join(words[:2]).strip(" -:")
    if len(candidate) < 3:
        return None
    return candidate.title()


def walk_videos(root: Path, max_depth: int = 6):
    """Yield every video Path under root, recursing fully up to max_depth.

    Stand-up libraries often have nested folders ("Stand Up Comedy/Netflix
    Specials/<comedian>/...") so a shallow walk misses files."""
    if not root.exists():
        return
    import time as _t

    def _walk(p: Path, depth: int):
        if depth > max_depth:
            return
        try:
            t0 = _t.time()
            entries = list(p.iterdir())
            dt = _t.time() - t0
        except (PermissionError, OSError) as e:
            print(f"  ! cannot read {p}: {e}", file=sys.stderr)
            return
        if dt > 1.0 or len(entries) >= 30:
            try:
                rel = p.relative_to(root)
            except ValueError:
                rel = p
            print(f"    [dir] {rel!s}/  ({len(entries)} entries, {dt:.1f}s)",
                  flush=True)
        for entry in entries:
            if entry.is_dir():
                yield from _walk(entry, depth + 1)
            elif entry.is_file() and entry.suffix.lower() in VIDEO_EXTS:
                yield entry

    yield from _walk(root, 0)


def main() -> int:
    """CLI entry — classify and move stand-up files into per-comedian folders."""
    ap = argparse.ArgumentParser()
    ap.add_argument("path", help="Stand Up library root, e.g. Z:\\Videos\\Stand Up Comedy")
    ap.add_argument("--apply", action="store_true",
                    help="Actually move files (default: dry run)")
    ap.add_argument("--bin-unmatched", action="store_true",
                    help="Move unclassified files into <root>/Uncertain/")
    ap.add_argument("--no-heuristic", action="store_true",
                    help="Skip heuristic fallback (only curated list)")
    args = ap.parse_args()

    root = Path(args.path)
    if not root.exists():
        print(f"X path not found: {root}"); return 2

    print(f"reorg_standup.py")
    print(f"  Root  : {root}")
    print(f"  Mode  : {'APPLY' if args.apply else 'dry-run'}")
    print()

    print("Scanning files...")
    t0 = time.time()
    plan_by_comedian = defaultdict(list)
    unmatched = []
    already_in_place = 0

    for src in walk_videos(root):
        comedian = classify_curated(src.name)
        if comedian is None and not args.no_heuristic:
            comedian = classify_heuristic(src.name)
        if comedian is None:
            unmatched.append(src)
            continue
        dst_dir = root / comedian
        dst = dst_dir / src.name
        if dst == src:
            already_in_place += 1
            continue
        plan_by_comedian[comedian].append((src, dst))

    elapsed = time.time() - t0
    total_planned = sum(len(v) for v in plan_by_comedian.values())
    print(f"  scanned in {elapsed:.1f}s, "
          f"{total_planned} file(s) to move, "
          f"{already_in_place} already in place, "
          f"{len(unmatched)} unclassified\n")

    # Print by comedian
    for comedian in sorted(plan_by_comedian):
        moves = plan_by_comedian[comedian]
        print(f"  [{comedian}]  {len(moves)} file(s)")
        for src, _ in moves[:3]:
            print(f"     {src.name}")
        if len(moves) > 3:
            print(f"     ... and {len(moves) - 3} more")
        print()

    if unmatched:
        print(f"  [Unclassified]  {len(unmatched)} file(s) "
              f"{'-> Uncertain/' if args.bin_unmatched else '(left in place)'}")
        for u in unmatched[:8]:
            print(f"     {u.name}")
        if len(unmatched) > 8:
            print(f"     ... and {len(unmatched) - 8} more")
        print()

    if not args.apply:
        print(f"DRY RUN -- re-run with --apply to commit.")
        return 0

    # Apply
    print(f"Applying moves...")
    t0 = time.time()
    moved = 0
    failed = 0
    PROGRESS_EVERY = 10

    all_moves = []
    for comedian, moves in plan_by_comedian.items():
        for src, dst in moves:
            all_moves.append((src, dst))
    if args.bin_unmatched:
        uncertain_dst = root / "Uncertain"
        for src in unmatched:
            all_moves.append((src, uncertain_dst / src.name))

    created = set()
    for _, dst in all_moves:
        if dst.parent not in created:
            try:
                dst.parent.mkdir(parents=True, exist_ok=True)
            except Exception as e:
                print(f"  X mkdir {dst.parent}: {e}")
            created.add(dst.parent)

    total = len(all_moves)
    for i, (src, dst) in enumerate(all_moves, 1):
        try:
            if dst.exists():
                print(f"    ! dst exists, skipping: {dst.name}")
                continue
            os.rename(src, dst)
            moved += 1
        except Exception as e:
            failed += 1
            print(f"    X {src.name} -> {dst}: {e}")
        if i % PROGRESS_EVERY == 0 or i == total:
            rate = i / max(time.time() - t0, 0.001)
            eta = (total - i) / max(rate, 0.001)
            print(f"    [{i}/{total}]  {rate:.1f} files/s  eta {eta:.0f}s",
                  flush=True)

    print(f"\nDone in {time.time() - t0:.1f}s")
    print(f"  moved : {moved}")
    print(f"  failed: {failed}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
