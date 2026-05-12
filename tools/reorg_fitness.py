#!/usr/bin/env python3
r"""
reorg_fitness.py — sort the Fitness library into per-program subfolders.

Why this exists:
  Fitness DVDs / Beachbody programs often get dumped flat into one folder
  ("Fitness\") with every program's workouts mixed together. ETV's
  category bucketing can't split them, so channels like "Asylum V1" vs
  "Asylum V2" or "T25 Alpha" vs "T25 Beta" can't be wired correctly.

  This script classifies each fitness video file by filename pattern,
  decides which Beachbody/Insanity/etc. program it belongs to, and moves
  it into a dedicated subfolder under your Fitness root:

    Fitness\
       Insanity Asylum V1\
          Speed and Agility.mp4
          Strength.mp4
          ...
       Insanity Asylum V2\
          asylum 2 ~ 01 ~ x trainer.mp4
          ...
       Focus T25 Alpha\
          01. focus t25 cardio alpha-1.mp4
          ...

  Files that don't match any program are left in place (or moved to
  "Fitness\Uncategorized\" with --bin-unmatched).

Usage:
    python tools\reorg_fitness.py "Z:\Videos\Fitness"
    python tools\reorg_fitness.py "Z:\Videos\Fitness" --apply
    python tools\reorg_fitness.py "Z:\Videos\Fitness" --apply --bin-unmatched
"""

import argparse
import os
import re
import sys
import time
from collections import defaultdict
from pathlib import Path

VIDEO_EXTS = {".mkv", ".mp4", ".avi", ".m4v", ".ts", ".wmv", ".mov",
              ".webm", ".mpg", ".mpeg", ".flv"}

# Each tuple: (folder_name, [filename_pattern_substrings_lowercase])
# Patterns are matched as substrings against the lowercased filename.
# Order matters: first match wins, so put the most specific programs first.
PROGRAM_DEFS = [
    # ─── Insanity family ────────────────────────────────────────────────────
    ("Insanity Asylum V2", [
        "asylum 2",                     # explicit V2 prefix
        "asylum vol 2", "asylum v2",
    ]),
    ("Insanity Asylum V1", [
        # Standard Insanity: The Asylum (Vol 1) workouts. These names
        # don't appear in V2's filenames, so they uniquely identify V1.
        "speed and agility", "vertical plyo", "back to core",
        "athletic tutorial", "asylum strength", "asylum game day",
        "overtime", "relief.avi", "relief.mp4", "relief.mkv",
        "off-day fit test", "off day fit test",
        "asylum vol 1", "asylum v1", "the asylum vol 1",
    ]),
    ("Insanity Max 30", [
        "max 30", "max30",
        "cardio challenge", "tabata strength",
        "sweat intervals", "friday fight",
    ]),
    ("Insanity", [
        # Insanity original — only match if file doesn't include "asylum"
        "plyometric cardio circuit", "cardio power & resistance",
        "cardio power and resistance", "pure cardio",
        "max interval circuit", "max interval plyo",
        "max cardio conditioning", "max recovery",
        "core cardio & balance", "core cardio and balance",
        "fit test", "insanity",
    ]),

    # ─── Focus T25 ──────────────────────────────────────────────────────────
    ("Focus T25 Alpha", [
        "t25 cardio alpha", "t25 speed 1.0 alpha",
        "t25 total body circuit alpha", "t25 ab intervals alpha",
        "t25 lower focus alpha", "t25 stretch",
        "focus t25 alpha", "t25 alpha",
    ]),
    ("Focus T25 Beta", [
        "t25 core cardio beta", "t25 speed 2.0 beta",
        "t25 ript circuit beta", "t25 rip't circuit beta",
        "t25 dynamic core beta", "t25 upper focus beta",
        "t25 core speed beta", "t25 core speed",
        "focus t25 beta", "t25 beta",
        "t25 bonus", "core speed bonus",
    ]),
    ("Focus T25 Gamma", [
        "t25 gamma", "focus t25 gamma",
    ]),

    # ─── P90X family ────────────────────────────────────────────────────────
    ("P90X3", [
        "p90x3",
    ]),
    ("P90X2", [
        "p90x2",
    ]),
    ("P90X", [
        "p90x", "chest & back", "chest and back",
        "plyometrics", "shoulders & arms", "shoulders and arms",
        "yoga x", "legs & back", "legs and back",
        "kenpo x", "ab ripper x", "core synergistics",
        "x stretch", "p90 x",
    ]),
    ("Power 90", [
        # Tony Horton's original Power 90 program
        "power 90",
        "sweat 1", "sweat 2", "sweat 3", "sweat 4",
        "sculpt 1", "sculpt 2", "sculpt 3", "sculpt 4",
    ]),

    # ─── BeachBody — other programs ────────────────────────────────────────
    ("Body Beast", [
        "body beast", "build chest", "build legs", "build back",
        "build shoulders", "build arms", "beast cardio",
        "beast tempo", "beast abs",
    ]),
    ("Rockin' Body", [
        "rockin' body", "rockin body",
        "mark move and groove", "mark, move and groove",
        "hip hop party express", "house party express",
        "shake your booty", "r&b dance", "salsa party",
    ]),
    ("21 Day Fix Extreme", [
        "21 day fix extreme", "21df extreme",
    ]),
    ("21 Day Fix", [
        "21 day fix", "21df",
        "total body cardio fix", "upper fix", "lower fix",
        "pilates fix", "cardio fix", "dirty 30",
        # Bonus / Beachbody-on-Demand 21DF workouts at the fitness root:
        "barre legs", "10 minute fix", "10-minute fix",
        "flat abs fix", "plyo fix", "abs fix",
    ]),
    ("LIIFT4", [
        "liift4", "liift 4",
    ]),
    ("Hammer & Chisel", [
        "hammer & chisel", "hammer and chisel",
        "iso strength chisel", "chisel agility",
        "total body hammer", "max hammer strength",
    ]),
    ("Shift Shop", [
        "shift shop",
    ]),
    ("Country Heat", [
        "country heat",
    ]),
    ("80 Day Obsession", [
        "80 day obsession", "80do",
    ]),
    ("Cize", [
        "^cize",   # leading "Cize ..." filenames
        "you can do it", "crazy 8s", "crazy eights",
        "go for it", "in the pocket", "full out",
    ]),
    ("TurboFire", [
        "turbofire", "turbo fire", "fire 30", "fire 45", "fire 55",
    ]),
    ("TurboJam", [
        "turbojam", "turbo jam",
    ]),
    ("Brazil Butt Lift", [
        "brazil butt lift", "bbl",
    ]),
    ("ChaLEAN Extreme", [
        "chalean extreme", "chalean",
    ]),
    ("Slim in 6", [
        "slim in 6", "slim & 6",
    ]),
    ("Mbf", [
        "muscle burns fat", "mbf",
    ]),

    # ─── Yoga / mobility ────────────────────────────────────────────────────
    ("10 Minute Trainer", [
        "10 minute trainer", "10-minute trainer",
    ]),
    ("BJJ", [
        "jiu jitsu", "jiu-jitsu", "bjj",
    ]),
    ("Les Mills Combat", [
        "les mills combat", "lmc combat",
    ]),
    ("Zumba", [
        "zumba", "exhilarate",
    ]),
    ("Yoga Fifty Two", [
        "yoga fifty two", "yoga 52", "yoga52",
    ]),
    ("Dig Deeper", [
        "dig deeper",
    ]),
    ("Yoga", [
        "yoga", "vinyasa", "ashtanga", "hatha yoga",
    ]),

    # ─── Generic / placeholder buckets ─────────────────────────────────────
    ("Bonus & Tutorials", [
        "dig deeper", "meet the trainers", "fit test",
        "athletic performance assessment", "the basic", "no excuses",
    ]),
]


# Map folder-path-substring -> program. Walked from leaf upward (closest
# parent first), so a file under "Beachbody Insanity Asylum/Vol 1/..." gets
# tagged as V1 even if its filename is just "Strength.mp4".
FOLDER_HINTS = [
    # Asylum split — order matters; "vol 2" / "v2" must beat plain "asylum"
    ("asylum vol 2", "Insanity Asylum V2"),
    ("asylum v2",    "Insanity Asylum V2"),
    ("asylum 2",     "Insanity Asylum V2"),
    ("vol 2",        "Insanity Asylum V2"),    # only when nested under asylum-root
    ("asylum vol 1", "Insanity Asylum V1"),
    ("asylum v1",    "Insanity Asylum V1"),
    ("vol 1",        "Insanity Asylum V1"),    # only when nested under asylum-root
    ("insanity asylum", "Insanity Asylum V1"),  # bare folder = V1
    # T25 phases
    ("t25 alpha",       "Focus T25 Alpha"),
    ("t25 beta",        "Focus T25 Beta"),
    ("t25 gamma",       "Focus T25 Gamma"),
    # Other programs
    ("insanity max 30", "Insanity Max 30"),
    ("insanity",        "Insanity"),
    ("p90x3",           "P90X3"),
    ("p90x2",           "P90X2"),
    ("p90x",            "P90X"),
    ("power 90",        "Power 90"),
    ("body beast",      "Body Beast"),
    ("rockin",          "Rockin' Body"),
    ("21 day fix extreme", "21 Day Fix Extreme"),
    ("21 day fix",      "21 Day Fix"),
    ("liift",           "LIIFT4"),
    ("hammer & chisel", "Hammer & Chisel"),
    ("hammer and chisel", "Hammer & Chisel"),
    ("shift shop",      "Shift Shop"),
    ("country heat",    "Country Heat"),
    ("80 day obsession","80 Day Obsession"),
    ("cize",            "Cize"),
    ("turbofire",       "TurboFire"),
    ("turbojam",        "TurboJam"),
    ("brazil butt",     "Brazil Butt Lift"),
    ("chalean",         "ChaLEAN Extreme"),
    ("slim in 6",       "Slim in 6"),
    ("les mills combat","Les Mills Combat"),
    ("les mills",       "Les Mills"),
    ("tapout",          "TapouT XT"),
    ("muscle burns fat","Mbf"),
    ("10 minute trainer","10 Minute Trainer"),
    ("bjj",             "BJJ"),
    ("yoga fifty two",  "Yoga Fifty Two"),
    ("yoga 52",         "Yoga Fifty Two"),
    ("zumba",           "Zumba"),
    ("exhilarate",      "Zumba"),
    ("dig deeper",      "Dig Deeper"),
    ("yoga",            "Yoga"),
]


def _classify_by_path(path) -> str | None:
    """Walk the path components from the leaf upward looking for FOLDER_HINTS.
    Closest folder wins. Returns the program name or None."""
    parts = [p.lower() for p in path.parts]
    # Skip the immediate filename, walk parents
    for part in reversed(parts[:-1]):
        for hint, program in FOLDER_HINTS:
            if hint in part:
                return program
    return None


def classify(path) -> str | None:
    """Return the program folder name for this file. Combines:
       1. Filename pattern match (PROGRAM_DEFS) — most specific.
       2. Parent folder pattern match (FOLDER_HINTS) — disambiguates
          bare filenames like "Strength.mp4" or "Total Body.mp4".
    Filename wins if both match, since a file explicitly named
    "asylum 2 ~ ..." in a "Vol 1" folder is still a V2 file."""
    # `path` may be a Path or just a filename str (back-compat)
    from pathlib import Path as _P
    p = _P(path) if not isinstance(path, _P) else path
    filename = p.name

    name_l = re.sub(r"\.[a-z0-9]{2,4}$", "", filename.lower())
    name_norm = re.sub(r"[._\-]+", " ", name_l)

    # 1. Try filename patterns first (most specific signals)
    for program, patterns in PROGRAM_DEFS:
        for pat in patterns:
            if pat.startswith("^"):
                if name_norm.startswith(pat[1:]):
                    return program
            elif pat in name_norm:
                return program

    # 2. Fall back to folder hints
    return _classify_by_path(p)


def walk_videos(root: Path, max_depth: int = 8):
    """Yield every video Path under root, walking recursively to max_depth.

    Beachbody / fitness libraries can be nested several levels deep
    (e.g. Fitness/Beachbody Programs/Insanity Asylum/Vol 1/file.mp4).
    The old shallow walker missed those — this one walks the whole tree.

    Prints a progress line per directory entered when the dir contains
    >= 30 entries or takes > 1s to enumerate (SMB latency check)."""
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
    """CLI entry — classify & move fitness files into per-program folders."""
    ap = argparse.ArgumentParser()
    ap.add_argument("path", help="Fitness library root, e.g. Z:\\Videos\\Fitness")
    ap.add_argument("--apply", action="store_true",
                    help="Actually move files (default: dry run)")
    ap.add_argument("--bin-unmatched", action="store_true",
                    help="Move unclassified files into Fitness/Uncategorized/")
    args = ap.parse_args()

    root = Path(args.path)
    if not root.exists():
        print(f"X path not found: {root}"); return 2

    print(f"reorg_fitness.py")
    print(f"  Root  : {root}")
    print(f"  Mode  : {'APPLY' if args.apply else 'dry-run'}")
    print()

    print("Scanning files (1 SMB dir listing per program folder)...")
    t0 = time.time()
    plan_by_program = defaultdict(list)   # {program: [(src, dst), ...]}
    unmatched = []
    already_in_place = 0

    for src in walk_videos(root):
        # Pass the full Path so classify() can use parent folder context
        program = classify(src)
        if program is None:
            unmatched.append(src)
            continue
        dst_dir = root / program
        dst = dst_dir / src.name
        if dst == src:
            already_in_place += 1
            continue
        plan_by_program[program].append((src, dst))

    elapsed = time.time() - t0
    total_planned = sum(len(v) for v in plan_by_program.values())
    print(f"  scanned in {elapsed:.1f}s, "
          f"{total_planned} file(s) to move, "
          f"{already_in_place} already in place, "
          f"{len(unmatched)} unclassified\n")

    # Print planned moves by program
    for program in sorted(plan_by_program):
        moves = plan_by_program[program]
        print(f"  [{program}]  {len(moves)} file(s) -> {root.name}\\{program}\\")
        for src, _ in moves[:4]:
            print(f"     {src.name}")
        if len(moves) > 4:
            print(f"     ... and {len(moves) - 4} more")
        print()

    # Print unmatched
    if unmatched:
        print(f"  [Unclassified]  {len(unmatched)} file(s) "
              f"{'-> Uncategorized/' if args.bin_unmatched else '(left in place)'}")
        for u in unmatched[:10]:
            print(f"     {u.name}")
        if len(unmatched) > 10:
            print(f"     ... and {len(unmatched) - 10} more")
        print()

    if not args.apply:
        print(f"DRY RUN — no moves performed. Re-run with --apply to commit.")
        return 0

    # Apply
    print(f"Applying moves...")
    t0 = time.time()
    moved = 0
    failed = 0
    PROGRESS_EVERY = 20

    all_moves = []
    for program, moves in plan_by_program.items():
        for src, dst in moves:
            all_moves.append((src, dst))
    if args.bin_unmatched:
        unmatched_dst = root / "Uncategorized"
        for src in unmatched:
            all_moves.append((src, unmatched_dst / src.name))

    # Pre-create destination folders once each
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
