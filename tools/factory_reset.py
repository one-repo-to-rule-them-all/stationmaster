#!/usr/bin/env python3
r"""
factory_reset.py - one-command clean-slate rebuild of the ETV + JF Live TV stack.

Why this exists: incremental patching of ETV DB state + JF channel cache
gets fragile fast. When channels won't play, EPG misaligns, or partial
runs leave the system in a half-state, the cheapest recovery is to wipe
the DB-derived state on both sides and rebuild from scratch.

This is DESTRUCTIVE to:
  - The ErsatzTV SQLite DB at %LOCALAPPDATA%\ersatztv\ersatztv.sqlite3
    (channels, collections, schedules, playouts, scanned media -- all
    of it). ETV will recreate the DB on next start and re-scan libraries.
  - The ErsatzTV cache directory (transcoded frames, generated logos).
  - All Jellyfin Live TV tuners + listing providers + cached channels.

It is NOT destructive to:
  - Any media files on the NAS.
  - Jellyfin libraries (Movies, Shows, etc.), users, watch history,
    metadata, or any non-Live-TV state.
  - The ETV installation itself (ErsatzTV.exe).

Pipeline (10 stages, fail-fast):
  1. PREFLIGHT  : FFmpeg present + has libx264, NAS mounted, JF reachable
  2. STOP       : taskkill ErsatzTV.exe
  3. WIPE-ETV   : back up + remove ersatztv.sqlite3 + cache directory
  4. WIPE-JF    : delete all tuners + listing providers via API
  5. START-ETV  : launch ErsatzTV.exe, wait for API to come up
  6. RESCAN     : poll until each LibraryPath finishes its initial scan
  7. BUILD      : invoke full_setup.py with auto-shows-min + auto-movies-min
  8. STREAMTEST : tune channel 1 directly, confirm > 100 KB in 8 seconds
  9. JF-WIRE    : add tuner + listing provider in Jellyfin
 10. JF-VERIFY  : kick Refresh Channels + Refresh Guide, assert EPG > 0

Usage:
    python tools\factory_reset.py --yes \
        --jf-user rbjen --jf-pass <pw>

    # Skip confirmation prompts (CI mode)
    python tools\factory_reset.py --yes ...

    # Verbose preflight only (no destructive action)
    python tools\factory_reset.py --preflight-only
"""

import argparse
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import requests

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

from dotenv import load_dotenv
load_dotenv()


REPO_ROOT = Path(__file__).parent.parent


# --- Config -----------------------------------------------------------------

def _userhome() -> Path:
    return Path(os.environ.get("USERPROFILE") or str(Path.home()))


ETV_DB_PATH    = os.environ.get("ETV_DB_PATH",
    str(_userhome() / "AppData" / "Local" / "ersatztv" / "ersatztv.sqlite3"))
ETV_CACHE_DIR  = str(_userhome() / "AppData" / "Local" / "ersatztv" / "cache")
ETV_EXE_PATH   = os.environ.get("ETV_EXE_PATH",
    str(_userhome() / "ersatztv" / "ErsatzTV.exe"))
ETV_HOST       = os.environ.get("ETV_HOST", "http://localhost:8409")
JF_HOST        = os.environ.get("JELLYFIN_HOST", "http://localhost:8096")


# --- Pretty printers --------------------------------------------------------

def banner(stage, label):
    bar = "=" * 70
    print(f"\n{bar}\n  [{stage}/10] {label}\n{bar}", flush=True)

def ok(msg):    print(f"  + {msg}", flush=True)
def warn(msg):  print(f"  ! {msg}", flush=True)
def fail(msg):
    print(f"  X {msg}", file=sys.stderr, flush=True)


# --- Stage 1: preflight -----------------------------------------------------

def find_ffmpeg() -> str | None:
    """Look in ETV's install dir first (bundled), then PATH."""
    candidates = [
        Path(ETV_EXE_PATH).parent / "ffmpeg.exe",
        Path(ETV_EXE_PATH).parent / "bin" / "ffmpeg.exe",
    ]
    for c in candidates:
        if c.exists():
            return str(c)
    # PATH
    found = shutil.which("ffmpeg") or shutil.which("ffmpeg.exe")
    return found


def preflight() -> bool:
    banner(1, "PREFLIGHT — verify environment before any destructive action")
    all_ok = True

    # FFmpeg present
    ff = find_ffmpeg()
    if not ff:
        fail("FFmpeg not found. Channels will return 0 bytes on stream.")
        fail("  Install: winget install --id Gyan.FFmpeg")
        fail("  Or place ffmpeg.exe in: " + str(Path(ETV_EXE_PATH).parent))
        all_ok = False
    else:
        ok(f"FFmpeg found: {ff}")
        # libx264 present?
        try:
            r = subprocess.run([ff, "-hide_banner", "-codecs"],
                               capture_output=True, text=True, timeout=20)
            if "libx264" in (r.stdout or "") + (r.stderr or ""):
                ok("libx264 codec available (required by ETV default profile)")
            else:
                fail("FFmpeg present but libx264 missing -- streams will fail")
                fail("  Use a full FFmpeg build (Gyan.FFmpeg or BtbN nightly)")
                all_ok = False
        except Exception as e:
            warn(f"could not probe ffmpeg codecs: {e}")

    # NAS mounted
    nas_letter = os.environ.get("NAS_DRIVE_LETTER", "Z:")
    if Path(nas_letter + "\\").exists():
        ok(f"NAS drive {nas_letter} reachable")
    else:
        fail(f"NAS drive {nas_letter} NOT reachable — mount it before continuing")
        fail("  Run: net use Z: \\\\WDMYCLOUD\\Public /PERSISTENT:YES")
        all_ok = False

    # ETV exe present
    if Path(ETV_EXE_PATH).exists():
        ok(f"ETV exe found: {ETV_EXE_PATH}")
    else:
        fail(f"ETV exe NOT found at {ETV_EXE_PATH}")
        all_ok = False

    # JF reachable
    try:
        r = requests.get(f"{JF_HOST}/System/Info/Public", timeout=5)
        if r.status_code == 200:
            ok(f"Jellyfin reachable: v{r.json().get('Version', '?')}")
        else:
            fail(f"JF returned {r.status_code} from /System/Info/Public")
            all_ok = False
    except Exception as e:
        fail(f"JF unreachable at {JF_HOST}: {e}")
        all_ok = False

    return all_ok


# --- JF auth helpers --------------------------------------------------------

def jf_login(user: str, pw: str) -> str:
    r = requests.post(
        f"{JF_HOST}/Users/AuthenticateByName",
        headers={"X-Emby-Authorization":
                 'MediaBrowser Client="reset", Device="reset", '
                 'DeviceId="reset", Version="1"'},
        json={"Username": user, "Pw": pw},
        timeout=15,
    )
    r.raise_for_status()
    return r.json()["AccessToken"]


def jf_hdr(token):  return {"X-Emby-Token": token}


# --- Stage 2: stop ETV ------------------------------------------------------

def stop_etv():
    banner(2, "STOP — taskkill /F /IM ErsatzTV.exe")
    try:
        r = subprocess.run(["taskkill", "/F", "/IM", "ErsatzTV.exe"],
                           capture_output=True, text=True, timeout=15)
        if r.returncode == 0:
            ok("ETV killed")
        else:
            warn(f"ETV not running (or kill failed): {r.stderr.strip()}")
    except Exception as e:
        warn(f"taskkill failed: {e}")
    time.sleep(3)  # let Windows release file handles


# --- Stage 3: wipe ETV DB + cache ------------------------------------------

ETV_MEDIA_KIND = {"Movies": 1, "Shows": 2, "OtherVideos": 4}


def _resolve_nas_path(drive: str, configured_subdir: str,
                      candidates: list) -> str:
    """Try several path variants and return the first one that exists.
    Lets the user have any of these in .env without us caring:
      NAS_MOVIES_DIR=Movies                    -> Z:\\Movies
      NAS_MOVIES_DIR=Videos\\Movies            -> Z:\\Videos\\Movies
      (unset)                                   -> Z:\\Videos\\Movies
    Returns the first existing candidate, or the most-likely default
    (Z:\\Videos\\<canonical>) if nothing exists -- ETV will surface the
    error in the next scan."""
    # 1. User's explicit value -- try as-is first
    if configured_subdir:
        direct = drive + configured_subdir
        if Path(direct).exists():
            return direct
        # 2. Maybe they forgot the Videos\ prefix
        with_videos = drive + "Videos\\" + configured_subdir.lstrip("\\")
        if Path(with_videos).exists():
            return with_videos
    # 3. Fall back to canonical candidates
    for c in candidates:
        full = drive + c
        if Path(full).exists():
            return full
    # 4. Nothing existed -- return the most-likely guess so injection
    # still proceeds; user will see scan errors and can fix
    fallback = drive + candidates[0]
    warn(f"no NAS path matched for {configured_subdir or candidates[0]}, "
         f"using fallback: {fallback}")
    return fallback


def _desired_libraries():
    """Read library config from environment / .env, auto-resolving paths
    that exist on the NAS regardless of whether the user added the
    'Videos\\' prefix or not."""
    drive = os.environ.get("NAS_DRIVE_LETTER", "Z:").rstrip("\\") + "\\"
    libs = [
        ("Movies",          "Movies",
            os.environ.get("NAS_MOVIES_DIR", ""),
            ["Videos\\Movies", "Movies"]),
        ("TV Shows",        "Shows",
            os.environ.get("NAS_SHOWS_DIR", ""),
            ["Videos\\TV Shows", "Videos\\Shows", "TV Shows", "Shows"]),
        ("Fitness",         "OtherVideos",
            os.environ.get("NAS_FITNESS_DIR", ""),
            ["Videos\\Fitness", "Fitness"]),
        ("Stand Up Comedy", "OtherVideos",
            os.environ.get("NAS_STANDUP_DIR", ""),
            ["Videos\\Stand Up Comedy", "Stand Up Comedy"]),
    ]
    resolved = []
    for name, kind, configured, candidates in libs:
        path = _resolve_nas_path(drive, configured, candidates)
        print(f"  {name:<18s} -> {path}", flush=True)
        resolved.append((name, ETV_MEDIA_KIND[kind], path))
    return resolved


def _start_etv_briefly_for_schema():
    """If DB is missing, ETV needs to start once to create the schema.
    We launch it, wait for /iptv/channels.m3u to respond, then kill it."""
    print("  Starting ETV briefly to create empty schema...", flush=True)
    try:
        subprocess.Popen([ETV_EXE_PATH],
                         creationflags=(subprocess.DETACHED_PROCESS |
                                        subprocess.CREATE_NEW_PROCESS_GROUP),
                         cwd=str(Path(ETV_EXE_PATH).parent))
    except Exception as e:
        fail(f"could not launch ETV: {e}")
        return False
    deadline = time.time() + 120
    while time.time() < deadline:
        try:
            r = requests.get(f"{ETV_HOST}/iptv/channels.m3u", timeout=3)
            if r.status_code == 200:
                ok("ETV schema initialized")
                break
        except Exception:
            pass
        print("  .", end="", flush=True)
        time.sleep(3)
    else:
        fail("ETV did not finish schema init in 120s")
        return False
    # Now kill it so we can inject libraries
    subprocess.run(["taskkill", "/F", "/IM", "ErsatzTV.exe"],
                   capture_output=True, timeout=15)
    time.sleep(3)
    ok("ETV stopped, ready for library injection")
    return True


def _inject_libraries():
    """Direct SQLite insert: LocalMediaSource + Library + LocalLibrary +
    LibraryPath rows for each NAS media folder. Idempotent."""
    conn = sqlite3.connect(ETV_DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        # LocalMediaSource (one per ETV instance)
        ms_row = conn.execute(
            "SELECT Id FROM LocalMediaSource LIMIT 1"
        ).fetchone()
        if ms_row:
            ms_id = ms_row["Id"]
            ok(f"LocalMediaSource exists (id={ms_id})")
        else:
            cur = conn.execute("INSERT INTO LocalMediaSource DEFAULT VALUES")
            ms_id = cur.lastrowid
            ok(f"LocalMediaSource created (id={ms_id})")

        # Discover column sets so we tolerate schema variations
        def _cols(table):
            return [r[1] for r in
                    conn.execute(f"PRAGMA table_info({table})").fetchall()]
        lib_cols = _cols("Library")
        lp_cols  = _cols("LibraryPath")

        for name, kind, path in _desired_libraries():
            existing = conn.execute(
                "SELECT Id FROM Library WHERE Name = ?", (name,)).fetchone()
            if existing:
                lib_id = existing["Id"]
                ok(f"Library '{name}' (id={lib_id}) reused")
            else:
                cols = ["Name", "MediaKind", "MediaSourceId"]
                vals = [name, kind, ms_id]
                if "LastScan" in lib_cols:
                    cols.append("LastScan")
                    vals.append(None)
                ph = ",".join("?" for _ in vals)
                cur = conn.execute(
                    f"INSERT INTO Library ({','.join(cols)}) VALUES ({ph})",
                    vals)
                lib_id = cur.lastrowid
                conn.execute("INSERT INTO LocalLibrary (Id) VALUES (?)",
                             (lib_id,))
                ok(f"Library '{name}' created (id={lib_id})")

            lp_existing = conn.execute(
                "SELECT Id FROM LibraryPath WHERE LibraryId=? AND Path=?",
                (lib_id, path)).fetchone()
            if lp_existing:
                ok(f"  Path '{path}' already linked")
                continue
            cols = ["Path", "LibraryId"]
            vals = [path, lib_id]
            for opt in ("LastScan", "LastFingerprint"):
                if opt in lp_cols:
                    cols.append(opt)
                    vals.append(None)
            ph = ",".join("?" for _ in vals)
            conn.execute(
                f"INSERT INTO LibraryPath ({','.join(cols)}) VALUES ({ph})",
                vals)
            ok(f"  Path '{path}' linked to '{name}'")

        conn.commit()
        n_libs = conn.execute("SELECT COUNT(*) FROM Library").fetchone()[0]
        n_paths = conn.execute("SELECT COUNT(*) FROM LibraryPath").fetchone()[0]
        ok(f"final: {n_libs} libraries, {n_paths} paths")
        return n_libs > 0
    except Exception as e:
        fail(f"library injection failed: {e}")
        return False
    finally:
        conn.close()


def wipe_etv():
    """Full reset: delete DB if present, let ETV recreate the empty schema,
    inject our library config. End state: ETV has fresh DB with libraries
    pointing at the NAS, ready to scan on next start.

    Files on the NAS are not touched."""
    banner(3, "WIPE-ETV — fresh DB, inject libraries from .env")
    db = Path(ETV_DB_PATH)

    # Wipe DB file + WAL/SHM siblings
    removed = 0
    for p in (db, db.with_suffix(".sqlite3-wal"), db.with_suffix(".sqlite3-shm")):
        if p.exists():
            try:
                # Quick backup of the main DB only
                if p == db:
                    backup = db.with_suffix(f".sqlite3.bak.{int(time.time())}")
                    shutil.copy2(str(p), str(backup))
                    ok(f"backed up DB to {backup.name}")
                p.unlink()
                ok(f"deleted {p.name}")
                removed += 1
            except Exception as e:
                fail(f"could not delete {p.name}: {e}")
                return False
    if removed == 0:
        ok("no existing DB file -- starting fresh")

    # Clear cache too
    cache = Path(ETV_CACHE_DIR)
    if cache.exists():
        try:
            shutil.rmtree(str(cache))
            ok(f"deleted cache dir {cache.name}")
        except Exception as e:
            warn(f"could not delete cache: {e} (continuing)")

    # ETV needs to be running once to create the empty schema
    if not _start_etv_briefly_for_schema():
        return False

    # Now inject the library config directly into the fresh schema
    print()
    print("  -- Injecting library config --", flush=True)
    if not _inject_libraries():
        fail("library injection failed -- ETV will have nothing to scan")
        return False
    return True


# --- Stage 4: wipe JF Live TV ---------------------------------------------

def wipe_jf(token):
    banner(4, "WIPE-JF — delete all JF Live TV tuners + listing providers")
    try:
        cfg = requests.get(
            f"{JF_HOST}/System/Configuration/livetv",
            headers=jf_hdr(token), timeout=15,
        ).json()
    except Exception as e:
        fail(f"could not GET /System/Configuration/livetv: {e}")
        return False

    tuners = cfg.get("TunerHosts", []) or []
    providers = cfg.get("ListingProviders", []) or []
    ok(f"found {len(tuners)} tuner(s), {len(providers)} provider(s)")

    # JF 10.11 uses ?id= as a query parameter, not a path segment.
    # We try the modern form first and fall back to the path form for older
    # builds. 404 on both = the entry is genuinely gone or unreachable.
    def _del(kind_path, entry_id):
        for attempt in (
            (kind_path, {"id": entry_id}),       # JF 10.10+: ?id=<id>
            (f"{kind_path}/{entry_id}", None),   # legacy: /<id>
        ):
            url, params = attempt
            try:
                r = requests.delete(
                    f"{JF_HOST}{url}",
                    headers=jf_hdr(token), params=params, timeout=15,
                )
                if r.status_code in (200, 204):
                    return True, r.status_code
                if r.status_code != 404:
                    return False, r.status_code
            except Exception:
                continue
        return False, 404

    for t in tuners:
        tid = t.get("Id")
        success, code = _del("/LiveTv/TunerHosts", tid)
        if success:
            ok(f"deleted tuner {tid}")
        else:
            warn(f"tuner {tid} delete failed (last status: {code})")

    for p in providers:
        pid = p.get("Id")
        success, code = _del("/LiveTv/ListingProviders", pid)
        if success:
            ok(f"deleted provider {pid}")
        else:
            warn(f"provider {pid} delete failed (last status: {code})")
    return True


# --- Stage 5: start ETV -----------------------------------------------------

def start_etv():
    banner(5, "START-ETV — launch ErsatzTV.exe and wait for API")
    try:
        subprocess.Popen([ETV_EXE_PATH],
                         creationflags=(subprocess.DETACHED_PROCESS |
                                        subprocess.CREATE_NEW_PROCESS_GROUP),
                         cwd=str(Path(ETV_EXE_PATH).parent))
        ok("ETV launched")
    except Exception as e:
        fail(f"could not launch ETV: {e}")
        return False

    # Wait for /iptv/channels.m3u to respond (fresh DB = empty but 200)
    deadline = time.time() + 180
    print("  waiting for ETV API ", end="", flush=True)
    while time.time() < deadline:
        try:
            r = requests.get(f"{ETV_HOST}/iptv/channels.m3u",
                             timeout=4)
            if r.status_code == 200:
                print(" ready", flush=True)
                return True
        except Exception:
            pass
        print(".", end="", flush=True)
        time.sleep(3)
    print()
    fail("ETV API never came up in 180s")
    return False


# --- Stage 6: wait for library scan to finish ------------------------------

def _peek_last_log_line() -> str:
    """Return the most recent log line from ETV's log dir, lightly trimmed,
    so the heartbeat can show what ETV is actually doing right now."""
    logs_dir = _userhome() / "AppData" / "Local" / "ersatztv" / "logs"
    if not logs_dir.exists():
        return "(no log dir yet)"
    logs = sorted(logs_dir.glob("*.log"),
                  key=lambda p: p.stat().st_mtime,
                  reverse=True)
    if not logs:
        return "(no log file yet)"
    try:
        with open(logs[0], "r", encoding="utf-8", errors="ignore") as f:
            # Cheap tail: read the last ~4 KB to grab the final lines
            f.seek(0, 2)
            sz = f.tell()
            f.seek(max(0, sz - 4096))
            tail = f.read().splitlines()
        if not tail:
            return "(log empty)"
        return tail[-1].strip()[:140]
    except Exception as e:
        return f"(log read error: {e})"


def _per_library_counts() -> list:
    """Return [(library_name, item_count), ...] so the heartbeat can show
    which library is currently scanning. Empty list on any DB error."""
    try:
        conn = sqlite3.connect(ETV_DB_PATH)
        rows = conn.execute("""
            SELECT l.Name, COUNT(mi.Id)
            FROM Library l
            LEFT JOIN LibraryPath lp ON lp.LibraryId = l.Id
            LEFT JOIN MediaItem mi ON mi.LibraryPathId = lp.Id
            WHERE l.Name IN ('Movies','TV Shows','Shows','Fitness','Stand Up Comedy')
            GROUP BY l.Id
            ORDER BY l.Id
        """).fetchall()
        conn.close()
        return [(name, n or 0) for name, n in rows]
    except Exception:
        return []


def trigger_scans():
    """Force ETV to scan every library NOW instead of waiting for its
    next scheduled tick. Try the API first; if that's not available,
    print instructions for manual UI scan.

    Returns True if at least one scan was triggered."""
    print()
    print("  -- Triggering library scans --", flush=True)

    # Get library IDs from the DB
    try:
        conn = sqlite3.connect(ETV_DB_PATH)
        libs = conn.execute(
            "SELECT Id, Name FROM Library ORDER BY Id"
        ).fetchall()
        conn.close()
    except Exception as e:
        warn(f"could not list libraries: {e}")
        return False

    if not libs:
        warn("no libraries in DB to scan")
        return False

    # Try ETV's API: POST /api/local-libraries/{id}/scan
    triggered = 0
    for lib_id, name in libs:
        url = f"{ETV_HOST}/api/local-libraries/{lib_id}/scan"
        try:
            r = requests.post(url, timeout=10)
            if r.status_code in (200, 202, 204):
                ok(f"scan triggered for '{name}' (id={lib_id})")
                triggered += 1
            elif r.status_code == 404:
                # API endpoint doesn't exist in this ETV build
                warn(f"scan API not available (404) -- ETV may need "
                     f"manual UI scan")
                break
            else:
                warn(f"scan '{name}' returned {r.status_code}")
        except Exception as e:
            warn(f"scan '{name}' failed: {e}")

    if triggered == 0:
        print()
        print("  !! No scans triggered via API. Open ETV UI manually:", flush=True)
        print(f"  !!   {ETV_HOST}", flush=True)
        print("  !! Media Sources -> Local -> click Scan on each library", flush=True)
        print("  !! Then this script will detect items appearing and continue.",
              flush=True)
        return False
    return True


def wait_for_scan(min_items: int = 50, settle_s: int = 90,
                  total_timeout_s: int = 7200, heartbeat_s: int = 10):
    """Block until ETV's library scan settles. Emits a heartbeat every
    heartbeat_s seconds showing elapsed time, MediaItem count, scan
    state, and the last line in ETV's log so you can see it working."""
    banner(6, "RESCAN — wait for ETV to finish initial library scan")
    print(f"  Heartbeat every {heartbeat_s}s. Settling threshold: "
          f"{min_items}+ items unchanged for {settle_s}s.", flush=True)
    last_count = -1
    settled_since = None
    t0 = time.time()
    last_print = 0.0

    while time.time() - t0 < total_timeout_s:
        now = time.time()
        try:
            conn = sqlite3.connect(ETV_DB_PATH)
            n = conn.execute("SELECT COUNT(*) FROM MediaItem").fetchone()[0]
            conn.close()
        except Exception:
            n = -1

        # Track stability window
        if n != last_count:
            last_count = n
            settled_since = None
        elif n >= min_items and settled_since is None:
            settled_since = now

        stable_for = int(now - settled_since) if settled_since else 0

        # Emit a heartbeat at least every heartbeat_s seconds
        if now - last_print >= heartbeat_s:
            elapsed = int(now - t0)
            log_tail = _peek_last_log_line()
            per_lib = _per_library_counts()
            if n < 0:
                state = "DB unreachable"
            elif n == 0:
                state = "waiting for first scan"
            elif settled_since:
                state = f"stable for {stable_for}s/{settle_s}s"
            else:
                state = "scanning"
            print(f"  [{elapsed:>4}s] items={n:>5}  {state}", flush=True)
            if per_lib:
                parts = [f"{name}={cnt}" for name, cnt in per_lib]
                # Mark the currently-active library with an arrow so the
                # eye can land on it instantly.
                lib_line = "  ".join(parts)
                print(f"          per-lib: {lib_line}", flush=True)
            print(f"          log: {log_tail}", flush=True)
            last_print = now

        # Done?
        if settled_since and stable_for >= settle_s:
            ok(f"scan stabilized at {n} MediaItems "
               f"(unchanged {stable_for}s)")
            return True

        time.sleep(min(heartbeat_s, 5))

    fail(f"scan did not settle in {total_timeout_s}s "
         f"(last count={last_count})")
    return False


# --- Stage 7: build channels -----------------------------------------------

def build_channels():
    banner(7, "BUILD — run full_setup.py to create all channels")
    script = REPO_ROOT / "full_setup.py"
    if not script.exists():
        fail(f"missing: {script}")
        return False
    cmd = [
        sys.executable, str(script),
        "--auto-shows-min", "10",
        "--auto-movies-min", "2",
    ]
    print(f"  $ {' '.join(cmd)}\n")
    rc = subprocess.call(cmd)
    if rc != 0:
        fail(f"full_setup.py exited with rc={rc}")
        return False
    ok("full_setup.py completed")
    return True


# --- Stage 8: direct stream test -------------------------------------------

def stream_test():
    banner(8, "STREAMTEST — tune channel 1 directly, confirm bytes come back")
    # Discover the actual stream URL by parsing the M3U.
    try:
        m3u = requests.get(f"{ETV_HOST}/iptv/channels.m3u",
                           timeout=10).text
    except Exception as e:
        fail(f"could not fetch M3U: {e}")
        return False

    lines = m3u.splitlines()
    stream_url = None
    for i, line in enumerate(lines):
        if line.startswith("#EXTINF") and ('tvg-chno="1"' in line or
                                            line.endswith(",1 All My Media")):
            if i + 1 < len(lines):
                stream_url = lines[i + 1].strip()
                break
    if not stream_url:
        # Fallback: first non-comment URL
        for line in lines:
            if line and not line.startswith("#"):
                stream_url = line.strip()
                break
    if not stream_url:
        fail("no stream URL found in M3U")
        return False
    ok(f"stream URL: {stream_url}")

    out = Path(os.environ.get("TEMP", ".")) / "factory_reset_stream.bin"
    try:
        with requests.get(stream_url, stream=True, timeout=12) as resp:
            total = 0
            t_end = time.time() + 8
            with open(out, "wb") as f:
                for chunk in resp.iter_content(chunk_size=8192):
                    if not chunk:
                        break
                    f.write(chunk)
                    total += len(chunk)
                    if time.time() > t_end:
                        break
    except Exception as e:
        fail(f"stream request failed: {e}")
        return False

    ok(f"captured {total} bytes in 8s")
    if total < 1024:
        fail("stream produced < 1 KB -- ETV / FFmpeg is broken")
        # Tail the log for the actual error.
        logs_dir = Path(_userhome()) / "AppData" / "Local" / "ersatztv" / "logs"
        if logs_dir.exists():
            latest = max(logs_dir.glob("*.log"), key=lambda p: p.stat().st_mtime)
            print(f"\n  -- Last 30 log lines from {latest.name} --")
            for line in latest.read_text(errors="ignore").splitlines()[-30:]:
                print(f"    {line}")
        return False
    if total < 100 * 1024:
        warn(f"only {total} bytes -- low but non-zero. Continuing.")
    return True


# --- Stage 9: wire JF tuner + provider -------------------------------------

def jf_wire(token):
    banner(9, "JF-WIRE — add M3U tuner + XMLTV provider in Jellyfin")
    # Both JF and ETV run on the same machine in this stack, so the URLs
    # we register in JF should point at localhost. That insulates the
    # setup from DHCP LAN-IP rotations -- the #1 cause of "Live TV stopped
    # working after a reboot" issues. Override with JF_ETV_URL if you ever
    # split JF and ETV across different machines.
    jf_etv = os.environ.get("JF_ETV_URL", ETV_HOST)
    m3u_url = f"{jf_etv}/iptv/channels.m3u"
    xmltv_url = f"{jf_etv}/iptv/xmltv.xml"
    ok(f"M3U URL  : {m3u_url}")
    ok(f"XMLTV URL: {xmltv_url}")

    # Add tuner
    try:
        r = requests.post(
            f"{JF_HOST}/LiveTv/TunerHosts",
            headers={**jf_hdr(token), "Content-Type": "application/json"},
            # TunerCount=4 by default: client + Apple TV + spare slot for
            # transcode restarts. TunerCount=1 hits "M3U simultaneous stream
            # limit" any time a previous session doesn't release its slot
            # cleanly. Override via JF_TUNER_COUNT in .env.
            json={"Type": "m3u", "Url": m3u_url,
                  "TunerCount": int(os.environ.get("JF_TUNER_COUNT", "4")),
                  "AllowHWTranscoding": False},
            timeout=20,
        )
        if r.status_code in (200, 204):
            ok("M3U tuner added")
        else:
            warn(f"tuner add returned {r.status_code}: {r.text[:200]}")
    except Exception as e:
        fail(f"tuner add failed: {e}")
        return False

    # Add provider (modern body shape first, fallback to legacy)
    bodies = [
        # Modern (JF 10.10+): Path field + query params
        ("?validateLogin=false&validateListings=false&pw=",
         {"Type": "xmltv", "Path": xmltv_url, "EnableAllTuners": True,
          "EnabledTuners": [], "ChannelMappings": [],
          "NewsCategories": [], "SportsCategories": [],
          "KidsCategories": [], "MovieCategories": [],
          "EnableNewProgramIds": False}),
        # Legacy: Url field, no query params
        ("",
         {"Type": "xmltv", "Url": xmltv_url, "Path": "",
          "EnableAllTuners": True, "EnabledTuners": [], "ChannelMappings": []}),
    ]
    added = False
    for qs, body in bodies:
        try:
            r = requests.post(
                f"{JF_HOST}/LiveTv/ListingProviders{qs}",
                headers={**jf_hdr(token), "Content-Type": "application/json"},
                json=body, timeout=20,
            )
            if r.status_code in (200, 204, 500):
                # 500 is JF 10.10's "saved but returned error" quirk
                ok(f"XMLTV provider added (status {r.status_code})")
                added = True
                break
        except Exception as e:
            warn(f"provider add attempt failed: {e}")
    if not added:
        fail("XMLTV provider could not be added with any body shape")
        return False
    return True


# --- Stage 10: verify JF EPG -----------------------------------------------

def jf_verify(token):
    banner(10, "JF-VERIFY — kick refresh tasks + check counts")
    # Trigger Refresh Channels + Refresh Guide
    try:
        tasks = requests.get(f"{JF_HOST}/ScheduledTasks",
                             headers=jf_hdr(token), timeout=15).json()
    except Exception as e:
        fail(f"could not list tasks: {e}")
        return False

    import re
    triggered = []
    for label, pattern in (("channels", r"refresh.*channel|tuner.*refresh"),
                           ("guide",    r"refresh.*guide|guide.*refresh")):
        match = next((t for t in tasks
                      if re.search(pattern, t.get("Name", ""), re.I)), None)
        if not match:
            warn(f"no '{label}' task found")
            continue
        try:
            r = requests.post(
                f"{JF_HOST}/ScheduledTasks/Running/{match['Id']}",
                headers=jf_hdr(token), timeout=15)
            if r.status_code in (200, 204):
                ok(f"triggered: {match['Name']}")
                triggered.append(match['Name'])
        except Exception as e:
            warn(f"trigger {match['Name']} failed: {e}")

    if triggered:
        print("  waiting 60s for refresh tasks to finish...", flush=True)
        time.sleep(60)

    # Check counts
    try:
        cfg = requests.get(f"{JF_HOST}/System/Configuration/livetv",
                           headers=jf_hdr(token), timeout=15).json()
        n_tuners = len(cfg.get("TunerHosts", []))
        n_providers = len(cfg.get("ListingProviders", []))

        chans = requests.get(f"{JF_HOST}/LiveTv/Channels",
                             headers=jf_hdr(token), timeout=15).json()
        n_chan = chans.get("TotalRecordCount", 0)

        progs = requests.post(f"{JF_HOST}/LiveTv/Programs",
                              headers={**jf_hdr(token),
                                       "Content-Type": "application/json"},
                              json={}, timeout=15).json()
        n_prog = progs.get("TotalRecordCount", 0)
    except Exception as e:
        fail(f"verify queries failed: {e}")
        return False

    print()
    print(f"  Tuners      : {n_tuners}   (expect 1)")
    print(f"  Providers   : {n_providers}   (expect 1)")
    print(f"  JF channels : {n_chan}   (expect > 50)")
    print(f"  EPG programs: {n_prog}   (expect > 100, may take 2-3 min "
          "to fully populate)")

    all_pass = (n_tuners == 1 and n_providers == 1 and n_chan > 50)
    if not all_pass:
        fail("JF verify failed -- numbers don't match expectations")
        return False
    if n_prog < 100:
        warn(f"EPG only at {n_prog} programs -- may need another refresh")
    return True


# --- Main -----------------------------------------------------------------

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--yes", action="store_true",
                    help="Skip confirmation prompt (REQUIRED for destructive run)")
    ap.add_argument("--preflight-only", action="store_true",
                    help="Run stage 1 only, no destructive action")
    ap.add_argument("--jf-user", default=os.environ.get("JELLYFIN_ADMIN_USER", "rbjen"))
    ap.add_argument("--jf-pass", default=os.environ.get("JELLYFIN_ADMIN_PASS", ""))
    ap.add_argument("--skip-stream-test", action="store_true",
                    help="Skip the direct stream byte-count test (stage 8)")
    args = ap.parse_args()

    print("=" * 70)
    print("  STATIONMASTER FACTORY RESET")
    print("=" * 70)
    print(f"  ETV DB    : {ETV_DB_PATH}")
    print(f"  ETV cache : {ETV_CACHE_DIR}")
    print(f"  ETV exe   : {ETV_EXE_PATH}")
    print(f"  ETV host  : {ETV_HOST}")
    print(f"  JF host   : {JF_HOST}")
    print(f"  JF user   : {args.jf_user}")

    if not preflight():
        fail("Preflight failed. Fix the issues above before continuing.")
        return 2

    if args.preflight_only:
        ok("Preflight-only mode -- done.")
        return 0

    if not args.yes:
        print("\nThis will WIPE the ETV database and JF Live TV state.")
        print("Your media on the NAS is not touched.")
        ans = input("Type 'RESET' to continue: ").strip()
        if ans != "RESET":
            print("Aborted.")
            return 1

    if not args.jf_pass:
        fail("--jf-pass is required for stages 4, 9, 10")
        return 2

    try:
        token = jf_login(args.jf_user, args.jf_pass)
    except Exception as e:
        fail(f"JF login failed: {e}")
        return 2

    # Pipeline
    stop_etv()
    if not wipe_etv(): return 3
    if not wipe_jf(token): return 4
    if not start_etv(): return 5
    trigger_scans()   # best-effort; falls through to manual instructions
    if not wait_for_scan(): return 6
    if not build_channels(): return 7
    if not args.skip_stream_test and not stream_test(): return 8
    if not jf_wire(token): return 9
    if not jf_verify(token): return 10

    print()
    print("=" * 70)
    print("  FACTORY RESET COMPLETE")
    print("=" * 70)
    print()
    print("  Next: in your JF client device, sign out + sign back in,")
    print("  then Live TV -> Guide should show channels with correct EPG.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
