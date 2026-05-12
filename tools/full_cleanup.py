#!/usr/bin/env python3
r"""
full_cleanup.py — single-command pipeline to apply every reorg + rebuild.

Does in one go:
  1. Reorganize Fitness library into per-program folders     (reorg_fitness)
  2. Reorganize Stand Up Comedy into per-comedian folders    (reorg_standup)
  3. Tuck PDF/JPG/PNG sidecars into per-folder _docs/,
     promote matching art to poster.jpg, delete junk         (cleanup_docs)
  4. Clean up empty folders left behind by the reorgs
  5. Stop ETV, wipe stale PlayoutAnchor + PlayoutItem rows,
     NULL all LastScan timestamps to force a full re-scan
  6. Start ETV, wait for the scan to stabilize
  7. Rebuild channels with --auto-shows-min 10 --auto-movies-min 2

Idempotent — safe to re-run. Each stage prints clear progress + a final
summary. Use --dry-run to preview without making any changes.

Usage:
    python tools\full_cleanup.py
    python tools\full_cleanup.py --dry-run
    python tools\full_cleanup.py --skip-fitness --skip-standup   # just rebuild
"""

import argparse
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

from dotenv import load_dotenv
load_dotenv()

# Force UTF-8 stdout (Windows cp1252 mangles emoji + box chars)
try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass


def _user_home() -> str:
    """Resolve %USERPROFILE% with sane fallback."""
    return os.environ.get("USERPROFILE") or str(Path.home())


ETV_DB_PATH    = os.environ.get("ETV_DB_PATH",
    str(Path(_user_home()) / "AppData" / "Local" / "ersatztv" /
        "ersatztv.sqlite3"))
ETV_EXE_PATH   = os.environ.get("ETV_EXE_PATH",
    str(Path(_user_home()) / "ersatztv" / "ErsatzTV.exe"))
ETV_HOST       = os.environ.get("ETV_HOST", "http://localhost:8409")

# Paths to the helper scripts (relative to repo root)
REPO_ROOT      = Path(__file__).parent.parent
TOOLS          = REPO_ROOT / "tools"
PY             = sys.executable

# NAS paths to reorg
NAS_BASE       = os.environ.get("NAS_CONTAINER_PATH", "Z:\\")
FITNESS_PATH   = (Path(NAS_BASE) / "Videos" / "Fitness").as_posix().replace("/", "\\")
STANDUP_PATH   = (Path(NAS_BASE) / "Videos" / "Stand Up Comedy").as_posix().replace("/", "\\")


def apply_defender_exclusions() -> bool:
    """Add ETV's data + install dirs to Defender's exclusion list so the
    RunOnce resource extractor doesn't race with real-time scanning.

    Returns True if exclusions applied cleanly, False if corporate policy
    blocked them (in which case the user needs to reboot or disable RT
    scan briefly). Idempotent — safe to re-run."""
    paths = [
        os.path.expandvars(r"%LOCALAPPDATA%\ersatztv"),
        str(Path(ETV_EXE_PATH).parent),
    ]
    all_ok = True
    for p in paths:
        try:
            r = subprocess.run(
                ["powershell", "-NoProfile", "-Command",
                 f"Add-MpPreference -ExclusionPath '{p}' "
                 f"-ErrorAction SilentlyContinue"],
                capture_output=True, text=True, timeout=15)
            if r.returncode != 0:
                all_ok = False
        except Exception:
            all_ok = False
    # NOTE: we used to also `Restart-Service WinDefend -Force` here, but
    # modern Win11 has Tamper Protection on by default and that call
    # always fails ("Cannot open WinDefend service"). The exclusion
    # itself does get added, but Defender's running scanner won't
    # release any handle it already grabbed on _background.png from a
    # previous (pre-exclusion) start. The reliable cures for the
    # in-flight file lock are: (a) reboot, or (b) toggle real-time
    # protection off in the Windows Security UI, delete the half-
    # extracted cache, and relaunch ETV. We surface that guidance when
    # ETV fails to come up.
    return all_ok


def tail_etv_log(n: int = 30) -> str:
    """Read the last `n` lines of today's ETV log. Returns a string with
    the lines joined, or a status message if the log doesn't exist."""
    log = (Path(_user_home()) / "AppData" / "Local" / "ersatztv" / "logs" /
           f"ersatztv{time.strftime('%Y%m%d')}.log")
    if not log.exists():
        return f"(no log file at {log})"
    try:
        with open(log, "r", encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
        return "".join(lines[-n:])
    except Exception as e:
        return f"(could not read log: {e})"


def banner(text: str) -> None:
    """Print a section header so progress is easy to scan."""
    print()
    print("=" * 70)
    print(f"  {text}")
    print("=" * 70)


def ok(msg: str)   -> None: print(f"  + {msg}")
def warn(msg: str) -> None: print(f"  ! {msg}")
def fail(msg: str) -> None: print(f"  X {msg}", file=sys.stderr)


def run_subscript(name: str, args: list, dry_run: bool) -> int:
    """Run a tools/ subscript and return its exit code. dry-run skips --apply."""
    script = TOOLS / name
    if not script.exists():
        fail(f"missing: {script}")
        return 2
    cmd = [PY, str(script)] + args
    if not dry_run and "--apply" not in args and name.startswith("reorg_"):
        cmd.append("--apply")
    print(f"  $ {' '.join(cmd)}")
    return subprocess.call(cmd)


def reorg_fitness(dry_run: bool) -> None:
    """Step 1: bin all fitness files into per-program folders."""
    banner("STEP 1/7  Reorg fitness library by program")
    if not Path(FITNESS_PATH).exists():
        warn(f"Fitness path {FITNESS_PATH} not accessible — skipping")
        return
    run_subscript("reorg_fitness.py", [FITNESS_PATH], dry_run)


def reorg_standup(dry_run: bool) -> None:
    """Step 2: bin all stand-up files into per-comedian folders."""
    banner("STEP 2/7  Reorg stand-up library by comedian")
    if not Path(STANDUP_PATH).exists():
        warn(f"Stand-up path {STANDUP_PATH} not accessible — skipping")
        return
    run_subscript("reorg_standup.py", [STANDUP_PATH], dry_run)


def cleanup_docs(dry_run: bool) -> None:
    """Step 3: per-folder docs cleanup + poster promotion across all
    media roots. Tucks PDFs/extra JPGs into ./_docs/, deletes Thumbs.db
    et al, renames <name>.jpg -> poster.jpg where it makes sense.

    This MUST run before cleanup_empty_folders, otherwise folders with
    only docs in them won't be candidates for collapsing (since they're
    technically non-empty until we move the docs)."""
    banner("STEP 3/7  Cleanup docs + promote posters")
    # cleanup_docs.py has its own --apply flag (not --dry-run) so we
    # construct the args manually rather than via run_subscript's
    # auto-append.
    script = TOOLS / "cleanup_docs.py"
    if not script.exists():
        warn(f"missing: {script}")
        return
    cmd = [PY, str(script), "--delete-junk", "--collapse-doc-only"]
    if not dry_run:
        cmd.append("--apply")
    print(f"  $ {' '.join(cmd)}")
    subprocess.call(cmd)


def cleanup_empty_folders(dry_run: bool) -> None:
    """Step 4: bottom-up sweep removing folders with zero files inside.

    Only deletes folders that contain ZERO files of any kind — folders
    holding PDFs, posters, or documentation are left untouched."""
    banner("STEP 4/7  Remove empty post-reorg folders")
    removed = 0
    for root in (FITNESS_PATH, STANDUP_PATH):
        rp = Path(root)
        if not rp.exists():
            continue
        # Bottom-up: walk subdirs deepest-first so we can remove parents
        # after their (now-empty) children are gone.
        all_dirs = []
        for cur, dirs, files in os.walk(rp, topdown=False):
            all_dirs.append(Path(cur))
        for d in all_dirs:
            if d == rp:
                continue
            try:
                if any(d.iterdir()):
                    continue
                if dry_run:
                    ok(f"would remove: {d}")
                else:
                    d.rmdir()
                    ok(f"removed: {d}")
                removed += 1
            except Exception as e:
                warn(f"{d}: {e}")
    if removed == 0:
        ok("no empty folders found")
    else:
        ok(f"total {'would remove' if dry_run else 'removed'}: {removed}")


def etv_is_running() -> bool:
    """Return True if ErsatzTV.exe is currently a running process."""
    try:
        r = subprocess.run(
            ["tasklist", "/FI", "IMAGENAME eq ErsatzTV.exe", "/NH"],
            capture_output=True, text=True, timeout=10)
        return "ErsatzTV.exe" in r.stdout
    except Exception:
        return False


def stop_etv() -> None:
    """taskkill /F /IM ErsatzTV.exe — idempotent."""
    if not etv_is_running():
        ok("ETV not running")
        return
    try:
        subprocess.run(["taskkill", "/F", "/IM", "ErsatzTV.exe"],
                       capture_output=True, text=True, timeout=15)
        ok("ETV stopped")
        time.sleep(4)
    except Exception as e:
        warn(f"taskkill: {e}")


def start_etv() -> None:
    """Spawn ETV detached. Doesn't wait — caller polls for readiness."""
    if etv_is_running():
        ok("ETV already running")
        return
    if not Path(ETV_EXE_PATH).exists():
        fail(f"ETV.exe not at {ETV_EXE_PATH}")
        return
    try:
        subprocess.Popen([ETV_EXE_PATH],
            creationflags=(subprocess.DETACHED_PROCESS |
                           subprocess.CREATE_NEW_PROCESS_GROUP))
        ok("ETV launched")
    except Exception as e:
        fail(f"launch: {e}")


def wait_etv_api(timeout: int = 300) -> bool:
    """Poll /iptv/channels.m3u until ETV responds, up to `timeout` seconds.
    MyCloud + large libraries can take 2-5 min to initialize."""
    import requests
    print(f"  waiting for ETV API (up to {timeout}s)...", end="", flush=True)
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            r = requests.get(f"{ETV_HOST}/iptv/channels.m3u", timeout=3)
            if r.ok:
                print(f" + ({int(time.time()-t0)}s)")
                return True
        except Exception:
            pass
        time.sleep(3)
        print(".", end="", flush=True)
    print(" timed out")
    return False


def reset_etv_state(dry_run: bool) -> None:
    """Step 4: wipe playout state + NULL all LastScan timestamps so ETV
    will fully rebuild + rescan on next startup."""
    banner("STEP 5/7  Reset ETV playout + scan state")
    if not Path(ETV_DB_PATH).exists():
        fail(f"DB not found: {ETV_DB_PATH}")
        return
    if dry_run:
        ok("would DELETE FROM PlayoutAnchor / PlayoutItem")
        ok("would UPDATE LibraryPath SET LastScan = NULL")
        return
    stop_etv()
    conn = sqlite3.connect(ETV_DB_PATH)
    n1 = conn.execute("DELETE FROM PlayoutAnchor").rowcount
    n2 = conn.execute("DELETE FROM PlayoutItem").rowcount
    n3 = conn.execute("UPDATE LibraryPath SET LastScan = NULL").rowcount
    conn.commit()
    conn.close()
    ok(f"DELETE PlayoutAnchor : {n1} row(s)")
    ok(f"DELETE PlayoutItem   : {n2} row(s)")
    ok(f"NULL LibraryPath.LastScan: {n3} row(s)")


def restart_and_wait_for_scan(dry_run: bool) -> None:
    """Step 5: start ETV and wait for MediaItem count to stabilize. ETV
    auto-scans on startup whenever LibraryPath.LastScan is NULL.

    Pre-applies Defender exclusions to avoid the well-known
    _background.png file-lock race that crashes ETV on startup. If ETV
    still fails to come up, tails the log so the error is visible
    instead of silent dots."""
    banner("STEP 6/7  Restart ETV and wait for scan to settle")
    if dry_run:
        ok("would (re-)apply Defender exclusions and restart ETV")
        return

    # (Re-)apply exclusions before launching — these need to be present
    # BEFORE the RunOnce extractor runs, otherwise Defender holds the file
    # handle and the extractor fails.
    print("  applying Defender exclusions for ETV dirs...")
    if apply_defender_exclusions():
        ok("Defender exclusions applied")
    else:
        warn("Defender exclusions failed (corporate policy?) — continuing")

    start_etv()
    if not wait_etv_api(timeout=300):
        warn("ETV API didn't respond — checking log for crash...")
        log = tail_etv_log(30)
        if "in use by another process" in log or "FTL" in log:
            warn("Detected RunOnce / file-lock crash. Retrying after a "
                 "Defender service restart...")
            # Force-kill any lingering process, restart Defender, retry
            stop_etv()
            apply_defender_exclusions()
            time.sleep(8)
            start_etv()
            if wait_etv_api(timeout=300):
                ok("ETV came up on retry")
            else:
                fail("ETV STILL didn't come up. Recent log lines:")
                print(log)
                fail("Defender is holding a stale file handle that "
                     "Add-MpPreference can't release on a Tamper-Protected "
                     "Windows install. Two recovery paths:")
                fail("  A) Reboot Windows. Exclusions take effect at boot, "
                     "before Defender holds anything. Then re-run with "
                     "--skip-fitness --skip-standup --skip-cleanup.")
                fail("  B) Windows Security UI -> Virus & threat protection "
                     "-> Manage settings -> Real-time protection OFF. "
                     "Then: Remove-Item -Recurse -Force "
                     "%LOCALAPPDATA%\\ersatztv\\cache\\resources ; "
                     "relaunch ETV.exe ; re-enable RT protection.")
                return
        else:
            warn("Log doesn't show a known crash signature. Recent log:")
            print(log[-2000:])

    # Now wait for MediaItem count to be stable for 60s (lib scan finished)
    print("  waiting for media scan to stabilize (~5 min on slow NAS)...")
    conn = sqlite3.connect(ETV_DB_PATH)
    last_n = -1
    stable_since = None
    STABLE_FOR = 60
    MAX = 1800
    t0 = time.time()
    while time.time() - t0 < MAX:
        time.sleep(15)
        n = conn.execute("SELECT COUNT(*) FROM MediaItem").fetchone()[0]
        elapsed = int(time.time() - t0)
        if n != last_n:
            stable_since = time.time()
            last_n = n
            print(f"    [{elapsed:>4}s]  MediaItem count = {n} (changed)")
        else:
            stable = int(time.time() - stable_since)
            mark = " (STABLE)" if stable >= STABLE_FOR else f" (stable {stable}s)"
            print(f"    [{elapsed:>4}s]  MediaItem count = {n}{mark}")
            if stable >= STABLE_FOR and n > 0:
                ok(f"scan complete — {n} MediaItem rows")
                conn.close()
                return
    conn.close()
    warn(f"scan didn't stabilize in {MAX}s — continuing anyway")


def rebuild_channels(dry_run: bool) -> None:
    """Step 6: rebuild every channel collection / schedule / playout."""
    banner("STEP 7/7  Rebuild channels")
    cmd = [PY, str(REPO_ROOT / "full_setup.py"),
           "--auto-shows-min", "10",
           "--auto-movies-min", "2"]
    if dry_run:
        cmd.append("--dry-run")
    print(f"  $ {' '.join(cmd)}")
    subprocess.call(cmd)


def summary() -> None:
    """Final post-run snapshot: channel count + a hint about JF refresh."""
    banner("DONE — summary")
    try:
        conn = sqlite3.connect(ETV_DB_PATH)
        ch = conn.execute("SELECT COUNT(*) FROM Channel").fetchone()[0]
        items = conn.execute("SELECT COUNT(*) FROM MediaItem").fetchone()[0]
        conn.close()
        ok(f"Channels in ETV : {ch}")
        ok(f"MediaItems      : {items}")
    except Exception as e:
        warn(f"summary: {e}")
    print()
    print("  Next manual step: open Jellyfin -> Dashboard -> Live TV ->")
    print("  Tuner Devices -> save the M3U tuner once, then Refresh Guide.")
    print("  (JF caches the channel list from the M3U URL and only re-pulls")
    print("   on a Save action.)")


def main() -> int:
    """CLI entry — run the whole pipeline. --dry-run shows what would happen."""
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true",
                    help="Preview everything without making changes")
    ap.add_argument("--skip-fitness",  action="store_true")
    ap.add_argument("--skip-standup",  action="store_true")
    ap.add_argument("--skip-docs",     action="store_true",
                    help="Skip cleanup_docs (poster promotion + sidecar "
                         "tuck-into-_docs + junk-delete)")
    ap.add_argument("--skip-cleanup",  action="store_true")
    ap.add_argument("--skip-rebuild",  action="store_true",
                    help="Skip the channel rebuild at the end")
    args = ap.parse_args()

    print("full_cleanup.py — end-to-end media + channel reset")
    print(f"  Mode       : {'DRY RUN' if args.dry_run else 'APPLY'}")
    print(f"  ETV DB     : {ETV_DB_PATH}")
    print(f"  Fitness    : {FITNESS_PATH}")
    print(f"  Stand Up   : {STANDUP_PATH}")

    if not args.skip_fitness:
        reorg_fitness(args.dry_run)
    if not args.skip_standup:
        reorg_standup(args.dry_run)
    if not args.skip_docs:
        cleanup_docs(args.dry_run)
    if not args.skip_cleanup:
        cleanup_empty_folders(args.dry_run)

    if args.skip_rebuild:
        ok("skipping rebuild (--skip-rebuild)")
    else:
        reset_etv_state(args.dry_run)
        restart_and_wait_for_scan(args.dry_run)
        rebuild_channels(args.dry_run)

    summary()
    return 0


if __name__ == "__main__":
    sys.exit(main())
