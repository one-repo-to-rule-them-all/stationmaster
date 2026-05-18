#!/usr/bin/env python3
"""
full_setup.py — ErsatzTV channel/collection/schedule/playout builder.

This script is the channel-building stage of the pipeline. It assumes:
  - ErsatzTV is installed and has scanned a local library at NAS_CONTAINER_PATH
  - The ErsatzTV SQLite DB has MediaItem rows to group into channels

For a fresh end-to-end install (mount NAS, install Jellyfin + ErsatzTV,
create users, set up libraries, run channel builder, wire up Live TV),
use bootstrap.py instead — it orchestrates the full flow and calls into
this module's functions.

What this does (channel-building only):
  1. (If --install) Downloads ErsatzTV from GitHub when ETV_EXE_PATH is missing.
  2. Reads MediaItem rows from the ErsatzTV SQLite DB and groups them by
     show/movie title and OtherVideo library path.
  3. Creates one channel, collection, schedule, and playout per group.
  4. Restarts ErsatzTV so it rebuilds all playouts.
  5. Adds the ErsatzTV M3U tuner and XMLTV guide to Jellyfin (when creds given).

Usage:
    python full_setup.py                       # full channel-building run
    python full_setup.py --discover            # print media groups, no changes
    python full_setup.py --dry-run             # print what would happen
    python full_setup.py --no-restart          # skip ErsatzTV restart
    python full_setup.py --jellyfin-only \\
        --jellyfin-user U --jellyfin-password P  # only wire Live TV in Jellyfin
"""

import argparse
import json
import os
import random
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import uuid
import zipfile
from pathlib import Path

import requests
from dotenv import load_dotenv

load_dotenv()


# ─── Path helpers (no more hardcoded usernames) ──────────────────────────────

def _user_home() -> str:
    """Return the current Windows user's profile dir. Honors USERPROFILE first,
    falls back to Path.home(). Works on non-Windows for tests."""
    return os.environ.get("USERPROFILE") or str(Path.home())


def _default_etv_db() -> str:
    return str(Path(_user_home()) / "AppData" / "Local" / "ersatztv" /
               "ersatztv.sqlite3")


def _default_etv_exe() -> str:
    return str(Path(_user_home()) / "ersatztv" / "ErsatzTV.exe")


def _detect_lan_ip() -> str:
    """Return this machine's primary LAN IP (the one a route to the internet
    would use). Falls back to 127.0.0.1 if detection fails. Note: this does
    NOT send any traffic — UDP socket connect is purely a route lookup."""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("8.8.8.8", 80))
            return s.getsockname()[0]
        finally:
            s.close()
    except Exception:
        return "127.0.0.1"


# ─── Config ──────────────────────────────────────────────────────────────────

ETV_DB_PATH        = os.environ.get("ETV_DB_PATH", _default_etv_db())
ETV_HOST           = os.environ.get("ETV_HOST", "http://localhost:8409")
NAS_BASE           = os.environ.get("NAS_CONTAINER_PATH", "Z:/")
ETV_EXE_PATH       = os.environ.get("ETV_EXE_PATH", _default_etv_exe())
ERSATZTV_GITHUB_REPO = os.environ.get("ETV_GITHUB_REPO", "ErsatzTV/legacy")

JELLYFIN_HOST      = os.environ.get("JELLYFIN_HOST", "http://localhost:8096")
ERSATZTV_LAN_IP    = os.environ.get("ERSATZTV_LAN_IP", _detect_lan_ip())
ERSATZTV_LAN_PORT  = os.environ.get("ERSATZTV_LAN_PORT", "8409")
ERSATZTV_LAN       = os.environ.get(
    "ERSATZTV_LAN", f"http://{ERSATZTV_LAN_IP}:{ERSATZTV_LAN_PORT}")

# URLs registered in Jellyfin. We default to localhost (loopback) since JF
# is on the same machine as ETV in this stack -- this insulates the setup
# from LAN IP rotations (DHCP lease changes). Override with JF_ETV_URL in
# .env if you ever split JF and ETV across different machines.
_JF_ETV_URL        = os.environ.get(
    "JF_ETV_URL", f"http://localhost:{ERSATZTV_LAN_PORT}")
M3U_URL            = f"{_JF_ETV_URL}/iptv/channels.m3u"
XMLTV_URL          = f"{_JF_ETV_URL}/iptv/xmltv.xml"

FFMPEG_PROFILE_ID  = int(os.environ.get("FFMPEG_PROFILE_ID", "1"))
# ErsatzTV PlayoutScheduleKind enum: 0=None, 1=Classic, 2=Block, 3=Yaml, 4=ExternalJson
# MUST be 1 (Classic) — None makes ErsatzTV's playout builder skip the playout
# with "Cannot build playout type None using classic playout builder".
SCHEDULE_KIND      = 1   # Classic (ProgramSchedule-based)
COLLECTION_TYPE    = 0   # Collection
FILL_GROUP_MODE    = 0   # None
GUIDE_MODE         = 0   # Normal
MARATHON_GROUP_BY  = 0

# PlaybackOrder: 0 = InOrder (chronological), 1 = Shuffle
ORDER_IN_ORDER = 0
ORDER_SHUFFLE  = 1

# Channel definitions ─────────────────────────────────────────────────────────
# patterns:  list of lowercase substrings matched against the show/movie title.
# Empty patterns = catch-all (used for the "All My Media" channel).
# order:    0=InOrder (series), 1=Shuffle (movies / variety)
#
# Numbering scheme:
#   1-9    : core / catch-all channels (manual)
#   10-99  : per-show channels (manual or auto-generated when --auto-shows-min)
#   100+   : per-franchise movie channels (auto-generated when --auto-movies-min)
CHANNEL_DEFS = [
    {"number": 1, "name": "All My Media",   "patterns": [],
        "order": ORDER_SHUFFLE},

    # Sitcoms + animated comedy — patterns tuned to actual title metadata
    # from --discover (note: "it always sunny in philadephia" has the user's
    # original typo, kept here so it still matches).
    {"number": 2, "name": "Sitcoms",
        "patterns": [
            "big bang theory", "everybody loves raymond", "king of queens",
            "family guy", "that 70's show", "that 70s show",
            "parks and recreation", "it always sunny", "always sunny",
            "silicon valley", "kenan and kel", "wonder years",
            "rick and morty", "south park", "i love lucy",
        ],
        "order": ORDER_SHUFFLE},

    {"number": 3, "name": "Cartoons",
        "patterns": [
            "animaniacs", "beakman", "rocko", "tiny toon",
            "are you afraid of the dark", "rugrats", "hey arnold",
            "powerpuff", "recess", "dexter's lab",
            "boondocks", "the boondocks",
        ],
        "order": ORDER_SHUFFLE},

    # Retired: was #4 Drama & Horror. The dedicated #13 Horror and
    # #14 Drama channels (added in the genre-channel pass) cover its
    # content with better separation. Use tools/delete_channels.py 4
    # to remove the stale row from ETV's DB after this rebuild.

    {"number": 5, "name": "Anime",
        "patterns": [
            "sailor moon", "boku no hero", "dragon ball",
            "seven deadly sins", "demon slayer", "sword art online",
        ],
        "order": ORDER_IN_ORDER},

    # Fixed the original 1-of-4 bug: dot-separated filenames now match too.
    {"number": 6, "name": "Lord of the Rings",
        "patterns": [
            "lord of the ring", "the.lord.of.the.rings",
            "the.hobbit", "hobbit", "return of the king",
        ],
        "order": ORDER_IN_ORDER},

    {"number": 8, "name": "Fitness",        "patterns": ["fitness"],
        "order": ORDER_SHUFFLE},
    {"number": 9, "name": "Stand Up",       "patterns": ["stand up", "standup"],
        "order": ORDER_SHUFFLE},

    # ─── Dedicated single-show channels ──────────────────────────────────────
    # Explicit additions (always exist regardless of --auto-shows-min).
    {"number": 10, "name": "I Love Lucy",
        "patterns": ["i love lucy"], "order": ORDER_IN_ORDER},
    {"number": 11, "name": "The Boondocks",
        "patterns": ["boondocks", "the boondocks"], "order": ORDER_IN_ORDER},

    # ─── Genre channels (real-TV-station style) ──────────────────────────────
    # Curated against the user's library. Patterns are matched whole-word so
    # short keywords ("alien", "tron") don't false-positive across the
    # lineup. Each channel runs in shuffle so it feels like a TV station,
    # not a marathon.
    {"number": 12, "name": "Action",
        "patterns": [
            # Marvel + DC big actioners
            "avengers", "iron man", "captain america", "thor",
            "black panther", "black widow", "captain marvel",
            "doctor strange", "guardians of the galaxy",
            "spider man", "spider-man", "deadpool",
            "the dark knight", "batman", "man of steel",
            "justice league", "the suicide squad",
            # Action franchises
            "john wick", "mission impossible",
            "die hard", "rambo", "expendables", "transporter",
            "fast and furious", "fast.and.furious",
            "bad boys", "rush hour",
            "kingsman", "the kings man",
            "x men", "x-men", "logan", "wolverine",
            "mad max", "indiana jones",
            "kill bill", "the equalizer",
            "shaft", "the gray man", "wrath of man",
            "lara croft", "tomb raider",
            "samaritan", "mortal kombat", "kingdom of heaven",
            "blade", "blade ii", "blade trinity",
            "black hawk down", "we were soldiers",
            "act of valor", "american sniper",
            "the man from toronto", "red notice",
            "plane", "the last duel",
        ],
        "order": ORDER_SHUFFLE},

    {"number": 13, "name": "Horror",
        "patterns": [
            "friday the 13th", "jason goes to hell", "jason lives",
            "jason takes",
            "halloween",  # includes Halloween Kills / Halloweentown
            "the conjuring", "annabelle", "the nun",
            "the curse of la llorona",
            "poltergeist", "hellraiser",
            "the texas chainsaw", "texas chainsaw massacre",
            "the shining", "doctor sleep",
            "it 2017", "it chapter 2",
            "terrifier", "smile",
            "the popes exorcist", "the devil conspiracy",
            "the people under the stairs", "the wicker man",
            "the black phone", "antlers",
            "trick r treat", "trench 11",
            "brightburn", "the invitation",
            "the dead dont die", "the mist",
            "alien", "alien vs predator", "predator",
            "the munsters",
            "scream", "saw", "the grudge", "devils due",
            "the curse of the were-rabbit",
            "3 from hell",
        ],
        "order": ORDER_SHUFFLE},

    {"number": 14, "name": "Drama",
        "patterns": [
            "the godfather",
            "the green mile", "forrest gump",
            "the wolf of wall street", "the big short",
            "no country for old men", "three billboards",
            "fences", "malcolm x", "american history x",
            "12 years a slave", "django unchained",
            "blood diamond", "we were soldiers",
            "the basketball diaries", "stand and deliver",
            "good will hunting", "a time to kill",
            "the founder", "the founding of a republic",
            "saving mr banks", "king richard",
            "the banker", "emancipation",
            "all quiet on the western front",
            "babylon", "the social network",
            "manchester by the sea", "moonlight",
            "spotlight", "the basketball diaries",
            "se7en", "memento", "insomnia",
            "erin brockovich", "i am sam",
            "the choice", "five feet apart",
            "the green mile", "revolutionary road",
            "hell or high water", "margin call",
            "patch adams", "life of a king",
            "my sisters keeper", "honey boy",
            "ozark",
        ],
        "order": ORDER_SHUFFLE},

    {"number": 15, "name": "Sci-Fi",
        "patterns": [
            "the matrix", "blade runner",
            "star trek", "star wars",
            "terminator", "the terminator",
            "alien", "predator",
            "interstellar", "inception",
            "ready player one", "in time", "elysium",
            "i am legend", "world war z",
            "ex machina", "arrival",
            "tron", "tron legacy", "tron ares",
            "dune",
            "2001 a space odyssey",
            "edge of tomorrow",
            "minority report", "total recall",
            "looper", "real steel",
            "transformers", "transformers one",
            "passengers", "spiderhead",
            "kingdom of the planet of the apes",
            "avatar", "the way of water",
        ],
        "order": ORDER_SHUFFLE},

    {"number": 16, "name": "Comedy",
        "patterns": [
            # Sandler-ish + studio comedies
            "happy gilmore", "big daddy", "click",
            "billy madison", "mr deeds", "anger management",
            "blended", "bedtime stories", "grown ups",
            "i now pronounce you chuck and larry",
            "you don't mess with the zohan",
            "eight crazy nights", "going overboard",
            "punch drunk love", "the wedding singer",
            "joe dirt", "joe dirt 2",
            "the longest yard", "white chicks",
            "talladega nights", "tropic thunder",
            "step brothers", "the other guys",
            "the hangover",
            "scary movie",
            "21 jump street", "22 jump street",
            "pineapple express", "this is the end",
            "we're the millers", "ferris buellers day off",
            "10 things i hate about you",
            "nacho libre", "a million ways to die in the west",
            "european vacation", "national lampoons",
            "norbit", "the mask",
            "half baked", "friday", "next friday",
            "friday after next",
            "the watchmen",
            "anchor man",
            "dumb and dumber",
        ],
        "order": ORDER_SHUFFLE},

    # ─── Fitness program sub-channels ────────────────────────────────────────
    # Each one targets a specific program inside the user's Fitness folder.
    # Patterns match OtherVideoMetadata.Title — discover_media buckets
    # fitness items by title so these specific-program channels can match.
    #
    # Tuned to the actual library, two-phase Asylum:
    #   - Volume 1 files are bare workout names ("Speed & Agility.mp4")
    #     in a folder named just "Asylum". We match on the FOLDER name
    #     (parent dir), which discover_media now buckets on.
    #   - Volume 2 files are prefixed "asylum 2 ~ XX ~ name.mp4".
    #     "^asylum$" is a regex anchor matching the folder name "Asylum"
    #     exactly — won't match "Asylum 2".
    {"number": 79, "name": "Asylum V1",
        "patterns": [
            "insanity asylum v1",         # folder name after reorg
            "asylum v1",
            "asylum vol 1",
            "insanity the asylum vol 1",
        ],
        "order": ORDER_IN_ORDER},
    {"number": 80, "name": "Asylum V2",
        "patterns": [
            "insanity asylum v2",         # folder name after reorg
            "asylum vol 2", "asylum volume 2", "asylum v2",
            "asylum 2",                   # matches "asylum 2 ~ ..." filenames
        ],
        "order": ORDER_IN_ORDER},
    {"number": 81, "name": "T25 Alpha",
        "patterns": [
            "t25 cardio alpha", "t25 speed 1.0 alpha",
            "t25 total body circuit alpha",
            "t25 focus ab intervals alpha", "t25 ab intervals alpha",
            "t25 lower focus alpha",
            "t25 stretch",            # the alpha-phase stretch session
            "focus t25 alpha",        # generic fallback
        ],
        "order": ORDER_IN_ORDER},
    {"number": 82, "name": "T25 Beta",
        "patterns": [
            "t25 core cardio beta", "t25 speed 2.0 beta",
            "t25 rip't circuit beta", "t25 ript circuit beta",
            "t25 dynamic core beta",
            "t25 upper focus beta",
            "t25 core speed beta",
            "focus t25 beta",         # generic fallback
        ],
        "order": ORDER_IN_ORDER},
]


# ─── Curated movie-franchise definitions ─────────────────────────────────────
# auto_generate_channel_defs() uses this list when --auto-movies-min is set.
# Each entry produces ONE channel bundling all matching films together
# (e.g. all 8 Harry Potter films land on a single "Harry Potter" channel
# rather than 8 channels). Patterns are case-insensitive substring matches
# against discovered title keys; the ^...$ form is a regex anchor for short
# words like "cars" or "tron" that would otherwise overmatch.
FRANCHISE_DEFS = [
    {"name": "Marvel Cinematic Universe", "patterns": [
        "avengers", "iron man", "captain america", "thor",
        "black panther", "black widow", "captain marvel",
        "doctor strange", "doctor.strange", "guardians of the galaxy",
        "ant man", "spider man", "spider-man",
        "the.incredible.hulk", "eternals", "shazam", "morbius",
        "venom", "deadpool", "ultimate.avengers",
    ], "order": ORDER_IN_ORDER},
    {"name": "DC Films", "patterns": [
        "batman", "the dark knight", "joker",
        "the suicide squad", "man.of.steel", "wonder woman",
        "justice league", "zack.snyders.justice.league",
    ], "order": ORDER_IN_ORDER},
    {"name": "Harry Potter", "patterns": [
        "harry.potter", "harry_potter", "fantastic beasts",
    ], "order": ORDER_IN_ORDER},
    {"name": "Mission: Impossible", "patterns": [
        "mission.impossible",
    ], "order": ORDER_IN_ORDER},
    {"name": "The Matrix", "patterns": [
        "the.matrix",
    ], "order": ORDER_IN_ORDER},
    {"name": "Pirates of the Caribbean", "patterns": [
        "pirates.of.the.caribbean",
    ], "order": ORDER_IN_ORDER},
    {"name": "Terminator", "patterns": [
        "terminator",
    ], "order": ORDER_IN_ORDER},
    {"name": "Indiana Jones", "patterns": [
        "indiana.jones",
    ], "order": ORDER_IN_ORDER},
    {"name": "Resident Evil Films", "patterns": [
        "resident evil", "resident.evil",
    ], "order": ORDER_IN_ORDER},
    {"name": "Friday the 13th", "patterns": [
        "friday the 13th", "friday.the.13th",
        "jason goes to hell", "jason lives", "jason takes",
    ], "order": ORDER_IN_ORDER},
    {"name": "X-Men", "patterns": [
        "x-men", "x.men", "x2.x-men", "x.first.class",
        "logan", "wolverine",
    ], "order": ORDER_IN_ORDER},
    {"name": "Rocky", "patterns": [
        "rocky",
    ], "order": ORDER_IN_ORDER},
    {"name": "Rush Hour", "patterns": [
        "rush.hour",
    ], "order": ORDER_IN_ORDER},
    {"name": "The Hangover", "patterns": [
        "the.hangover",
    ], "order": ORDER_IN_ORDER},
    {"name": "Halloween / Halloweentown", "patterns": [
        "halloween",
    ], "order": ORDER_IN_ORDER},
    {"name": "The Hunger Games", "patterns": [
        "the.hunger.games", "catching.fire", "mockingjay",
    ], "order": ORDER_IN_ORDER},
    {"name": "Toy Story", "patterns": [
        "toy.story", "toy story",
    ], "order": ORDER_IN_ORDER},
    {"name": "Shrek", "patterns": [
        "shrek",
    ], "order": ORDER_IN_ORDER},
    {"name": "Cars (Pixar)", "patterns": [
        "^cars$", "cars.2", "cars.3",
    ], "order": ORDER_IN_ORDER},
    {"name": "Ice Age", "patterns": [
        "ice age",
    ], "order": ORDER_IN_ORDER},
    {"name": "Despicable Me & Minions", "patterns": [
        "despicable.me", "minions",
    ], "order": ORDER_IN_ORDER},
    {"name": "Lego Movies", "patterns": [
        "the.lego",
    ], "order": ORDER_IN_ORDER},
    {"name": "Bad Boys", "patterns": [
        "bad boys",
    ], "order": ORDER_IN_ORDER},
    {"name": "Scary Movie", "patterns": [
        "scary movie", "scary.movie",
    ], "order": ORDER_IN_ORDER},
    {"name": "Back to the Future", "patterns": [
        "back.to.the.future",
    ], "order": ORDER_IN_ORDER},
    {"name": "Men in Black", "patterns": [
        "men.in.black",
    ], "order": ORDER_IN_ORDER},
    {"name": "Predator / Alien", "patterns": [
        "predator", "alien.vs.predator", "aliens",
    ], "order": ORDER_IN_ORDER},
    {"name": "Conjuring Universe", "patterns": [
        "the.conjuring", "annabelle", "the.nun",
        "the.curse.of.la.llorona",
    ], "order": ORDER_IN_ORDER},
    {"name": "Poltergeist", "patterns": [
        "poltergeist",
    ], "order": ORDER_IN_ORDER},
    {"name": "Jurassic Park / World", "patterns": [
        "jurassic.park", "jurassic.world",
    ], "order": ORDER_IN_ORDER},
    {"name": "Home Alone", "patterns": [
        "home alone", "home.alone",
    ], "order": ORDER_IN_ORDER},
    {"name": "Tron", "patterns": [
        "^tron$", "tron.legacy", "tron.ares",
    ], "order": ORDER_IN_ORDER},
    {"name": "Tremors", "patterns": [
        "tremors",
    ], "order": ORDER_IN_ORDER},
    {"name": "Hannibal Lecter", "patterns": [
        "hannibal", "red.dragon",
    ], "order": ORDER_IN_ORDER},
    {"name": "Dragon Ball Movies", "patterns": [
        "dragon ball z -", "dragon ball -", "dragon ball super -",
    ], "order": ORDER_IN_ORDER},
    {"name": "Tarzan", "patterns": [
        "tarzan",
    ], "order": ORDER_IN_ORDER},
    {"name": "Star Trek", "patterns": [
        "star.trek", "star trek",
    ], "order": ORDER_IN_ORDER},
    {"name": "Lilo & Stitch", "patterns": [
        "lilo", "stitch",
    ], "order": ORDER_IN_ORDER},
    {"name": "Madagascar / Kung Fu Panda", "patterns": [
        "madagascar", "kung.fu.panda", "kung fu panda",
    ], "order": ORDER_IN_ORDER},
    {"name": "How To Train Your Dragon", "patterns": [
        "how.to.train.your.dragon",
    ], "order": ORDER_IN_ORDER},
    {"name": "The Godfather", "patterns": [
        "the godfather", "the.godfather",
    ], "order": ORDER_IN_ORDER},
    {"name": "Blade", "patterns": [
        "^blade$", "blade ii", "blade.trinity",
    ], "order": ORDER_IN_ORDER},
    {"name": "The Incredibles", "patterns": [
        "the.incredibles",
    ], "order": ORDER_IN_ORDER},
    {"name": "Young Guns", "patterns": [
        "young.guns",
    ], "order": ORDER_IN_ORDER},
    {"name": "Mad Max", "patterns": [
        "mad max", "mad.max",
    ], "order": ORDER_IN_ORDER},
]

DRY_RUN = False  # overridden by --dry-run flag


# ─── ErsatzTV install / lifecycle ────────────────────────────────────────────

def ensure_ersatztv(exe_path: str = "") -> str:
    """
    Verify ErsatzTV.exe is present. If missing, download the latest Windows
    release from GitHub and extract it to the exe's parent directory.

    Returns the resolved exe path (may differ from ETV_EXE_PATH if zip layout
    places the exe in a subdirectory).
    """
    exe = Path(exe_path or ETV_EXE_PATH)

    if exe.exists():
        print(f"  ✓ ErsatzTV found: {exe}")
        return str(exe)

    print(f"  ErsatzTV.exe not found at {exe}")
    print(f"  Fetching latest release info from GitHub ...")

    api_url = (f"https://api.github.com/repos/{ERSATZTV_GITHUB_REPO}"
               f"/releases/latest")
    try:
        r = requests.get(api_url, timeout=30,
                         headers={"Accept": "application/vnd.github+json"})
    except Exception as e:
        print(f"  ✗ GitHub request failed: {e}")
        return ""
    if not r.ok:
        try:
            msg = r.json().get('message', r.text[:120])
        except Exception:
            msg = r.text[:120]
        print(f"  ✗ GitHub API error {r.status_code}: {msg}")
        return ""

    release = r.json()
    tag = release.get("tag_name", "unknown")
    assets = release.get("assets", [])

    # Prefer win-x64 zip; fall back to any zip
    win_asset = next(
        (a for a in assets
         if a["name"].endswith(".zip") and "win" in a["name"].lower()),
        None,
    )
    if not win_asset:
        win_asset = next(
            (a for a in assets if a["name"].endswith(".zip")), None)
    if not win_asset:
        names = [a["name"] for a in assets]
        print(f"  ✗ No Windows zip asset found in release {tag}.")
        print(f"    Available assets: {names}")
        print(f"    Download manually from: "
              f"https://github.com/{ERSATZTV_GITHUB_REPO}/releases")
        return ""

    dl_url = win_asset["browser_download_url"]
    size_mb = win_asset["size"] / 1_000_000
    print(f"  Release : {tag}")
    print(f"  Asset   : {win_asset['name']} ({size_mb:.1f} MB)")
    print(f"  URL     : {dl_url}")

    print(f"  Downloading ...", end="", flush=True)
    tmp_path = Path(tempfile.mktemp(suffix=".zip"))
    try:
        with requests.get(dl_url, stream=True, timeout=300) as resp:
            resp.raise_for_status()
            downloaded = 0
            with open(tmp_path, "wb") as f:
                for chunk in resp.iter_content(chunk_size=65_536):
                    f.write(chunk)
                    downloaded += len(chunk)
                    if downloaded % (10 * 1024 * 1024) < 65_536:
                        print(".", end="", flush=True)
        print(" done")
    except Exception as e:
        print(f"\n  ✗ Download failed: {e}")
        tmp_path.unlink(missing_ok=True)
        return ""

    dest = exe.parent
    dest.mkdir(parents=True, exist_ok=True)

    print(f"  Extracting to {dest} ...")
    try:
        with zipfile.ZipFile(tmp_path) as zf:
            zf.extractall(dest)
    except Exception as e:
        print(f"  ✗ Extraction failed: {e}")
        tmp_path.unlink(missing_ok=True)
        return ""
    finally:
        tmp_path.unlink(missing_ok=True)

    if exe.exists():
        print(f"  ✓ ErsatzTV installed: {exe}")
        return str(exe)

    # Zip may have placed exe in a subdirectory
    found = list(dest.rglob("ErsatzTV.exe"))
    if found:
        print(f"  ✓ ErsatzTV installed: {found[0]}")
        return str(found[0])

    print(f"  ✗ ErsatzTV.exe not found after extraction — check {dest}")
    return ""


def etv_is_running() -> bool:
    """Return True if an ErsatzTV.exe process is currently running."""
    try:
        result = subprocess.run(
            ["tasklist", "/FI", "IMAGENAME eq ErsatzTV.exe", "/NH"],
            capture_output=True, text=True, timeout=10,
        )
        return "ErsatzTV.exe" in result.stdout
    except Exception:
        return False


def etv_is_indexing() -> bool:
    """Return True if ErsatzTV is currently scanning / indexing libraries."""
    try:
        r = requests.get(f"{ETV_HOST}/api/v1/libraries",
                         headers={"Accept": "application/json"}, timeout=5)
        if not r.ok:
            return False
        libs = r.json()
        for lib in libs:
            if lib.get("isScanning") or lib.get("scanning"):
                return True
        return False
    except Exception:
        return False


def wait_for_idle(timeout: int = 600, poll: int = 10) -> bool:
    """Block until ErsatzTV reports no libraries are scanning, or until
    timeout seconds elapse. Returns True if idle, False if timed out."""
    if not etv_is_indexing():
        return True

    print(f"  ErsatzTV is indexing — waiting for it to finish "
          f"(up to {timeout//60} min) ...", end="", flush=True)

    elapsed = 0
    while elapsed < timeout:
        time.sleep(poll)
        elapsed += poll
        if not etv_is_indexing():
            print(" done")
            return True
        print(".", end="", flush=True)

    print(f"\n  ⚠ Timed out after {timeout}s — ErsatzTV may still be indexing.")
    return False


def restart_ersatztv(exe_path: str = "") -> bool:
    """Kill the running ErsatzTV process, relaunch it, poll until API responds.
    Returns True if ErsatzTV comes back online."""
    exe = exe_path or ETV_EXE_PATH
    print("\n── Restarting ErsatzTV to trigger playout builds ──")

    if etv_is_running():
        try:
            result = subprocess.run(
                ["taskkill", "/F", "/IM", "ErsatzTV.exe"],
                capture_output=True, text=True, timeout=15,
            )
            if result.returncode == 0:
                print("  ✓ ErsatzTV stopped")
            else:
                print(f"  ⚠ taskkill exit {result.returncode}: "
                      f"{result.stderr.strip()}")
        except Exception as e:
            print(f"  ⚠ Could not stop ErsatzTV: {e}")
        time.sleep(3)
    else:
        print("  (ErsatzTV was not running — starting fresh)")

    exe_path_resolved = Path(exe)
    if not exe_path_resolved.exists():
        print(f"  ✗ ErsatzTV.exe not found at {exe_path_resolved}")
        return False

    try:
        subprocess.Popen(
            [str(exe_path_resolved)],
            creationflags=(subprocess.DETACHED_PROCESS |
                           subprocess.CREATE_NEW_PROCESS_GROUP),
        )
        print(f"  ✓ ErsatzTV launched: {exe_path_resolved}")
    except Exception as e:
        print(f"  ✗ Could not launch ErsatzTV: {e}")
        return False

    print("  Waiting for ErsatzTV API", end="", flush=True)
    for _ in range(45):
        time.sleep(2)
        try:
            resp = requests.get(f"{ETV_HOST}/api/v1/channels",
                                headers={"Accept": "application/json"},
                                timeout=3)
            if resp.ok or resp.status_code in (200, 404):
                # Blazor returns 404 for HTML fallback — that still means the
                # process is up. Try a known-good endpoint to confirm.
                try:
                    p = requests.get(f"{ETV_HOST}/iptv/channels.m3u",
                                     timeout=3)
                    if p.ok:
                        print(" ✓")
                        print("  ErsatzTV is online — playouts are being built.")
                        return True
                except Exception:
                    pass
        except Exception:
            pass
        print(".", end="", flush=True)

    print(" timed out")
    print("  ⚠ ErsatzTV did not respond in 90 s — check it manually.")
    return False


# ─── DB helpers ──────────────────────────────────────────────────────────────

def open_db(path: str) -> sqlite3.Connection:
    if not os.path.exists(path):
        print(f"✗ Database not found: {path}")
        sys.exit(1)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


def qone(conn, sql, params=()):
    return conn.execute(sql, params).fetchone()


def qall(conn, sql, params=()):
    return conn.execute(sql, params).fetchall()


def get_table_cols(conn, table: str) -> set:
    rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    return {row[1] for row in rows}


def get_channel_cols(conn) -> set:
    return get_table_cols(conn, "Channel")


# ─── Auto-channel generation ─────────────────────────────────────────────────

AUTO_SKIP_KEYS = {"fitness", "stand up", "standup"}


def _is_show_group(conn, group_key: str) -> bool:
    """True if this group corresponds to a TV show in ShowMetadata."""
    row = conn.execute(
        "SELECT 1 FROM ShowMetadata WHERE LOWER(TRIM(Title)) = ? LIMIT 1",
        (group_key,)).fetchone()
    return row is not None


def _existing_pattern_set() -> set:
    """All patterns already covered by manual CHANNEL_DEFS — used to avoid
    duplicating shows into both a category channel AND an auto-channel."""
    seen = set()
    for d in CHANNEL_DEFS:
        for p in d.get("patterns", []):
            seen.add(p.lower())
    return seen


def _title_case(key: str) -> str:
    """Best-effort presentation form for an auto-generated channel name."""
    s = key.replace(".", " ").replace("_", " ")
    s = " ".join(w for w in s.split() if w)
    return s.title()


def _pat_matches(pattern: str, group_key: str) -> bool:
    """Pattern matcher used for both CHANNEL_DEFS and FRANCHISE_DEFS.

    Three forms supported:
      - `^...$` : full regex anchor, matched as-is against group_key.
      - plain   : whole-word match anchored at the START of a word, no
                  trailing boundary required. Both pattern and key are
                  normalized so that '.', '_', '-' all read as spaces.

    The whole-word-start anchor is what fixes the famous "rocko matches
    Erin Brockovich" bug from substring matching:
      - "rocko"  → matches "rockos modern life"  ✓ (start of word)
      - "rocko"  → does NOT match "erin brockovich" ✗ (mid-word)
      - "harry potter" → matches "harry.potter and the chamber of secrets" ✓
      - "the lord of the rings" → matches "the lord of the rings" ✓
    """
    import re as _re
    if pattern.startswith("^") and pattern.endswith("$"):
        return _re.match(pattern, group_key) is not None
    pat_norm = _re.sub(r"[._\-]+", " ", pattern.lower()).strip()
    key_norm = _re.sub(r"[._\-]+", " ", group_key.lower()).strip()
    return _re.search(r"\b" + _re.escape(pat_norm), key_norm) is not None


def auto_generate_channel_defs(conn, groups: dict, show_min: int = 0,
                               movie_min: int = 0,
                               start_show_number: int = 20,
                               start_franchise_number: int = 100) -> list:
    """Build additional CHANNEL_DEFS entries from discovered media.

    show_min   : minimum episode count for a per-show channel (0 = skip)
    movie_min  : minimum film count for a franchise channel (0 = skip)

    Returns a list of channel-def dicts to APPEND to CHANNEL_DEFS. Skips:
      - shows already explicitly covered by a manual pattern
      - franchises whose union doesn't hit movie_min items
      - taken channel numbers (collision detection vs. CHANNEL_DEFS)
    """
    additions = []
    taken = {int(d["number"]) for d in CHANNEL_DEFS}

    def _alloc(start: int) -> int:
        n = start
        while n in taken:
            n += 1
        taken.add(n)
        return n

    existing_patterns = _existing_pattern_set()

    if show_min > 0:
        # Sort by (episode count desc, then title asc) so channel numbers
        # stay stable across rebuilds. Without the title tiebreaker, two
        # shows with the same episode count (e.g. House of Dragons + The
        # Patient at 10 episodes each) flip slots run-to-run depending on
        # Python's dict iteration order.
        show_candidates = sorted(
            ((k, v) for k, v in groups.items()
             if k not in AUTO_SKIP_KEYS and len(v) >= show_min),
            key=lambda x: (-len(x[1]), x[0]),
        )
        # Dedupe by NAME: if a manual CHANNEL_DEFS entry already exists
        # with the same title-cased show name (e.g. "I Love Lucy" at #10
        # or "The Boondocks" at #11), don't also auto-generate a second
        # channel for the same show. Category channels (Sitcoms, Cartoons)
        # are unaffected — we only skip when the manual lineup has a SHOW
        # with the same exact name.
        existing_show_names = {d["name"].lower() for d in CHANNEL_DEFS}
        next_n = start_show_number
        for key, ids in show_candidates:
            candidate_name = _title_case(key).lower()
            if candidate_name in existing_show_names:
                continue
            if not _is_show_group(conn, key):
                continue
            num = _alloc(next_n)
            additions.append({
                "number": num,
                "name": _title_case(key),
                "patterns": [key],
                "order": ORDER_IN_ORDER,
            })
            next_n = num + 1

    if movie_min > 0:
        next_n = start_franchise_number
        for fr in FRANCHISE_DEFS:
            patterns = [p.lower() for p in fr["patterns"]]
            matching = []
            for group_key, ids in groups.items():
                if group_key in AUTO_SKIP_KEYS:
                    continue
                if _is_show_group(conn, group_key):
                    continue
                if any(_pat_matches(p, group_key) for p in patterns):
                    matching.extend(ids)
            seen_ids = set()
            matching = [i for i in matching
                        if not (i in seen_ids or seen_ids.add(i))]
            if len(matching) < movie_min:
                continue
            num = _alloc(next_n)
            additions.append({
                "number": num,
                "name": fr["name"],
                "patterns": fr["patterns"],
                "order": fr.get("order", ORDER_IN_ORDER),
                # CRITICAL: pre-attach the TV-show-filtered media_ids.
                # Without this, assign_channels re-runs the patterns
                # against ALL groups including TV shows, so franchise
                # channels end up polluted with episodes whose show
                # name happens to share a prefix with the franchise
                # (e.g. "Dragon Ball Z" TV show episodes leaking into
                # the "Dragon Ball Movies" franchise channel).
                "media_ids": matching,
            })
            next_n = num + 1

    return additions


# ─── Media discovery ─────────────────────────────────────────────────────────

def discover_media(conn) -> dict:
    """Returns { group_key: [media_item_id, ...] }
       Group keys are lowercase, matched against CHANNEL_DEFS patterns."""
    groups: dict = {}

    def add(group: str, mid: int):
        groups.setdefault(group, []).append(mid)

    # TV episodes → group by show title
    rows = qall(conn, """
        SELECT DISTINCT mi.Id, sm.Title
        FROM   MediaItem mi
        JOIN   Episode      e   ON e.Id    = mi.Id
        JOIN   Season       sea ON sea.Id  = e.SeasonId
        JOIN   Show         s   ON s.Id    = sea.ShowId
        JOIN   ShowMetadata sm  ON sm.ShowId = s.Id
        ORDER BY sm.Title
    """)
    for r in rows:
        add(r["Title"].lower().strip(), r["Id"])

    # Movies → group by movie title
    rows = qall(conn, """
        SELECT DISTINCT mi.Id, mm.Title
        FROM   MediaItem mi
        JOIN   Movie         m  ON m.Id  = mi.Id
        JOIN   MovieMetadata mm ON mm.MovieId = m.Id
        ORDER BY mm.Title
    """)
    for r in rows:
        add(r["Title"].lower().strip(), r["Id"])

    # OtherVideos → group by title AND by each path segment so sub-channels
    # (e.g. "Asylum V1") can be selected by folder when the filename itself
    # is generic (e.g. "Speed and Agility.mp4" inside an "Insanity Asylum V1"
    # folder). Without the path-segment buckets, the pattern matcher only
    # sees the filename-derived title and can't tell V1 files from anything
    # else.
    #
    # ETV stores per-kind FKs: MediaVersion.OtherVideoId links the version
    # to the OtherVideo. MediaFile.Path is the on-disk path.
    rows = qall(conn, """
        SELECT DISTINCT mi.Id, lp.Path AS LibPath,
                        mf.Path AS FilePath, ovm.Title
        FROM   MediaItem mi
        JOIN   OtherVideo         ov  ON ov.Id = mi.Id
        LEFT  JOIN OtherVideoMetadata ovm ON ovm.OtherVideoId = mi.Id
        JOIN   LibraryPath        lp  ON lp.Id = mi.LibraryPathId
        LEFT  JOIN MediaVersion   mv  ON mv.OtherVideoId = ov.Id
        LEFT  JOIN MediaFile      mf  ON mf.MediaVersionId = mv.Id
    """)
    for r in rows:
        lib_path  = (r["LibPath"] or "").replace("\\", "/").lower()
        file_path = (r["FilePath"] or "").replace("\\", "/").lower()
        title     = (r["Title"] or "untitled").lower().strip()
        # ALWAYS bucket by title — this is what lets sub-channels match
        # specific fitness programs by their filename when the filename
        # itself carries the program name.
        if title and title != "untitled":
            add(title, r["Id"])
        # Bucket by every path segment of the file's parent folder hierarchy
        # (below the library root). This catches files whose filenames are
        # generic but live in a program-named folder.
        if file_path:
            try:
                # Trim off the library root so we only key on segments below it.
                tail = file_path
                if lib_path and file_path.startswith(lib_path):
                    tail = file_path[len(lib_path):]
                segments = [s for s in tail.split("/") if s]
                # Drop the actual filename (last segment).
                for seg in segments[:-1]:
                    add(seg.strip(), r["Id"])
            except Exception:
                pass
        # Plus a category bucket so the catch-all Fitness / Stand Up
        # channels keep working. Same media item ends up in BOTH groups —
        # assign_channels dedupes per-channel so this is safe.
        if "fitness" in lib_path or "fitness" in file_path:
            add("fitness", r["Id"])
        elif ("stand up" in lib_path or "standup" in lib_path
              or "comedy" in lib_path or "stand up" in file_path
              or "standup" in file_path):
            add("stand up", r["Id"])

    return groups


def assign_channels(groups: dict, channel_defs=None) -> list:
    """Match discovered media groups to channel_defs (defaults to CHANNEL_DEFS).
    Patterns support literal substring and `^anchored$` regex form."""
    defs = channel_defs if channel_defs is not None else CHANNEL_DEFS
    tasks = []
    all_ids: list = []
    for ids in groups.values():
        all_ids.extend(ids)

    seen: set = set()
    unique_all = [i for i in all_ids if not (i in seen or seen.add(i))]

    for ch_def in defs:
        # If the def already brought its own media_ids (e.g. a franchise
        # def from auto_generate_channel_defs that pre-filtered out TV
        # shows), use those directly. Otherwise fall back to running the
        # patterns against every group.
        if ch_def.get("media_ids") is not None:
            tasks.append(dict(ch_def))
            continue

        patterns = ch_def["patterns"]
        if not patterns:
            tasks.append({**ch_def, "media_ids": unique_all})
            continue
        matched: list = []
        for group_key, ids in groups.items():
            if any(_pat_matches(p.lower(), group_key) for p in patterns):
                matched.extend(ids)
        seen2: set = set()
        matched = [i for i in matched if not (i in seen2 or seen2.add(i))]
        if matched:
            tasks.append({**ch_def, "media_ids": matched})
        else:
            print(f"  ⚠ No media found for channel {ch_def['number']} "
                  f"'{ch_def['name']}' — skipping")

    return tasks


# ─── ErsatzTV DB operations ──────────────────────────────────────────────────

def upsert_channel(conn, number: int, name: str) -> int:
    existing = qone(conn,
        "SELECT Id FROM Channel WHERE Number = ?", (str(number),))
    if existing:
        cid = existing["Id"]
        if not DRY_RUN:
            conn.execute("UPDATE Channel SET Name = ? WHERE Id = ?",
                         (name, cid))
        print(f"  ↻ Channel #{number} '{name}' (id={cid}) — reused")
        return cid

    if DRY_RUN:
        print(f"  + Would create channel #{number} '{name}'")
        return -1

    uid = str(uuid.uuid4())
    avail = get_channel_cols(conn)

    col_names = [
        "Number", "Name", "FFmpegProfileId", '"Group"',
        "IsEnabled", "ShowInEpg",
        "IdleBehavior", "PlayoutMode", "PlayoutSource", "StreamingMode",
        "TranscodeMode", "SubtitleMode", "SongVideoMode",
        "MusicVideoCreditsMode", "StreamSelectorMode", "SortNumber", "UniqueId",
    ]
    col_vals = [
        str(number), name, FFMPEG_PROFILE_ID, "IPTV",
        1, 1,
        0, 0, 0, 0,
        1, 0, 0, 0,
        0, number, uid,
    ]

    for col, val in [("StreamingEngine", 0),
                     ("NextEngineTextSubtitleMode", 0)]:
        if col in avail:
            col_names.append(col)
            col_vals.append(val)

    sql = (f"INSERT INTO Channel ({', '.join(col_names)}) "
           f"VALUES ({', '.join(['?'] * len(col_vals))})")
    cur = conn.execute(sql, col_vals)
    cid = cur.lastrowid
    print(f"  + Channel #{number} '{name}' created (id={cid})")
    return cid


def upsert_collection(conn, name: str, media_ids: list) -> int:
    existing = qone(conn,
        "SELECT Id FROM Collection WHERE Name = ?", (name,))
    if existing:
        coll_id = existing["Id"]
        print(f"  ↻ Collection '{name}' (id={coll_id}) — reused, "
              f"syncing {len(media_ids)} items")
    else:
        if DRY_RUN:
            print(f"  + Would create collection '{name}' "
                  f"with {len(media_ids)} items")
            return -1
        cur = conn.execute(
            "INSERT INTO Collection (Name, UseCustomPlaybackOrder) VALUES (?,?)",
            (name, 0))
        coll_id = cur.lastrowid
        print(f"  + Collection '{name}' created (id={coll_id}) "
              f"with {len(media_ids)} items")

    if DRY_RUN:
        return coll_id

    conn.execute("DELETE FROM CollectionItem WHERE CollectionId = ?",
                 (coll_id,))
    conn.executemany(
        "INSERT OR IGNORE INTO CollectionItem "
        "(CollectionId, MediaItemId, CustomIndex) VALUES (?,?,?)",
        [(coll_id, mid, 0) for mid in media_ids])
    return coll_id


def upsert_schedule(conn, name: str, coll_id: int,
                    playback_order: int) -> int:
    existing = qone(conn,
        "SELECT Id FROM ProgramSchedule WHERE Name = ?", (name,))
    if existing:
        sched_id = existing["Id"]
        print(f"  ↻ Schedule '{name}' (id={sched_id}) — reused")
    else:
        if DRY_RUN:
            print(f"  + Would create schedule '{name}'")
            return -1
        cur = conn.execute("""
            INSERT INTO ProgramSchedule
              (Name, KeepMultiPartEpisodesTogether, RandomStartPoint,
               ShuffleScheduleItems, TreatCollectionsAsShows,
               FixedStartTimeBehavior)
            VALUES (?,?,?,?,?,?)
        """, (name, 0, 0, 0, 0, 0))
        sched_id = cur.lastrowid
        print(f"  + Schedule '{name}' created (id={sched_id})")

    if DRY_RUN:
        return sched_id

    existing_item = qone(conn,
        "SELECT Id FROM ProgramScheduleItem "
        "WHERE ProgramScheduleId = ? LIMIT 1",
        (sched_id,))
    if not existing_item:
        cur2 = conn.execute("""
            INSERT INTO ProgramScheduleItem
              (ProgramScheduleId, CollectionId, CollectionType, PlaybackOrder,
               "Index", FillWithGroupMode, GuideMode, MarathonGroupBy,
               MarathonShuffleGroups, MarathonShuffleItems, MarathonBatchSize)
            VALUES (?,?,?,?,?,?,?,?,?,?,?)
        """, (sched_id, coll_id, COLLECTION_TYPE, playback_order,
              0, FILL_GROUP_MODE, GUIDE_MODE, MARATHON_GROUP_BY,
              0, 0, None))
        item_id = cur2.lastrowid
        conn.execute(
            "INSERT INTO ProgramScheduleFloodItem (Id) VALUES (?)",
            (item_id,))
        print(f"  + Flood item added (item_id={item_id})")
    else:
        conn.execute("""
            UPDATE ProgramScheduleItem
            SET CollectionId = ?, PlaybackOrder = ?
            WHERE Id = ?
        """, (coll_id, playback_order, existing_item["Id"]))

    return sched_id


def upsert_playout(conn, channel_id: int, sched_id: int) -> int:
    existing = qone(conn,
        "SELECT Id FROM Playout WHERE ChannelId = ?", (channel_id,))
    if existing:
        playout_id = existing["Id"]
        if not DRY_RUN:
            # IMPORTANT: also update ScheduleKind. Old playouts created by the
            # previous broken code have ScheduleKind=None which makes ErsatzTV
            # skip the build. Re-running without this UPDATE leaves them broken.
            conn.execute(
                "UPDATE Playout SET ProgramScheduleId = ?, ScheduleKind = ? "
                "WHERE Id = ?",
                (sched_id, SCHEDULE_KIND, playout_id))
        print(f"  ↻ Playout (id={playout_id}) — reused / updated "
              f"(ScheduleKind={SCHEDULE_KIND})")
        return playout_id

    if DRY_RUN:
        print(f"  + Would create playout for channel {channel_id}")
        return -1

    seed = random.randint(0, 2**31 - 1)
    cur = conn.execute("""
        INSERT INTO Playout
          (ChannelId, ProgramScheduleId, ScheduleKind, Seed)
        VALUES (?,?,?,?)
    """, (channel_id, sched_id, SCHEDULE_KIND, seed))
    playout_id = cur.lastrowid

    now_iso = time.strftime("%Y-%m-%dT%H:%M:%S")
    existing_anchor = qone(conn,
        "SELECT PlayoutId FROM PlayoutAnchor WHERE PlayoutId = ?",
        (playout_id,))
    if not existing_anchor:
        conn.execute("""
            INSERT INTO PlayoutAnchor
              (PlayoutId, NextStart, InFlood, InDurationFiller, NextGuideGroup,
               NextInstructionIndex, MultipleRemaining)
            VALUES (?,?,?,?,?,?,?)
        """, (playout_id, now_iso, 1, 0, 0, 0, None))

    print(f"  + Playout created (id={playout_id}) seed={seed}")
    return playout_id


# ─── ErsatzTV pre-flight check ──────────────────────────────────────────────

JSON_HEADERS = {"Accept": "application/json"}


def verify_ersatztv() -> bool:
    """Confirm ErsatzTV is healthy and ready before configuring Jellyfin."""
    print("\n-- ErsatzTV pre-flight check --")
    ok = True

    channels = []
    try:
        r = requests.get(f"{ETV_HOST}/api/v1/channels",
                         headers=JSON_HEADERS, timeout=5)
        content_type = r.headers.get("Content-Type", "")
        if not r.ok:
            print(f"  ✗ ErsatzTV API returned {r.status_code}")
            return False
        if "application/json" in content_type:
            channels = r.json() or []
        else:
            print(f"  ⚠ /api/v1/channels returned {content_type} — "
                  f"will use M3U feed for channel count")
    except requests.exceptions.ConnectionError:
        print(f"  ✗ Cannot connect to ErsatzTV at {ETV_HOST} — is it running?")
        return False
    except Exception as e:
        print(f"  ✗ Unexpected error reaching ErsatzTV: {e}")
        return False

    m3u_channels = 0
    try:
        rm = requests.get(
            M3U_URL.replace(ERSATZTV_LAN, ETV_HOST), timeout=8)
        if rm.ok:
            m3u_channels = sum(
                1 for l in rm.text.splitlines() if l.startswith("#EXTINF"))
    except Exception:
        pass

    channel_count = len(channels) if channels else m3u_channels
    if channel_count == 0:
        print("  ✗ No channels found in ErsatzTV — run setup first")
        return False

    if channels:
        print(f"  ✓ Channels : {channel_count} found")
        for ch in channels:
            print(f"     #{ch.get('number','?')} {ch.get('name','?')}")
    else:
        print(f"  ✓ Channels : {channel_count} found (via M3U feed)")

    try:
        rp = requests.get(f"{ETV_HOST}/api/v1/playouts",
                          headers=JSON_HEADERS, timeout=5)
        playouts = rp.json() if (rp.ok and "application/json"
                                  in rp.headers.get("Content-Type","")) else []
    except Exception:
        playouts = []

    if not playouts:
        print("  ⚠ Playout API unavailable (Blazor routing) — "
              "will rely on M3U feed as confirmation")
    else:
        built = [p for p in playouts if p.get("nextStart") or p.get("items")]
        print(f"  ✓ Playouts : {len(playouts)} total, {len(built)} built")
        if len(built) < len(playouts):
            for p in [p for p in playouts if p not in built]:
                print(f"     ⚠ Playout id={p.get('id')} not yet built — "
                      f"go to ErsatzTV -> Playouts -> Build")

    if m3u_channels > 0:
        print(f"  ✓ M3U feed : {m3u_channels} channel(s) in playlist")
    else:
        try:
            rm = requests.get(
                M3U_URL.replace(ERSATZTV_LAN, ETV_HOST), timeout=8)
            if rm.ok:
                m3u_channels = sum(
                    1 for l in rm.text.splitlines() if l.startswith("#EXTINF"))
                if m3u_channels:
                    print(f"  ✓ M3U feed : {m3u_channels} channel(s) in playlist")
                else:
                    print("  ✗ M3U feed returned empty playlist")
                    ok = False
            else:
                print(f"  ✗ M3U endpoint error: {rm.status_code}")
                ok = False
        except Exception as e:
            print(f"  ✗ M3U fetch failed: {e}")
            ok = False

    if ok:
        print("  ErsatzTV looks good — proceeding to Jellyfin setup.")
    else:
        print("  ErsatzTV is not fully ready. Fix the issues above before "
              "configuring Jellyfin.")
    return ok


# ─── Jellyfin helpers ────────────────────────────────────────────────────────

def jf_auth_header(token: str = "") -> dict:
    parts = [
        'MediaBrowser Client="SetupScript"',
        'Device="AutoSetup"',
        'DeviceId="ersatztv-full-setup"',
        'Version="1.0"',
    ]
    if token:
        parts.append(f'Token="{token}"')
    return {"X-Emby-Authorization": ", ".join(parts)}


def jf_authenticate(username: str, password: str) -> str:
    r = requests.post(
        f"{JELLYFIN_HOST}/Users/AuthenticateByName",
        json={"Username": username, "Pw": password},
        headers={**jf_auth_header(), "Content-Type": "application/json"},
        timeout=10,
    )
    if not r.ok:
        print(f"  ✗ Jellyfin auth failed: {r.status_code}")
        return ""
    token = r.json()["AccessToken"]
    print(f"  ✓ Authenticated to Jellyfin")
    return token


def jf_call(method: str, path: str, token: str, **kwargs):
    headers = {**jf_auth_header(token), "Content-Type": "application/json"}
    r = requests.request(method, f"{JELLYFIN_HOST}{path}",
                         headers=headers, timeout=15, **kwargs)
    if r.ok:
        return r.json() if r.content else {}
    return None


def _is_etv_tuner(entry: dict) -> bool:
    """True if a TunerHost dict points at an ErsatzTV M3U endpoint -- by
    URL-tail match, host-agnostic. Catches LAN IP changes, localhost vs
    LAN-IP variants, and entries stored under either Url or Path."""
    for key in ("Url", "Path"):
        val = (entry.get(key) or "").lower()
        if "/iptv/channels.m3u" in val:
            return True
    return False


def _is_etv_guide(entry: dict) -> bool:
    """Same idea for XMLTV listing providers."""
    for key in ("Url", "Path"):
        val = (entry.get(key) or "").lower()
        if "/iptv/xmltv.xml" in val:
            return True
    return False


def _prune_duplicates(items: list, matcher, kind_label: str,
                      delete_url_path: str, token: str) -> dict:
    """If multiple entries match the ETV signature, keep the first one
    and DELETE the rest. Returns the survivor dict, or None if no match."""
    matches = [e for e in items if matcher(e)]
    if not matches:
        return None
    survivor = matches[0]
    extras = matches[1:]
    if not extras:
        return survivor
    print(f"  ! found {len(matches)} {kind_label} entries pointing at ETV "
          f"-- pruning {len(extras)} duplicate(s)")
    for e in extras:
        eid = e.get("Id") or e.get("id")
        if not eid:
            print(f"    ! cannot delete: no Id field on entry")
            continue
        if DRY_RUN:
            print(f"    DRY-RUN would DELETE {kind_label} id={eid}")
            continue
        # JF 10.11 takes id as a query param; older builds used path segment.
        # Try modern first, fall back on 404.
        deleted = False
        last_code = None
        for url, params in (
            (delete_url_path,             {"id": eid}),
            (f"{delete_url_path}/{eid}",  None),
        ):
            try:
                r = requests.delete(
                    f"{JELLYFIN_HOST}{url}",
                    headers=jf_auth_header(token),
                    params=params,
                    timeout=15,
                )
                last_code = r.status_code
                if r.status_code in (200, 204):
                    print(f"    + deleted {kind_label} id={eid}")
                    deleted = True
                    break
                if r.status_code != 404:
                    print(f"    ! delete {kind_label} id={eid} returned "
                          f"{r.status_code}: {r.text[:120]}")
                    break
            except Exception as ex:
                print(f"    ! delete {kind_label} id={eid} failed: {ex}")
                break
        if not deleted and last_code == 404:
            print(f"    ! delete {kind_label} id={eid} 404 on both URL shapes")
    return survivor


def _get_live_tv_config(token: str) -> dict:
    """Source of truth for configured Tuners + ListingProviders in JF 10.11+.

    `GET /LiveTv/Info` USED to include these fields in 10.10 but no longer
    does in 10.11.8 -- it returns runtime service info only. The actual
    configured entries live in /System/Configuration/livetv (the
    LiveTvOptions config blob)."""
    try:
        r = requests.get(
            f"{JELLYFIN_HOST}/System/Configuration/livetv",
            headers=jf_auth_header(token),
            timeout=15,
        )
        if r.status_code == 200:
            return r.json() or {}
    except Exception as e:
        print(f"  ! Could not read /System/Configuration/livetv: {e}")
    return {}


def configure_jellyfin(username: str, password: str) -> None:
    print("\n── Jellyfin Live TV setup ──")
    token = jf_authenticate(username, password)
    if not token:
        return

    # Use /System/Configuration/livetv (JF 10.11+) -- /LiveTv/Info no longer
    # surfaces the configured TunerHosts / ListingProviders here.
    cfg = _get_live_tv_config(token)
    tuners = cfg.get("TunerHosts", []) or []
    providers = cfg.get("ListingProviders", []) or []

    # --- Tuner: prune dups, then add if missing ---------------------------
    tuner_survivor = _prune_duplicates(
        tuners,
        _is_etv_tuner,
        "M3U tuner",
        "/LiveTv/TunerHosts",
        token,
    )
    if tuner_survivor is not None:
        existing_url = tuner_survivor.get("Url") or tuner_survivor.get("Path") or "?"
        print(f"  ✓ M3U tuner already present: {existing_url}")
    elif not DRY_RUN:
        r = jf_call("POST", "/LiveTv/TunerHosts", token, json={
            "Type": "m3u",
            "Url": M3U_URL,
            # Default 4 simultaneous streams: client + Apple TV + spare for
            # transcode restarts. TunerCount=1 hits "M3U simultaneous stream
            # limit has been reached" any time a previous session doesn't
            # release its slot cleanly. Override via JF_TUNER_COUNT in .env.
            "TunerCount": int(os.environ.get("JF_TUNER_COUNT", "4")),
            "AllowHWTranscoding": False,
        })
        if r is not None:
            print(f"  ✓ M3U tuner added: {M3U_URL}")
        else:
            print(f"  ✗ M3U tuner add failed")

    # --- Guide: prune dups, then add if missing ---------------------------
    guide_survivor = _prune_duplicates(
        providers,
        _is_etv_guide,
        "XMLTV guide",
        "/LiveTv/ListingProviders",
        token,
    )
    if guide_survivor is not None:
        existing_url = guide_survivor.get("Url") or guide_survivor.get("Path") or "?"
        print(f"  ✓ XMLTV guide already present: {existing_url}")
    elif not DRY_RUN:
        xmltv_local = XMLTV_URL.replace(ERSATZTV_LAN, ETV_HOST)
        try:
            xr = requests.get(xmltv_local, timeout=8)
            if not xr.ok or len(xr.text.strip()) < 10:
                print(f"  ✗ XMLTV endpoint not ready at {xmltv_local} "
                      f"({xr.status_code}) — playouts may not be built yet.")
                print(f"    Go to ErsatzTV -> Playouts -> Build each playout, "
                      f"then re-run --jellyfin-only.")
                return
            print(f"  ✓ XMLTV endpoint OK ({len(xr.text)} bytes)")
        except Exception as e:
            print(f"  ✗ Cannot reach XMLTV endpoint: {e}")
            return

        # JF 10.10+ requires validateLogin / validateListings query params and
        # uses Path (not Url) for the XMLTV source. Try modern shape first,
        # fall back to legacy shape on 404 (older JF builds).
        body_modern = {
            "Type": "xmltv",
            "Path": XMLTV_URL,
            "EnableAllTuners": True,
            "EnabledTuners": [],
            "ChannelMappings": [],
            "NewsCategories": [],
            "SportsCategories": [],
            "KidsCategories": [],
            "MovieCategories": [],
            "EnableNewProgramIds": False,
        }
        body_legacy = {
            "Type": "xmltv",
            "Url": XMLTV_URL,
            "Path": "",
            "EnableAllTuners": True,
            "EnabledTuners": [],
            "ChannelMappings": [],
        }

        def _post_listings(body, qs=""):
            return requests.post(
                f"{JELLYFIN_HOST}/LiveTv/ListingProviders{qs}",
                json=body,
                headers={**jf_auth_header(token),
                         "Content-Type": "application/json"},
                timeout=20,
            )

        r = _post_listings(body_modern,
                           "?validateLogin=false&validateListings=false&pw=")
        if r.status_code == 404:
            # Older Jellyfin route — same endpoint, no query params.
            r = _post_listings(body_legacy)
        if r.status_code in (200, 201, 204):
            print(f"  ✓ XMLTV guide added: {XMLTV_URL}")
        elif r.status_code == 500:
            print(f"  ✓ XMLTV guide added (Jellyfin returns 500 but saves)")
            print(f"    Verify: Dashboard -> Live TV -> Guide Data Providers")
        else:
            print(f"  ✗ XMLTV guide failed ({r.status_code}): {r.text[:200]}")
            print(f"    Manual add: Dashboard -> Live TV -> Guide Data ->")
            print(f"      + XMLTV  URL: {XMLTV_URL}")

    # --- Force JF to refresh channels + guide so cached EPG-to-channel
    # mappings get rebuilt. Required whenever channel numbers change
    # (e.g. after sequential renumbering) -- otherwise JF shows ch N's
    # row label with ch (N-1)'s programs due to stale internal indexes.
    _trigger_jf_refresh(token)


def _trigger_jf_refresh(token: str) -> None:
    """Kick the Refresh Channels + Refresh Guide scheduled tasks so JF
    re-imports the M3U and re-pulls XMLTV with the current channel
    numbering. Tolerates the task list shape changing between JF builds
    by matching on Name keywords."""
    print("\n  -- Forcing JF Live TV refresh --")
    try:
        r = requests.get(
            f"{JELLYFIN_HOST}/ScheduledTasks",
            headers=jf_auth_header(token),
            timeout=15,
        )
        tasks = r.json() if r.status_code == 200 else []
    except Exception as e:
        print(f"    ! could not list scheduled tasks: {e}")
        return

    # Match by name regex so we survive JF rewording the task labels.
    name_patterns = [
        ("channels",     r"refresh.*channel|tuner.*refresh"),
        ("guide",        r"refresh.*guide|guide.*refresh"),
    ]
    import re
    for label, pattern in name_patterns:
        match = next(
            (t for t in tasks
             if re.search(pattern, t.get("Name", ""), re.IGNORECASE)),
            None,
        )
        if not match:
            print(f"    ! no '{label}' task found in /ScheduledTasks")
            continue
        task_id = match.get("Id")
        task_name = match.get("Name")
        try:
            rr = requests.post(
                f"{JELLYFIN_HOST}/ScheduledTasks/Running/{task_id}",
                headers=jf_auth_header(token),
                timeout=15,
            )
            if rr.status_code in (200, 204):
                print(f"    + triggered: {task_name}")
            else:
                print(f"    ! trigger {task_name} returned {rr.status_code}")
        except Exception as e:
            print(f"    ! trigger {task_name} failed: {e}")


# ─── Channel-building orchestration (callable from bootstrap.py) ─────────────

def build_channels(dry_run: bool = False, auto_shows_min: int = 0,
                   auto_movies_min: int = 0) -> tuple:
    """Open the ErsatzTV DB, discover media, create channels.

    auto_shows_min  : if > 0, auto-create per-show channels for shows with
                      at least N episodes (alongside manual CHANNEL_DEFS).
    auto_movies_min : if > 0, auto-create per-franchise channels for
                      franchises whose union has at least N films.

    Returns (ok_count, fail_count). Caller is responsible for restart."""
    global DRY_RUN
    DRY_RUN = dry_run

    conn = open_db(ETV_DB_PATH)

    print("\n-- Discover media --")
    groups = discover_media(conn)
    total = sum(len(v) for v in groups.values())
    print(f"  {len(groups)} unique shows/movies ({total} total MediaItems)")

    defs = list(CHANNEL_DEFS)
    if auto_shows_min > 0 or auto_movies_min > 0:
        extras = auto_generate_channel_defs(
            conn, groups,
            show_min=auto_shows_min, movie_min=auto_movies_min)
        print(f"  + {len(extras)} auto-generated channel defs "
              f"(shows_min={auto_shows_min}, movies_min={auto_movies_min})")
        for e in extras:
            print(f"      #{e['number']:>3} {e['name']}")
        defs.extend(extras)

    tasks = assign_channels(groups, channel_defs=defs)

    print("\n-- Configure channels --")
    ok_count = 0
    fail_count = 0
    for task in tasks:
        number = task["number"]
        name = task["name"]
        media_ids = task["media_ids"]
        order = task["order"]

        print(f"\n-- Channel #{number}: {name} ({len(media_ids)} items) --")

        if not DRY_RUN:
            conn.execute("BEGIN")
        try:
            ch_id = upsert_channel(conn, number, name)
            coll_id = upsert_collection(conn, f"{name} Collection", media_ids)
            sched_id = upsert_schedule(conn,
                                       f"{name} Schedule", coll_id, order)
            upsert_playout(conn, ch_id, sched_id)
            if not DRY_RUN:
                conn.execute("COMMIT")
            ok_count += 1
        except Exception as exc:
            if not DRY_RUN:
                conn.execute("ROLLBACK")
            print(f"  Error setting up channel '{name}': {exc}")
            fail_count += 1

    # --- Renumber channels sequentially so JF guide rows align cleanly ---
    # Gaps in channel numbers (e.g. 1,2,3,5,6,8,...) confuse Jellyfin's
    # EPG-to-channel mapping in 10.10+ and produce off-by-one symptoms
    # (channel N's row shows channel N-1's programs). We renumber every
    # channel 1..N in current Number order, preserving relative ordering
    # but eliminating gaps.
    if not DRY_RUN:
        renumber_channels_sequential(conn)

    conn.close()
    return ok_count, fail_count


def renumber_channels_sequential(conn) -> int:
    """Rewrite Channel.Number to 1..N in current Number-asc order so the
    M3U + XMLTV output has no gaps. Channel.Id stays untouched, so all
    Playout/Collection/Schedule FKs remain valid -- only the user-visible
    channel number changes.

    Returns the count of channels whose number was changed."""
    rows = conn.execute(
        "SELECT Id, Number, Name FROM Channel ORDER BY Number ASC, Id ASC"
    ).fetchall()
    if not rows:
        return 0

    # Two-phase update to avoid UNIQUE constraint collisions (Number is
    # often indexed unique). First park every row at a temporary high
    # number space, then rewrite to its final sequential value.
    TEMP_OFFSET = 100000
    conn.execute("BEGIN")
    try:
        for (ch_id, _old, _name) in rows:
            conn.execute(
                "UPDATE Channel SET Number = Number + ? WHERE Id = ?",
                (TEMP_OFFSET, ch_id),
            )
        changes = 0
        report = []
        for i, (ch_id, old_num, name) in enumerate(rows, start=1):
            conn.execute(
                "UPDATE Channel SET Number = ? WHERE Id = ?", (i, ch_id),
            )
            if old_num != i:
                changes += 1
                report.append((old_num, i, name))
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise

    if changes:
        print(f"\n-- Renumbered {changes} channel(s) for sequential ordering --")
        # Show first 10 changes so it's auditable but doesn't flood
        for old, new, name in report[:10]:
            print(f"  #{old:>3} -> #{new:<3}  {name}")
        if len(report) > 10:
            print(f"  ... and {len(report) - 10} more")
    else:
        print("\n-- Channels already sequential (1..N), no renumbering needed --")
    return changes


# ─── Main ────────────────────────────────────────────────────────────────────

def main():
    global DRY_RUN

    parser = argparse.ArgumentParser(description="ErsatzTV channel builder")
    parser.add_argument("--dry-run", action="store_true",
                        help="Print what would happen; make no changes")
    parser.add_argument("--discover", action="store_true",
                        help="Show discovered media groups and exit")
    parser.add_argument("--no-restart", action="store_true",
                        help="Skip ErsatzTV restart after DB setup")
    parser.add_argument("--jellyfin-only", action="store_true",
                        help="Only configure Jellyfin tuner/guide")
    parser.add_argument("--install", action="store_true",
                        help="Auto-download ErsatzTV if missing")
    parser.add_argument("--jellyfin-user", default="",
                        help="Jellyfin admin username")
    parser.add_argument("--jellyfin-password", default="",
                        help="Jellyfin admin password")
    parser.add_argument("--auto-shows-min", type=int, default=0,
                        help="Auto-generate a per-show channel for every "
                             "show with at least N episodes (0 = disabled)")
    parser.add_argument("--auto-movies-min", type=int, default=0,
                        help="Auto-generate a per-franchise channel "
                             "(see FRANCHISE_DEFS) when its film count "
                             ">= N (0 = disabled)")
    args = parser.parse_args()

    DRY_RUN = args.dry_run

    print("\nErsatzTV channel-builder")
    print(f"  DB   : {ETV_DB_PATH}")
    print(f"  Host : {ETV_HOST}")
    print(f"  LAN  : {ERSATZTV_LAN}\n")

    if args.jellyfin_only:
        if not args.jellyfin_user:
            print("  Error: --jellyfin-only requires --jellyfin-user "
                  "and --jellyfin-password")
            sys.exit(1)
        if not verify_ersatztv():
            print("\n  Aborting Jellyfin setup -- ErsatzTV is not ready.")
            sys.exit(1)
        configure_jellyfin(args.jellyfin_user, args.jellyfin_password)
        sys.exit(0)

    resolved_exe = ""
    if args.install:
        print("-- Step 0: Verify ErsatzTV installation --")
        resolved_exe = ensure_ersatztv()

    print("\n-- Step 1: Discover media --")
    conn = open_db(ETV_DB_PATH)
    groups = discover_media(conn)
    total = sum(len(v) for v in groups.values())
    print(f"  {len(groups)} unique shows/movies ({total} total MediaItems)")
    conn.close()

    if args.discover:
        print()
        for g, ids in sorted(groups.items(), key=lambda x: -len(x[1])):
            print(f"  {len(ids):4d}  {g}")
        sys.exit(0)

    ok_count, fail_count = build_channels(
        dry_run=DRY_RUN,
        auto_shows_min=args.auto_shows_min,
        auto_movies_min=args.auto_movies_min,
    )

    if not DRY_RUN and not args.no_restart and ok_count > 0:
        print("\n-- Step 3: Restart ErsatzTV (triggers playout builds) --")
        wait_for_idle()
        restart_ersatztv(resolved_exe or ETV_EXE_PATH)
    elif args.no_restart:
        print("\n  (--no-restart: skipping ErsatzTV restart)")
        print("  Go to ErsatzTV -> Playouts and click 'Build' for each playout.")

    if args.jellyfin_user and not DRY_RUN:
        if verify_ersatztv():
            configure_jellyfin(args.jellyfin_user, args.jellyfin_password)
        else:
            print("  Re-run with --jellyfin-only once ErsatzTV is healthy.")

    # Real channel total from the DB (everything ETV will publish), not just
    # the count this run touched. Without this, runs that don't pass
    # --auto-shows-min / --auto-movies-min look like they only built 18
    # channels even though 100+ remain configured from prior runs.
    total_in_db = "?"
    try:
        with sqlite3.connect(ETV_DB_PATH) as _conn:
            total_in_db = _conn.execute(
                "SELECT COUNT(*) FROM Channel"
            ).fetchone()[0]
    except Exception:
        pass

    print("\n" + "-"*55)
    if DRY_RUN:
        print("  Dry run complete -- no changes made.")
    else:
        print("  Channel build complete.")
        print(f"  Channels touched this run : {ok_count}")
        if fail_count:
            print(f"  Channels failed           : {fail_count}")
        print(f"  Channels total in ETV     : {total_in_db}")
    print()
    print(f"  M3U  : {M3U_URL}")
    print(f"  XMLTV: {XMLTV_URL}")
    print("-"*55 + "\n")


if __name__ == "__main__":
    main()
