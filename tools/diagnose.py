#!/usr/bin/env python3
r"""
diagnose.py — comprehensive health check for the stationmaster stack.

Walks every layer top-to-bottom and reports state + specific fix commands
for each failure. Designed to be the first thing you run when "something
is broken" -- it'll tell you exactly which layer is wrong and what to do.

Layers checked (in order, fail-soft -- keeps going even if one fails):
   1. ENV   : .env exists and has the required keys
   2. NAS   : Z: drive mapped + reachable
   3. FFMPEG: ffmpeg.exe + ffprobe.exe present + libx264 codec available
   4. ETV   : process running, HTTP API up, channel count > 0
   5. ETVDB : SQLite DB present, library config + media items + channels
   6. JFAPI : Jellyfin HTTP API up
   7. JFCFG : tuner + listing provider registered, both pointing at ETV
   8. STREAM: actual byte test — pull channel 1 for 5s, verify >100 KB
   9. EPG   : XMLTV size + Jellyfin program count

Usage:
    python tools\diagnose.py
    python tools\diagnose.py --json     # machine-readable output
    python tools\diagnose.py --fix      # auto-run safe fixes (mount NAS,
                                        # start ETV) — NOT a full repair
"""

import argparse
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

try:
    import requests
except ImportError:
    print("ERROR: 'requests' not installed. Run: pip install -r requirements.txt")
    sys.exit(2)

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass


# --- Config from env (with defaults) ----------------------------------------

def _userhome() -> Path:
    return Path(os.environ.get("USERPROFILE") or str(Path.home()))

def _load_env(path: Path):
    """Cheap .env parser so we don't depend on python-dotenv."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" in line:
            k, v = line.split("=", 1)
            v = v.strip().strip('"').strip("'")
            os.environ.setdefault(k.strip(), v)

REPO_ROOT = Path(__file__).parent.parent
_load_env(REPO_ROOT / ".env")

ETV_HOST    = os.environ.get("ETV_HOST", "http://localhost:8409")
JF_HOST     = os.environ.get("JELLYFIN_HOST", "http://localhost:8096")
JF_ETV_URL  = os.environ.get("JF_ETV_URL", "http://localhost:8409")
ETV_DB_PATH = os.environ.get("ETV_DB_PATH",
                str(_userhome() / "AppData" / "Local" / "ersatztv" /
                    "ersatztv.sqlite3"))
ETV_EXE     = os.environ.get("ETV_EXE_PATH",
                str(_userhome() / "ersatztv" / "ErsatzTV.exe"))
NAS_DRIVE   = os.environ.get("NAS_DRIVE_LETTER", "Z:").rstrip("\\")
NAS_UNC     = os.environ.get("NAS_UNC_PATH", "")
JF_USER     = os.environ.get("JELLYFIN_ADMIN_USER", "")
JF_PASS     = os.environ.get("JELLYFIN_ADMIN_PASS", "")


# --- Pretty output ----------------------------------------------------------

C_OK    = "\033[32m"
C_WARN  = "\033[33m"
C_FAIL  = "\033[31m"
C_DIM   = "\033[2m"
C_BOLD  = "\033[1m"
C_RESET = "\033[0m"

# Disable color if stdout isn't a tty (piped to file, etc.)
if not sys.stdout.isatty():
    C_OK = C_WARN = C_FAIL = C_DIM = C_BOLD = C_RESET = ""


class Result:
    def __init__(self, layer, status, message, fix=None, detail=None):
        self.layer   = layer    # short key, e.g. "ETV"
        self.status  = status   # "ok" | "warn" | "fail" | "skip"
        self.message = message
        self.fix     = fix      # one-line shell command to fix it
        self.detail  = detail   # multi-line context

    def to_dict(self):
        return {"layer": self.layer, "status": self.status,
                "message": self.message, "fix": self.fix,
                "detail": self.detail}

    def render(self):
        icon = {"ok": "+", "warn": "!", "fail": "X", "skip": "."}[self.status]
        color = {"ok": C_OK, "warn": C_WARN,
                 "fail": C_FAIL, "skip": C_DIM}[self.status]
        line = f"  {color}[{icon}] {self.layer:<8s}{C_RESET}  {self.message}"
        print(line)
        if self.detail:
            for d in self.detail.splitlines():
                print(f"  {C_DIM}             {d}{C_RESET}")
        if self.fix and self.status in ("fail", "warn"):
            print(f"  {C_DIM}      try:{C_RESET}   {self.fix}")


results = []
def emit(r: Result):
    results.append(r)
    r.render()


# --- Layer 1: ENV -----------------------------------------------------------

def check_env():
    env_path = REPO_ROOT / ".env"
    if not env_path.exists():
        emit(Result("ENV", "fail",
            ".env file not found",
            fix="Copy .env.example to .env and fill in NAS_UNC_PATH",
            detail=f"expected at: {env_path}"))
        return
    missing = []
    for k in ("NAS_UNC_PATH", "JELLYFIN_ADMIN_USER"):
        if not os.environ.get(k):
            missing.append(k)
    if missing:
        emit(Result("ENV", "warn",
            f"missing keys in .env: {', '.join(missing)}",
            fix=f"Edit {env_path} and set: {', '.join(missing)}"))
        return
    emit(Result("ENV", "ok", f".env loaded ({env_path})"))


# --- Layer 2: NAS -----------------------------------------------------------

def check_nas():
    if not Path(f"{NAS_DRIVE}\\").exists():
        emit(Result("NAS", "fail",
            f"drive {NAS_DRIVE} not mounted",
            fix=f"net use {NAS_DRIVE} {NAS_UNC} /PERSISTENT:YES"))
        return
    # Spot-check: can we list it?
    try:
        items = list(Path(f"{NAS_DRIVE}\\").iterdir())[:3]
        emit(Result("NAS", "ok",
            f"{NAS_DRIVE} mounted, accessible ({len(items)} top-level entries visible)"))
    except Exception as e:
        emit(Result("NAS", "fail",
            f"{NAS_DRIVE} mounted but unreadable: {e}",
            fix=f"net use {NAS_DRIVE} /delete /yes && net use {NAS_DRIVE} {NAS_UNC} /PERSISTENT:YES"))


# --- Layer 3: FFMPEG --------------------------------------------------------

def check_ffmpeg():
    # ETV bundles its own ffmpeg, check that location first
    ff_candidates = [
        Path(ETV_EXE).parent / "ffmpeg.exe",
        Path(ETV_EXE).parent / "bin" / "ffmpeg.exe",
    ]
    ff = next((str(c) for c in ff_candidates if c.exists()), None)
    if not ff:
        ff = shutil.which("ffmpeg") or shutil.which("ffmpeg.exe")
    if not ff:
        emit(Result("FFMPEG", "fail",
            "ffmpeg not found",
            fix="winget install --id Gyan.FFmpeg",
            detail=f"checked: {[str(c) for c in ff_candidates]}, PATH"))
        return
    # Probe for libx264
    try:
        r = subprocess.run([ff, "-hide_banner", "-codecs"],
                           capture_output=True, text=True, timeout=15)
        if "libx264" in (r.stdout or "") + (r.stderr or ""):
            emit(Result("FFMPEG", "ok",
                f"ffmpeg present + libx264 available",
                detail=f"path: {ff}"))
        else:
            emit(Result("FFMPEG", "fail",
                "ffmpeg present but libx264 missing — streams will fail",
                fix="Replace with Gyan.FFmpeg or BtbN nightly (full build)"))
    except Exception as e:
        emit(Result("FFMPEG", "warn",
            f"could not probe ffmpeg: {e}"))


# --- Layer 4: ETV process + API ---------------------------------------------

def check_etv_process():
    try:
        r = subprocess.run(["tasklist", "/FI", "IMAGENAME eq ErsatzTV.exe", "/NH"],
                           capture_output=True, text=True, timeout=10)
        if "ErsatzTV.exe" in r.stdout:
            emit(Result("ETV", "ok", "process running"))
            return True
        else:
            emit(Result("ETV", "fail",
                "ErsatzTV.exe not running",
                fix=f'Start-Process "{ETV_EXE}"'))
            return False
    except Exception as e:
        emit(Result("ETV", "warn", f"tasklist failed: {e}"))
        return False


def check_etv_api():
    try:
        r = requests.get(f"{ETV_HOST}/iptv/channels.m3u", timeout=5)
        if r.status_code != 200:
            emit(Result("ETVAPI", "fail",
                f"GET /iptv/channels.m3u returned {r.status_code}",
                fix="Check ErsatzTV log for startup errors"))
            return
        body = r.text if isinstance(r.text, str) else r.content.decode('utf-8', errors='replace')
        n_chans = sum(1 for line in body.split("\n") if line.startswith("#EXTINF"))
        if n_chans == 0:
            emit(Result("ETVAPI", "warn",
                "API up but M3U has 0 channels",
                fix="python full_setup.py --auto-shows-min 10 --auto-movies-min 2 --jellyfin-user $USER --jellyfin-password $PASS"))
        else:
            emit(Result("ETVAPI", "ok", f"API up, {n_chans} channels in M3U"))
    except requests.exceptions.ConnectionError:
        emit(Result("ETVAPI", "fail",
            f"cannot connect to {ETV_HOST}",
            fix=f'Start-Process "{ETV_EXE}"; Start-Sleep 30'))
    except Exception as e:
        emit(Result("ETVAPI", "fail", f"API check failed: {e}"))


# --- Layer 5: ETV DB --------------------------------------------------------

def check_etv_db():
    if not Path(ETV_DB_PATH).exists():
        emit(Result("ETVDB", "fail",
            f"ETV SQLite DB missing at {ETV_DB_PATH}",
            fix="python tools\\factory_reset.py --yes --jf-user $USER --jf-pass $PASS"))
        return
    try:
        conn = sqlite3.connect(ETV_DB_PATH)
        n_libs    = conn.execute("SELECT COUNT(*) FROM Library").fetchone()[0]
        n_paths   = conn.execute("SELECT COUNT(*) FROM LibraryPath").fetchone()[0]
        n_media   = conn.execute("SELECT COUNT(*) FROM MediaItem").fetchone()[0]
        n_chans   = conn.execute("SELECT COUNT(*) FROM Channel").fetchone()[0]
        n_playout = conn.execute("SELECT COUNT(*) FROM PlayoutItem").fetchone()[0]
        conn.close()
    except Exception as e:
        emit(Result("ETVDB", "fail",
            f"DB read failed: {e}",
            fix="ETV may be mid-write. Wait 30s and retry. If persists, factory_reset.py"))
        return

    if n_libs == 0 or n_paths == 0:
        emit(Result("ETVDB", "fail",
            f"DB has no libraries configured ({n_libs} libs / {n_paths} paths)",
            fix="python tools\\factory_reset.py --yes --jf-user $USER --jf-pass $PASS"))
        return
    if n_media == 0:
        emit(Result("ETVDB", "warn",
            f"DB has libraries but 0 MediaItems — scan hasn't run yet",
            fix="Open ETV UI -> Media Sources -> click Scan on each library"))
        return
    if n_chans == 0:
        emit(Result("ETVDB", "warn",
            f"{n_media} media items but 0 channels built",
            fix="python full_setup.py --auto-shows-min 10 --auto-movies-min 2 --jellyfin-user $USER --jellyfin-password $PASS"))
        return
    if n_playout == 0:
        emit(Result("ETVDB", "warn",
            f"{n_chans} channels but 0 playout items (playouts not computed yet)",
            fix="Restart ETV and wait 5 minutes for background playout build",
            detail=f"libraries={n_libs}, paths={n_paths}, media={n_media}, channels={n_chans}"))
        return
    emit(Result("ETVDB", "ok",
        f"healthy: {n_libs} libraries, {n_paths} paths, {n_media} media items, "
        f"{n_chans} channels, {n_playout} playout items"))


# --- Layer 6: JF API --------------------------------------------------------

def check_jf_api():
    try:
        r = requests.get(f"{JF_HOST}/System/Info/Public", timeout=5)
        if r.status_code == 200:
            ver = r.json().get("Version", "?")
            emit(Result("JFAPI", "ok", f"Jellyfin up, version {ver}"))
            return True
    except requests.exceptions.ConnectionError:
        emit(Result("JFAPI", "fail",
            f"cannot connect to {JF_HOST}",
            fix="Open Jellyfin from Start Menu, OR: Restart-Service Jellyfin -Force"))
        return False
    except Exception as e:
        emit(Result("JFAPI", "fail", f"JF check failed: {e}"))
        return False
    emit(Result("JFAPI", "fail", f"unexpected status: {r.status_code}"))
    return False


def jf_login():
    if not JF_USER or not JF_PASS:
        return None
    try:
        r = requests.post(
            f"{JF_HOST}/Users/AuthenticateByName",
            headers={"X-Emby-Authorization":
                'MediaBrowser Client="diagnose", Device="diagnose", '
                'DeviceId="diagnose", Version="1"'},
            json={"Username": JF_USER, "Pw": JF_PASS},
            timeout=10)
        if r.status_code == 200:
            return r.json()["AccessToken"]
    except Exception:
        pass
    return None


# --- Layer 7: JF tuner / provider config ------------------------------------

def check_jf_config(token):
    if not token:
        emit(Result("JFCFG", "skip",
            "could not authenticate to JF (creds missing or wrong)",
            fix="Set JELLYFIN_ADMIN_USER + JELLYFIN_ADMIN_PASS in .env"))
        return
    try:
        cfg = requests.get(
            f"{JF_HOST}/System/Configuration/livetv",
            headers={"X-Emby-Token": token}, timeout=10).json()
    except Exception as e:
        emit(Result("JFCFG", "fail", f"could not read livetv config: {e}"))
        return

    tuners = [t for t in (cfg.get("TunerHosts") or [])
              if "/iptv/channels.m3u" in (t.get("Url", "") or "").lower()]
    provs = [p for p in (cfg.get("ListingProviders") or [])
             if "/iptv/xmltv.xml" in ((p.get("Path") or p.get("Url") or "").lower())]

    if not tuners:
        emit(Result("JFCFG", "fail",
            "no M3U tuner registered in JF",
            fix="python full_setup.py --jellyfin-user $USER --jellyfin-password $PASS"))
    elif len(tuners) > 1:
        emit(Result("JFCFG", "warn",
            f"{len(tuners)} duplicate ETV tuners (expected 1)",
            fix=f"python tools\\jf_cleanup_dups.py --apply --user {JF_USER} --password {JF_PASS}"))
    else:
        t = tuners[0]
        url = t.get("Url", "")
        # Warn if pointing at LAN IP (will break on DHCP rotation)
        if "192." in url or "10." in url or "172." in url:
            emit(Result("JFCFG", "warn",
                f"tuner pointing at LAN IP {url} — fragile if DHCP rotates",
                fix="Re-run full_setup.py to switch to localhost"))
        else:
            tc = t.get("TunerCount", "?")
            emit(Result("JFCFG", "ok",
                f"tuner: {url} (TunerCount={tc})"))

    if not provs:
        emit(Result("JFEPG", "fail",
            "no XMLTV listing provider in JF",
            fix="python full_setup.py --jellyfin-user $USER --jellyfin-password $PASS"))
    elif len(provs) > 1:
        emit(Result("JFEPG", "warn",
            f"{len(provs)} duplicate XMLTV providers (expected 1)",
            fix=f"python tools\\jf_cleanup_dups.py --apply --user {JF_USER} --password {JF_PASS}"))
    else:
        p = provs[0]
        u = p.get("Path") or p.get("Url") or ""
        emit(Result("JFEPG", "ok", f"provider: {u}"))


# --- Layer 8: stream test ---------------------------------------------------

def check_stream():
    # Grab the first stream URL from the M3U
    try:
        m3u = requests.get(f"{ETV_HOST}/iptv/channels.m3u", timeout=5).text
        if isinstance(m3u, bytes):
            m3u = m3u.decode("utf-8", errors="replace")
    except Exception as e:
        emit(Result("STREAM", "skip", f"could not fetch M3U: {e}"))
        return

    stream_url = next((ln.strip() for ln in m3u.splitlines()
                       if ln.strip().startswith("http")), None)
    if not stream_url:
        emit(Result("STREAM", "skip", "no stream URL in M3U"))
        return

    # Pull for 5 seconds, count bytes
    try:
        total = 0
        with requests.get(stream_url, stream=True, timeout=8) as resp:
            if resp.status_code != 200:
                emit(Result("STREAM", "fail",
                    f"stream HTTP {resp.status_code} from {stream_url}",
                    fix="Check ETV log for the actual error"))
                return
            ct = resp.headers.get("Content-Type", "")
            t_end = time.time() + 5
            for chunk in resp.iter_content(chunk_size=8192):
                total += len(chunk) if chunk else 0
                if time.time() > t_end:
                    break
        kbps = int(total / 5 / 1024)
        if total < 1024:
            emit(Result("STREAM", "fail",
                f"only {total} bytes in 5s — FFmpeg or playout broken",
                fix="Check ETV log for ffmpeg errors. Likely a corrupt source file at head of playout.",
                detail=f"URL: {stream_url}\nContent-Type: {ct}"))
        elif total < 100 * 1024:
            emit(Result("STREAM", "warn",
                f"only {total} bytes in 5s ({kbps} KB/s) — stream weak",
                detail=f"URL: {stream_url}\nContent-Type: {ct}"))
        else:
            emit(Result("STREAM", "ok",
                f"streaming at ~{kbps} KB/s ({total} bytes/5s)",
                detail=f"URL: {stream_url}\nContent-Type: {ct}"))
    except Exception as e:
        emit(Result("STREAM", "fail",
            f"stream request failed: {e}",
            fix=f'Test directly: curl.exe -v -m 5 "{stream_url}"'))


# --- Layer 9: EPG -----------------------------------------------------------

def check_epg(token):
    # XMLTV size
    try:
        r = requests.get(f"{ETV_HOST}/iptv/xmltv.xml", timeout=10)
        xmltv_bytes = len(r.content)
    except Exception as e:
        emit(Result("EPG", "skip", f"could not fetch XMLTV: {e}"))
        return
    if xmltv_bytes < 1024:
        emit(Result("EPG", "warn",
            f"XMLTV is only {xmltv_bytes} bytes — playouts not built yet",
            fix="Wait 10-30 min after ETV restart for background playout build"))
    elif xmltv_bytes < 100 * 1024:
        emit(Result("EPG", "warn",
            f"XMLTV is {xmltv_bytes} bytes — incomplete or low channel count"))
    else:
        emit(Result("EPG", "ok",
            f"XMLTV {xmltv_bytes:,} bytes ({int(xmltv_bytes/1024)} KB)"))

    # JF program count (only meaningful if auth succeeded)
    if token:
        try:
            p = requests.post(f"{JF_HOST}/LiveTv/Programs",
                headers={"X-Emby-Token": token, "Content-Type": "application/json"},
                json={}, timeout=10).json()
            n_prog = p.get("TotalRecordCount", 0)
            if n_prog == 0:
                emit(Result("JFEPG", "warn",
                    "JF has 0 programs imported from XMLTV",
                    fix="Trigger 'Refresh Guide' task in JF Dashboard -> Scheduled Tasks"))
            else:
                emit(Result("JFEPG", "ok",
                    f"JF has {n_prog} EPG programs"))
        except Exception as e:
            emit(Result("JFEPG", "warn", f"could not query JF programs: {e}"))


# --- Main -------------------------------------------------------------------

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", action="store_true",
                    help="Output machine-readable JSON instead of human-readable")
    ap.add_argument("--fix", action="store_true",
                    help="Auto-run safe fixes: mount NAS, start ETV. Does NOT touch the DB or JF config.")
    args = ap.parse_args()

    if not args.json:
        print(f"{C_BOLD}stationmaster diagnose{C_RESET}")
        print(f"  Repo : {REPO_ROOT}")
        print(f"  ETV  : {ETV_HOST}")
        print(f"  JF   : {JF_HOST}")
        print()

    # Layer 1
    check_env()
    # Layer 2 — auto-fix can mount NAS
    if args.fix and not Path(f"{NAS_DRIVE}\\").exists() and NAS_UNC:
        print(f"  [fix] mounting {NAS_DRIVE} -> {NAS_UNC}")
        subprocess.run(["net", "use", NAS_DRIVE, "/delete", "/yes"],
                       capture_output=True)
        subprocess.run(["net", "use", NAS_DRIVE, NAS_UNC, "/PERSISTENT:YES"],
                       capture_output=True)
    check_nas()
    # Layer 3
    check_ffmpeg()
    # Layer 4 — auto-fix can start ETV
    etv_running = check_etv_process()
    if args.fix and not etv_running and Path(ETV_EXE).exists():
        print(f"  [fix] launching {ETV_EXE}")
        subprocess.Popen([ETV_EXE],
            creationflags=(subprocess.DETACHED_PROCESS |
                           subprocess.CREATE_NEW_PROCESS_GROUP),
            cwd=str(Path(ETV_EXE).parent))
        time.sleep(20)
    check_etv_api()
    # Layer 5
    check_etv_db()
    # Layer 6
    jf_up = check_jf_api()
    # Layer 7
    token = jf_login() if jf_up else None
    if jf_up:
        check_jf_config(token)
    # Layer 8
    check_stream()
    # Layer 9
    check_epg(token)

    # Summary
    n_ok   = sum(1 for r in results if r.status == "ok")
    n_warn = sum(1 for r in results if r.status == "warn")
    n_fail = sum(1 for r in results if r.status == "fail")
    n_skip = sum(1 for r in results if r.status == "skip")

    if args.json:
        print(json.dumps({
            "summary": {"ok": n_ok, "warn": n_warn, "fail": n_fail, "skip": n_skip},
            "results": [r.to_dict() for r in results],
        }, indent=2))
    else:
        print()
        print(f"{C_BOLD}Summary:{C_RESET}  "
              f"{C_OK}{n_ok} ok{C_RESET}  "
              f"{C_WARN}{n_warn} warn{C_RESET}  "
              f"{C_FAIL}{n_fail} fail{C_RESET}  "
              f"{C_DIM}{n_skip} skip{C_RESET}")
        if n_fail == 0 and n_warn == 0:
            print(f"{C_OK}Stack is healthy.{C_RESET}")
        elif n_fail == 0:
            print(f"{C_WARN}Stack is functional but has warnings. "
                  f"Address the 'try:' lines above if symptoms persist.{C_RESET}")
        else:
            print(f"{C_FAIL}Stack has failures. "
                  f"Follow the 'try:' fix commands above in order.{C_RESET}")

    return 0 if n_fail == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
