#!/usr/bin/env python3
"""
bootstrap.py — End-to-end media server setup orchestrator.

12 phases: mount NAS, install Jellyfin, run wizard, add Jellyfin libraries,
create extra user, install ErsatzTV, first-run ErsatzTV (create DB), inject
ErsatzTV LocalLibrary + LibraryPath rows pointing at the NAS, wait for the
scan, build 8 channels, restart so playouts materialize, wire up Live TV.

Idempotent: every phase checks "already done?" before acting, so re-running
is safe. Phase 8 + 9 will NOT restart ErsatzTV if libraries are already
configured — important so a re-run doesn't discard an in-progress scan.

Run as Administrator.
"""
from __future__ import annotations

import argparse
import ctypes
import os
import re
import secrets
import socket
import sqlite3
import string
import subprocess
import sys
import time
import urllib.parse
import webbrowser
from pathlib import Path

import requests
from dotenv import load_dotenv

SCRIPT_DIR = Path(__file__).resolve().parent
load_dotenv(SCRIPT_DIR / ".env")

sys.path.insert(0, str(SCRIPT_DIR))
import full_setup as fs  # noqa: E402


# ─── Config ──────────────────────────────────────────────────────────────────

NAS_UNC_PATH      = os.environ.get("NAS_UNC_PATH", r"\\wdmycloud\Public")
NAS_DRIVE_LETTER  = os.environ.get("NAS_DRIVE_LETTER", "Z:").rstrip("\\/")
NAS_USER          = os.environ.get("NAS_USER", "")
NAS_PASS          = os.environ.get("NAS_PASS", "")

NAS_MOVIES_DIR    = os.environ.get("NAS_MOVIES_DIR", "Movies")
NAS_SHOWS_DIR     = os.environ.get("NAS_SHOWS_DIR", "Shows")
NAS_FITNESS_DIR   = os.environ.get("NAS_FITNESS_DIR", "Fitness")
NAS_STANDUP_DIR   = os.environ.get("NAS_STANDUP_DIR", "Stand Up Comedy")

JELLYFIN_HOST     = os.environ.get("JELLYFIN_HOST", "http://localhost:8096")
JELLYFIN_ADMIN_USER = os.environ.get(
    "JELLYFIN_ADMIN_USER", os.environ.get("USERNAME", "admin"))
JELLYFIN_ADMIN_PASS = os.environ.get("JELLYFIN_ADMIN_PASS", "")
JELLYFIN_EXTRA_USER = os.environ.get("JELLYFIN_EXTRA_USER", "")
JELLYFIN_EXTRA_PASS = os.environ.get("JELLYFIN_EXTRA_PASS", "")
# View-only "media" account for TV/phone clients. Leave USER blank to skip.
JELLYFIN_MEDIA_USER = os.environ.get("JELLYFIN_MEDIA_USER", "")
JELLYFIN_MEDIA_PASS = os.environ.get("JELLYFIN_MEDIA_PASS", "media123")
JELLYFIN_INSTALL_TIMEOUT = int(os.environ.get("JELLYFIN_INSTALL_TIMEOUT", "900"))

ETV_HOST          = fs.ETV_HOST
ETV_DB_PATH       = fs.ETV_DB_PATH
ETV_EXE_PATH      = fs.ETV_EXE_PATH
ETV_WEB_URL       = ETV_HOST


# ─── Utilities ───────────────────────────────────────────────────────────────

def banner(title: str) -> None:
    bar = "═" * 70
    print(f"\n{bar}\n  {title}\n{bar}")


def info(msg: str) -> None: print(f"  {msg}")
def ok(msg: str) -> None: print(f"  ✓ {msg}")
def warn(msg: str) -> None: print(f"  ⚠ {msg}")
def fail(msg: str) -> None: print(f"  ✗ {msg}")


def is_admin() -> bool:
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def run(cmd: list, timeout: int = 60, check: bool = False,
        capture: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(
        cmd, capture_output=capture, text=True, timeout=timeout, check=check)


def gen_password(length: int = 20) -> str:
    alphabet = string.ascii_letters + string.digits + "-_."
    return "".join(secrets.choice(alphabet) for _ in range(length))


def update_env_file(env_path: Path, key: str, value: str) -> None:
    needs_quote = any(c in value for c in (" ", "\t", "#"))
    line = f'{key}={value!r}' if needs_quote else f"{key}={value}"
    if not env_path.exists():
        env_path.write_text(line + "\n", encoding="utf-8")
        return
    lines = env_path.read_text(encoding="utf-8").splitlines()
    replaced = False
    for i, raw in enumerate(lines):
        if raw.lstrip().startswith(f"{key}="):
            lines[i] = line
            replaced = True
            break
    if not replaced:
        lines.append(line)
    env_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _to_unc(path: str) -> str:
    """Translate Z:\\Videos\\Movies → \\\\wdmycloud\\Public\\Videos\\Movies.
    Jellyfin runs as a LocalSystem Windows service which can't see per-user
    drive mappings — UNC is the only path it can resolve."""
    drive_prefix = f"{NAS_DRIVE_LETTER}\\"
    if path.upper().startswith(drive_prefix.upper()):
        rel = path[len(drive_prefix):]
        return f"{NAS_UNC_PATH}\\{rel}"
    return path


# ─── Phase 1: Mount NAS ──────────────────────────────────────────────────────

def is_nas_mounted() -> bool:
    return Path(f"{NAS_DRIVE_LETTER}\\").exists()


def _check_nas_reachable(unc_path: str) -> tuple:
    m = re.match(r"^\\\\([^\\]+)\\", unc_path)
    if not m:
        return (False, "", "", f"Cannot parse UNC path: {unc_path}")
    host = m.group(1)
    try:
        ip = socket.gethostbyname(host)
    except socket.gaierror:
        return (False, host, "", f"Cannot resolve hostname '{host}'.")
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(5)
    try:
        s.connect((ip, 445))
        s.close()
    except Exception as e:
        return (False, host, ip,
                f"Cannot reach SMB 445 on {host} ({ip}): {e}")
    return (True, host, ip, f"{host} ({ip}) reachable on SMB 445")


def mount_nas() -> bool:
    banner(f"Phase 1: Mount NAS at {NAS_DRIVE_LETTER} -> {NAS_UNC_PATH}")
    if is_nas_mounted():
        ok(f"{NAS_DRIVE_LETTER}\\ already accessible — skipping mount")
        return True

    info("Pre-flight: resolving hostname and checking SMB port 445 ...")
    reachable, host, ip, msg = _check_nas_reachable(NAS_UNC_PATH)
    if not reachable:
        fail(f"NAS pre-flight check failed: {msg}")
        return False
    ok(msg)

    cmd = ["net", "use", NAS_DRIVE_LETTER, NAS_UNC_PATH]
    if NAS_USER:
        cmd.extend([NAS_PASS, f"/USER:{NAS_USER}"])
    cmd.append("/PERSISTENT:YES")

    log_cmd = ["net", "use", NAS_DRIVE_LETTER, NAS_UNC_PATH]
    if NAS_USER:
        log_cmd.extend(["<password>", f"/USER:{NAS_USER}"])
    log_cmd.append("/PERSISTENT:YES")
    info("Running: " + " ".join(log_cmd))

    try:
        result = run(cmd, timeout=45)
    except subprocess.TimeoutExpired:
        fail("net use hung > 45s — SMB negotiation never completed.")
        info(f"  Try:  Test-NetConnection {host} -Port 445")
        return False

    if result.returncode == 0:
        time.sleep(1)
        if is_nas_mounted():
            ok(f"NAS mounted at {NAS_DRIVE_LETTER}")
            return True

    err = ((result.stderr or "") + " " + (result.stdout or "")).strip()
    fail(f"net use failed (exit {result.returncode}): {err[:300]}")
    low = err.lower()
    if "already" in low or "1219" in low:
        warn(f"  Drive letter already in use. Try: net use {NAS_DRIVE_LETTER} /delete /yes")
    elif "access" in low or "denied" in low:
        warn(f"  Access denied — check NAS_USER and NAS_PASS in .env")
    return False


# ─── Phase 2: Install Jellyfin ───────────────────────────────────────────────

def find_jellyfin_exe() -> str | None:
    candidates = [
        Path(r"C:\Program Files\Jellyfin\Server\jellyfin.exe"),
        Path(os.environ.get("PROGRAMFILES", r"C:\Program Files"))
            / "Jellyfin" / "Server" / "jellyfin.exe",
    ]
    for c in candidates:
        if c.exists():
            return str(c)
    return None


def wait_for_url(url: str, timeout: int = 120, label: str = "") -> bool:
    info(f"Waiting for {label or url}")
    deadline = time.time() + timeout
    print("    ", end="", flush=True)
    while time.time() < deadline:
        try:
            r = requests.get(url, timeout=3)
            if r.status_code < 500:
                print(" ✓")
                return True
        except Exception:
            pass
        print(".", end="", flush=True)
        time.sleep(2)
    print(" timed out")
    return False


def install_jellyfin() -> bool:
    banner("Phase 2: Install Jellyfin")
    existing = find_jellyfin_exe()
    if existing:
        ok(f"Jellyfin already installed: {existing}")
        return True

    info("Installing via winget (this may take a minute) ...")
    try:
        r = run(
            ["winget", "install", "--id", "Jellyfin.Server",
             "--silent", "--accept-package-agreements",
             "--accept-source-agreements"],
            timeout=JELLYFIN_INSTALL_TIMEOUT, capture=True)
        if r.returncode == 0:
            ok("winget reported successful install")
        else:
            warn(f"winget exit code {r.returncode}")
    except FileNotFoundError:
        warn("winget not found — manual install from jellyfin.org/downloads/server")
    except subprocess.TimeoutExpired:
        fail("winget install timed out")
        return False

    found = find_jellyfin_exe()
    if not found:
        fail("Jellyfin executable not found after install.")
        return False
    ok(f"Jellyfin installed at {found}")

    try:
        r = run(["sc", "query", "JellyfinServer"], timeout=10)
        if "RUNNING" not in (r.stdout or ""):
            info("Starting Jellyfin service ...")
            run(["sc", "start", "JellyfinServer"], timeout=30)
    except Exception:
        pass

    return wait_for_url(f"{JELLYFIN_HOST}/System/Info/Public",
                        timeout=120, label="Jellyfin API")


# ─── Phase 2.5: Network profile + firewall ──────────────────────────────────

def configure_windows_networking() -> None:
    """Flip Wi-Fi to Private (if Public) and add inbound firewall rules for
    Jellyfin 8096/TCP, Jellyfin Discovery 7359/UDP, ErsatzTV 8409/TCP.

    Without this, clients on other LAN devices cannot reach the server. The
    Jellyfin installer doesn't add firewall rules, and Windows often
    misclassifies home Wi-Fi as Public (which blocks inbound by default)."""
    banner("Phase 2.5: Configure Windows networking (firewall + profile)")

    # 1. Reclassify any Public connections as Private. Only safe on a home box —
    # don't do this on a laptop you take to coffee shops without thinking.
    try:
        ps = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             "Get-NetConnectionProfile | Select-Object Name,NetworkCategory "
             "| ConvertTo-Json -Compress"],
            capture_output=True, text=True, timeout=15)
        if ps.returncode == 0 and ps.stdout.strip():
            info(f"Network profiles: {ps.stdout.strip()}")
        # Set any Public profile to Private
        subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             "Get-NetConnectionProfile | Where-Object NetworkCategory -eq 'Public' "
             "| Set-NetConnectionProfile -NetworkCategory Private"],
            capture_output=True, text=True, timeout=15)
        ok("Any Public network profiles set to Private")
    except Exception as e:
        warn(f"  Could not adjust network profile: {e}")
        info("  Continue anyway — clients on the same machine still work.")

    # 2. Idempotently add firewall rules.
    rules = [
        ("Jellyfin HTTP",       "TCP", "8096"),
        ("Jellyfin Discovery",  "UDP", "7359"),
        ("ErsatzTV HTTP",       "TCP", "8409"),
    ]
    for name, proto, port in rules:
        # Skip if already present
        check = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             f"Get-NetFirewallRule -DisplayName '{name}' -ErrorAction SilentlyContinue "
             f"| Select-Object -First 1 -ExpandProperty DisplayName"],
            capture_output=True, text=True, timeout=10)
        if name in (check.stdout or ""):
            ok(f"Firewall rule '{name}' already exists")
            continue
        add = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             f"New-NetFirewallRule -DisplayName '{name}' -Direction Inbound "
             f"-Protocol {proto} -LocalPort {port} -Action Allow "
             f"-Profile Private,Domain | Out-Null"],
            capture_output=True, text=True, timeout=15)
        if add.returncode == 0:
            ok(f"Firewall rule '{name}' added ({proto}/{port} inbound)")
        else:
            warn(f"  Could not add rule '{name}': "
                 f"{(add.stderr or '').strip()[:200]}")


# ─── Phase 3: Jellyfin first-run wizard ──────────────────────────────────────

def jellyfin_is_provisioned() -> bool:
    """Returns True if startup wizard has been completed. /Startup/Configuration
    is POST-only on 10.10.x, so we read StartupWizardCompleted from
    /System/Info/Public instead."""
    try:
        r = requests.get(f"{JELLYFIN_HOST}/System/Info/Public", timeout=5)
        if r.ok:
            return bool(r.json().get("StartupWizardCompleted", False))
        return False
    except Exception:
        return False


def jellyfin_wizard(admin_user: str, admin_pass: str) -> bool:
    banner("Phase 3: Complete Jellyfin first-run wizard")
    if jellyfin_is_provisioned():
        ok("Jellyfin wizard already complete — skipping")
        return True

    info("Step 1/5 — initial configuration")
    r1 = requests.post(
        f"{JELLYFIN_HOST}/Startup/Configuration",
        json={"UICulture": "en-US",
              "MetadataCountryCode": "US",
              "PreferredMetadataLanguage": "en"},
        timeout=15)
    if r1.status_code not in (200, 204):
        fail(f"  /Startup/Configuration -> {r1.status_code}: {r1.text[:200]}")
        return False
    ok("  config saved")

    info("Step 2/5 — initialize first user (GET /Startup/User)")
    try:
        requests.get(f"{JELLYFIN_HOST}/Startup/User", timeout=15)
    except Exception:
        pass

    info(f"Step 3/5 — set admin user '{admin_user}' + password")
    r3 = requests.post(
        f"{JELLYFIN_HOST}/Startup/User",
        json={"Name": admin_user, "Password": admin_pass},
        timeout=15)
    if r3.status_code not in (200, 204):
        fail(f"  POST /Startup/User -> {r3.status_code}: {r3.text[:200]}")
        return False
    ok(f"  admin user '{admin_user}' configured")

    info("Step 4/5 — remote access")
    requests.post(
        f"{JELLYFIN_HOST}/Startup/RemoteAccess",
        json={"EnableRemoteAccess": True,
              "EnableAutomaticPortMapping": False},
        timeout=15)

    info("Step 5/5 — finalize wizard")
    requests.post(f"{JELLYFIN_HOST}/Startup/Complete", timeout=15)
    ok("  wizard complete")

    token = fs.jf_authenticate(admin_user, admin_pass)
    if not token:
        fail("Could not authenticate as new admin — check credentials.")
        return False
    return True


# ─── Phase 4: Jellyfin libraries ─────────────────────────────────────────────

def jellyfin_existing_libraries(token: str) -> list:
    r = fs.jf_call("GET", "/Library/VirtualFolders", token)
    return r or []


def add_jellyfin_library(token: str, name: str, collection_type: str,
                         path: str) -> bool:
    """Create a Jellyfin VirtualFolder. Translates Z:\\ to UNC because the
    Jellyfin Windows service runs as LocalSystem and can't see mapped drives.
    Tries three payload formats — Jellyfin 10.10's controller validation
    rejects some otherwise-valid combinations, so we fall through them."""
    if not Path(path).exists():
        warn(f"  Path does not exist: {path} — skipping '{name}'")
        return False

    service_path = _to_unc(path)
    if service_path != path:
        info(f"  (mapped {path} -> {service_path} for service account)")

    existing = jellyfin_existing_libraries(token)
    if any(lib.get("Name") == name for lib in existing):
        ok(f"  Library '{name}' already exists — skipping")
        return True

    headers = {**fs.jf_auth_header(token), "Content-Type": "application/json"}

    # Attempt 1: paths in query string, no body
    params = {
        "name": name,
        "collectionType": collection_type,
        "refreshLibrary": "true",
        "paths": service_path,
    }
    url = f"{JELLYFIN_HOST}/Library/VirtualFolders?{urllib.parse.urlencode(params)}"
    r = requests.post(url, headers=headers, timeout=30)
    if r.status_code in (200, 204):
        ok(f"  Library '{name}' added -> {service_path}")
        return True
    warn(f"  attempt 1 (query-only): {r.status_code} {(r.text or '')[:200]}")

    # Attempt 2: PathInfos in body
    params2 = {"name": name, "collectionType": collection_type,
               "refreshLibrary": "true"}
    body2 = {"LibraryOptions": {"PathInfos": [{"Path": service_path}]}}
    url2 = f"{JELLYFIN_HOST}/Library/VirtualFolders?{urllib.parse.urlencode(params2)}"
    r2 = requests.post(url2, json=body2, headers=headers, timeout=30)
    if r2.status_code in (200, 204):
        ok(f"  Library '{name}' added (body PathInfos) -> {service_path}")
        return True
    warn(f"  attempt 2 (body PathInfos): {r2.status_code} {(r2.text or '')[:200]}")

    # Attempt 3: full LibraryOptions defaults
    body3 = {
        "LibraryOptions": {
            "Enabled": True,
            "EnablePhotos": True,
            "EnableRealtimeMonitor": True,
            "EnableChapterImageExtraction": False,
            "ExtractChapterImagesDuringLibraryScan": False,
            "EnableInternetProviders": True,
            "SaveLocalMetadata": False,
            "EnableAutomaticSeriesGrouping": False,
            "EnableEmbeddedTitles": False,
            "EnableEmbeddedEpisodeInfos": False,
            "AutomaticRefreshIntervalDays": 30,
            "PreferredMetadataLanguage": "",
            "MetadataCountryCode": "",
            "SeasonZeroDisplayName": "Specials",
            "MetadataSavers": [],
            "DisabledLocalMetadataReaders": [],
            "LocalMetadataReaderOrder": [],
            "DisabledSubtitleFetchers": [],
            "SubtitleFetcherOrder": [],
            "PathInfos": [{"Path": service_path, "NetworkPath": None}],
            "SubtitleDownloadLanguages": [],
            "ImageSavers": [],
            "DisabledImageFetchers": [],
            "ImageFetcherOrder": [],
            "TypeOptions": [],
        }
    }
    r3 = requests.post(url2, json=body3, headers=headers, timeout=30)
    if r3.status_code in (200, 204):
        ok(f"  Library '{name}' added (full body) -> {service_path}")
        return True
    fail(f"  All 3 attempts failed for '{name}':")
    fail(f"    final: {r3.status_code} {(r3.text or '')[:300]}")
    return False


def configure_jellyfin_libraries(token: str) -> None:
    banner("Phase 4: Configure Jellyfin media libraries")
    drive = f"{NAS_DRIVE_LETTER}\\"
    libraries = [
        ("Movies",          "movies",     drive + NAS_MOVIES_DIR),
        ("TV Shows",        "tvshows",    drive + NAS_SHOWS_DIR),
        ("Fitness",         "homevideos", drive + NAS_FITNESS_DIR),
        ("Stand Up Comedy", "homevideos", drive + NAS_STANDUP_DIR),
    ]
    for name, collection_type, path in libraries:
        add_jellyfin_library(token, name, collection_type, path)

    info("Triggering full Jellyfin library scan ...")
    r = requests.post(
        f"{JELLYFIN_HOST}/Library/Refresh",
        headers=fs.jf_auth_header(token), timeout=15)
    if r.status_code in (200, 204):
        ok("  Scan triggered — Jellyfin will index in the background")


# ─── Phase 5: Jellyfin extra user ────────────────────────────────────────────

def create_jellyfin_extra_user(token: str, name: str, password: str) -> None:
    if not name:
        return
    banner(f"Phase 5: Create additional Jellyfin user '{name}'")
    existing = fs.jf_call("GET", "/Users", token) or []
    if any(u.get("Name") == name for u in existing):
        ok(f"User '{name}' already exists — skipping")
        return
    r = requests.post(
        f"{JELLYFIN_HOST}/Users/New",
        json={"Name": name, "Password": password},
        headers={**fs.jf_auth_header(token), "Content-Type": "application/json"},
        timeout=15)
    if r.status_code in (200, 201, 204):
        ok(f"User '{name}' created")
    else:
        fail(f"Create user failed: {r.status_code} {r.text[:200]}")


# ─── Phase 5.4: View-only media user ────────────────────────────────────────

def create_jellyfin_media_user(token: str, name: str, password: str) -> None:
    """Provision (or reconfigure) a non-admin "media" account that can play
    everything + watch Live TV but cannot delete content, manage users, or
    change server settings. The policy is defined by
    tools.create_media_user.build_media_user_policy.

    Idempotent — safe to re-run; will set the policy on an existing user
    of the same name."""
    if not name:
        return
    banner(f"Phase 5.4: View-only media user '{name}'")

    # Reuse the policy logic from tools/create_media_user.py so there's a
    # single source of truth for what "media user" means.
    sys.path.insert(0, str(Path(__file__).parent / "tools"))
    try:
        import create_media_user as cmu
    except ImportError as e:
        fail(f"Could not import tools/create_media_user.py: {e}")
        return

    existing_users = fs.jf_call("GET", "/Users", token) or []
    user = next((u for u in existing_users
                 if (u.get("Name") or "").lower() == name.lower()), None)

    if user is None:
        r = requests.post(
            f"{JELLYFIN_HOST}/Users/New",
            json={"Name": name, "Password": password},
            headers={**fs.jf_auth_header(token),
                     "Content-Type": "application/json"},
            timeout=15)
        if r.status_code not in (200, 201, 204):
            fail(f"Create '{name}' failed: {r.status_code} {r.text[:200]}")
            return
        user = r.json()
        ok(f"User '{name}' created")
    else:
        ok(f"User '{name}' already exists — reusing")

    user_id = user["Id"]
    existing_policy = cmu.fetch_user_policy(token, user_id) or {}
    policy = cmu.build_media_user_policy(existing_policy)
    if cmu.set_user_policy(token, user_id, policy):
        ok(f"Policy applied (no delete, no admin, Live TV enabled)")
    else:
        fail(f"Failed to apply policy for '{name}'")
        return

    issues = cmu.verify_policy_locked_down(cmu.fetch_user_policy(token, user_id) or {})
    if issues:
        for i in issues:
            warn(f"  policy issue: {i}")
    else:
        ok(f"Policy verified")


# ─── Phase 5.5: Defender exclusions ──────────────────────────────────────────

def configure_defender_exclusions() -> None:
    """Pre-emptively exclude ErsatzTV's data + install dirs from Windows
    Defender real-time scanning. Without this, ErsatzTV's RunOnce resource
    extractor races with Defender's scan of the just-extracted
    _background.png, causing 'file in use by another process' on startup and
    a startup loop that can take 10+ minutes to break out of."""
    banner("Phase 5.5: Defender exclusions for ErsatzTV directories")
    paths = [
        os.path.expandvars(r"%LOCALAPPDATA%\ersatztv"),
        str(Path(ETV_EXE_PATH).parent),
    ]
    for p in paths:
        try:
            r = subprocess.run(
                ["powershell", "-NoProfile", "-Command",
                 f"Add-MpPreference -ExclusionPath '{p}' "
                 f"-ErrorAction SilentlyContinue"],
                capture_output=True, text=True, timeout=15)
            if r.returncode == 0:
                ok(f"Defender exclusion added: {p}")
            else:
                warn(f"  Could not add exclusion for {p} "
                     f"(corporate Defender policy may block this; "
                     f"the file lock may still occur)")
        except Exception as e:
            warn(f"  Defender command failed for {p}: {e}")


# ─── Phase 6: Install ErsatzTV ───────────────────────────────────────────────

def install_ersatztv() -> str:
    banner("Phase 6: Install ErsatzTV")
    exe = fs.ensure_ersatztv()
    if not exe:
        fail("ErsatzTV install failed.")
        sys.exit(1)
    return exe


# ─── Phase 7: First-run ErsatzTV ─────────────────────────────────────────────

def first_run_ersatztv(exe: str) -> bool:
    banner("Phase 7: First-run ErsatzTV (create DB schema)")

    if Path(ETV_DB_PATH).exists():
        ok(f"DB already exists: {ETV_DB_PATH} — skipping first-run")
        if not fs.etv_is_running():
            info("Starting ErsatzTV ...")
            subprocess.Popen(
                [exe],
                creationflags=(subprocess.DETACHED_PROCESS |
                               subprocess.CREATE_NEW_PROCESS_GROUP))
            wait_for_url(f"{ETV_HOST}/iptv/channels.m3u",
                         timeout=60, label="ErsatzTV")
        return True

    info(f"Launching {exe}")
    subprocess.Popen(
        [exe],
        creationflags=(subprocess.DETACHED_PROCESS |
                       subprocess.CREATE_NEW_PROCESS_GROUP))

    info("Waiting for ErsatzTV to create its SQLite DB ...")
    print("    ", end="", flush=True)
    db_ready = False
    for _ in range(60):
        time.sleep(2)
        if Path(ETV_DB_PATH).exists():
            print(" ✓")
            ok(f"DB created: {ETV_DB_PATH}")
            db_ready = True
            break
        print(".", end="", flush=True)
    if not db_ready:
        print(" timed out")
        return False

    return wait_for_url(f"{ETV_HOST}/iptv/channels.m3u",
                        timeout=60, label="ErsatzTV HTTP")


# ─── Phase 8: ErsatzTV library injection ─────────────────────────────────────

# ErsatzTV LibraryMediaKind enum (verified against ErsatzTV/legacy source):
#   Movies = 1, Shows = 2, MusicVideos = 3, OtherVideos = 4,
#   Songs = 5, Images = 6, RemoteStreams = 7
ETV_MEDIA_KIND = {
    "Movies":      1,
    "Shows":       2,
    "OtherVideos": 4,
}


def _ersatztv_already_configured(desired: list) -> bool:
    """Every desired library exists AND its path is registered? If so, we can
    skip Phase 8 entirely — critical so a re-run doesn't kill an in-progress
    scan by restarting ErsatzTV."""
    try:
        conn = sqlite3.connect(ETV_DB_PATH)
        conn.row_factory = sqlite3.Row
        for name, _, path in desired:
            lib = conn.execute(
                "SELECT Id FROM Library WHERE Name = ?", (name,)).fetchone()
            if not lib:
                conn.close()
                return False
            lp = conn.execute(
                "SELECT 1 FROM LibraryPath WHERE LibraryId = ? AND Path = ?",
                (lib["Id"], path)).fetchone()
            if not lp:
                conn.close()
                return False
        conn.close()
        return True
    except Exception:
        return False


def configure_ersatztv_library(exe: str) -> bool:
    banner("Phase 8: Configure ErsatzTV library (point at NAS)")

    drive = f"{NAS_DRIVE_LETTER}\\"
    desired = [
        ("Movies",          ETV_MEDIA_KIND["Movies"],      drive + NAS_MOVIES_DIR),
        ("Shows",           ETV_MEDIA_KIND["Shows"],       drive + NAS_SHOWS_DIR),
        ("Fitness",         ETV_MEDIA_KIND["OtherVideos"], drive + NAS_FITNESS_DIR),
        ("Stand Up Comedy", ETV_MEDIA_KIND["OtherVideos"], drive + NAS_STANDUP_DIR),
    ]

    if _ersatztv_already_configured(desired):
        ok("All libraries already configured — skipping injection")
        ok("(ErsatzTV not stopped; any in-progress scan continues uninterrupted)")
        return True

    if fs.etv_is_running():
        info("Stopping ErsatzTV for DB injection ...")
        run(["taskkill", "/F", "/IM", "ErsatzTV.exe"], timeout=15)
        time.sleep(3)

    try:
        conn = sqlite3.connect(ETV_DB_PATH)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")

        ms_row = conn.execute(
            "SELECT Id FROM LocalMediaSource LIMIT 1").fetchone()
        if ms_row:
            media_source_id = ms_row["Id"]
            ok(f"Local media source exists (id={media_source_id})")
        else:
            cur = conn.execute("INSERT INTO LocalMediaSource DEFAULT VALUES")
            media_source_id = cur.lastrowid
            ok(f"Local media source created (id={media_source_id})")

        lib_cols = fs.get_table_cols(conn, "Library")
        local_lib_cols = fs.get_table_cols(conn, "LocalLibrary")
        if not lib_cols or not local_lib_cols:
            warn("Library / LocalLibrary tables not found — falling back to manual.")
            conn.close()
            return _manual_etv_library_prompt(exe, desired)

        info(f"Library cols: {sorted(lib_cols)}")
        info(f"LocalLibrary cols: {sorted(local_lib_cols)}")

        for name, media_kind, path in desired:
            existing = conn.execute(
                "SELECT Id FROM Library WHERE Name = ?", (name,)).fetchone()
            if existing:
                lib_id = existing["Id"]
                ok(f"Library '{name}' (id={lib_id}) — reused")
            else:
                cols = ["Name", "MediaKind", "MediaSourceId"]
                vals = [name, media_kind, media_source_id]
                if "LastScan" in lib_cols:
                    cols.append("LastScan")
                    vals.append(None)
                placeholders = ",".join("?" for _ in vals)
                cur = conn.execute(
                    f"INSERT INTO Library ({','.join(cols)}) "
                    f"VALUES ({placeholders})",
                    vals)
                lib_id = cur.lastrowid

                conn.execute(
                    "INSERT INTO LocalLibrary (Id) VALUES (?)", (lib_id,))
                ok(f"Library '{name}' created (id={lib_id})")

            lp_existing = conn.execute(
                "SELECT Id FROM LibraryPath WHERE LibraryId = ? AND Path = ?",
                (lib_id, path)).fetchone()
            if lp_existing:
                ok(f"  Path '{path}' already linked to '{name}'")
                continue

            lp_cols_avail = fs.get_table_cols(conn, "LibraryPath")
            lp_cols = ["Path", "LibraryId"]
            lp_vals = [path, lib_id]
            for opt_col, opt_val in [
                ("LastScan", None), ("LastFingerprint", None),
            ]:
                if opt_col in lp_cols_avail:
                    lp_cols.append(opt_col)
                    lp_vals.append(opt_val)
            placeholders = ",".join("?" for _ in lp_vals)
            conn.execute(
                f"INSERT INTO LibraryPath ({','.join(lp_cols)}) "
                f"VALUES ({placeholders})",
                lp_vals)
            ok(f"  Path '{path}' linked to '{name}'")

        conn.commit()
        conn.close()
        return True
    except Exception as e:
        fail(f"SQLite injection failed: {e}")
        return _manual_etv_library_prompt(exe, desired)


def _manual_etv_library_prompt(exe: str, desired: list) -> bool:
    info("Starting ErsatzTV so you can configure libraries manually ...")
    if not fs.etv_is_running():
        subprocess.Popen(
            [exe],
            creationflags=(subprocess.DETACHED_PROCESS |
                           subprocess.CREATE_NEW_PROCESS_GROUP))
    wait_for_url(f"{ETV_HOST}/iptv/channels.m3u", timeout=60,
                 label="ErsatzTV web UI")
    try:
        webbrowser.open(ETV_WEB_URL)
    except Exception:
        pass
    print(f"\n  MANUAL: open {ETV_WEB_URL} → Libraries → Add Local Library:")
    for name, kind, path in desired:
        kind_label = {1: "Movie", 2: "Show",
                      4: "Other Video"}.get(kind, "Other Video")
        print(f"    * Name: {name:<20} Kind: {kind_label:<12} Path: {path}")
    input("\n  Press ENTER once all libraries are added and scanned ...")
    return True


# ─── Phase 9: Wait for ErsatzTV scan ─────────────────────────────────────────

def wait_for_media_items(min_items: int = 5, timeout: int = 3600,
                         stable_window: int = 90) -> bool:
    """Poll MediaItem count until it's STABLE for stable_window seconds AND
    >= min_items. ErsatzTV scans incrementally over SMB — exiting on first
    non-zero count snapshots the channel build way too early."""
    info(f"Waiting for ErsatzTV scan (need >= {min_items} items, "
         f"stable {stable_window}s, max wait {timeout//60}m) ...")
    deadline = time.time() + timeout
    last_count = -1
    last_change = time.time()
    print("    ", end="", flush=True)
    while time.time() < deadline:
        try:
            conn = sqlite3.connect(ETV_DB_PATH)
            count = conn.execute(
                "SELECT COUNT(*) FROM MediaItem").fetchone()[0]
            conn.close()
            if count != last_count:
                print(f"\n    MediaItem count: {count}", end="", flush=True)
                last_count = count
                last_change = time.time()
            stable_for = int(time.time() - last_change)
            if last_count >= min_items and stable_for >= stable_window:
                print()
                ok(f"ErsatzTV indexed {last_count} items "
                   f"(stable for {stable_for}s)")
                return True
        except Exception:
            pass
        print(".", end="", flush=True)
        time.sleep(10)
    print(" timed out")
    warn(f"Only {last_count} items indexed after {timeout}s.")
    return False


def restart_and_scan(exe: str) -> bool:
    banner("Phase 9: Ensure ErsatzTV is running and wait for scan")
    if not fs.etv_is_running():
        info("ErsatzTV not running — launching")
        subprocess.Popen(
            [exe],
            creationflags=(subprocess.DETACHED_PROCESS |
                           subprocess.CREATE_NEW_PROCESS_GROUP))
        wait_for_url(f"{ETV_HOST}/iptv/channels.m3u",
                     timeout=60, label="ErsatzTV")
    else:
        info("ErsatzTV is running — won't restart (preserves any in-progress scan)")
    return wait_for_media_items(min_items=5, timeout=3600)


# ─── Phase 10: Channel builder ───────────────────────────────────────────────

def build_channels() -> tuple:
    banner("Phase 10: Build IP channels in ErsatzTV")
    # Honor AUTO_SHOWS_MIN / AUTO_MOVIES_MIN env vars for auto-generated
    # per-show and per-franchise channels. 0 / unset = disabled.
    try:
        auto_shows = int(os.environ.get("AUTO_SHOWS_MIN", "0"))
    except ValueError:
        auto_shows = 0
    try:
        auto_movies = int(os.environ.get("AUTO_MOVIES_MIN", "0"))
    except ValueError:
        auto_movies = 0
    if auto_shows or auto_movies:
        info(f"Auto-channel generation: shows_min={auto_shows}, "
             f"movies_min={auto_movies}")
    return fs.build_channels(
        dry_run=False,
        auto_shows_min=auto_shows,
        auto_movies_min=auto_movies,
    )


# ─── Phase 11: Restart for playouts ──────────────────────────────────────────

def restart_for_playouts(exe: str) -> bool:
    banner("Phase 11: Restart ErsatzTV to materialize playouts")
    fs.wait_for_idle()
    return fs.restart_ersatztv(exe)


# ─── Phase 12: Wire up Live TV ───────────────────────────────────────────────

def wire_up_live_tv(admin_user: str, admin_pass: str) -> bool:
    banner("Phase 12: Wire ErsatzTV M3U + XMLTV into Jellyfin Live TV")
    info("Giving ErsatzTV 30s to settle playouts before adding XMLTV ...")
    time.sleep(30)
    if not fs.verify_ersatztv():
        fail("ErsatzTV not ready — skipping Live TV wire-up.")
        return False
    fs.configure_jellyfin(admin_user, admin_pass)
    return True


# ─── Summary ─────────────────────────────────────────────────────────────────

def print_summary(admin_user: str, admin_pass: str,
                  extra_user: str, extra_pass: str,
                  ok_count: int, fail_count: int) -> None:
    bar = "═" * 70
    print(f"\n{bar}")
    print(f"  Media server bootstrap COMPLETE")
    print(f"{bar}")
    print()
    print(f"  Jellyfin     : {JELLYFIN_HOST}")
    print(f"  ErsatzTV     : {ETV_HOST}")
    print(f"  NAS          : {NAS_DRIVE_LETTER}\\  ({NAS_UNC_PATH})")
    print()
    print(f"  Jellyfin admin   : {admin_user} / {admin_pass}")
    if extra_user:
        print(f"  Jellyfin user    : {extra_user} / {extra_pass}")
    print()
    print(f"  Channels OK      : {ok_count}")
    if fail_count:
        print(f"  Channels failed  : {fail_count}")
    print()
    print(f"  M3U          : {fs.M3U_URL}")
    print(f"  XMLTV        : {fs.XMLTV_URL}")
    print()
    print("  Next:")
    print(f"   1. Browse to {JELLYFIN_HOST} -> log in as '{admin_user}'")
    print( "   2. Live TV -> Guide should show your channels")
    print( "   3. If guide is empty, Dashboard -> Live TV -> Refresh Guide")
    print(f"\n{bar}\n")


# ─── Main ────────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(description="End-to-end media server bootstrap")
    parser.add_argument("--skip-nas", action="store_true",
                        help="Skip NAS mount (already mounted)")
    parser.add_argument("--skip-install", action="store_true",
                        help="Skip Jellyfin + ErsatzTV install")
    parser.add_argument("--skip-libs", action="store_true",
                        help="Skip Jellyfin/ErsatzTV library config")
    parser.add_argument("--skip-wizard", action="store_true",
                        help="Skip Jellyfin first-run wizard")
    parser.add_argument("--resume", action="store_true",
                        help="Skip mount + install + wizard "
                             "(keep libs so retries work)")
    args = parser.parse_args()

    if args.resume:
        args.skip_nas = args.skip_install = True
        args.skip_wizard = True
        # NOTE: --resume keeps libs phase so a failed Jellyfin lib creation
        # gets retried.

    # Auto-init .env from .env.example on first run so a fresh clone really
    # is "one command, done". We only do this when .env is genuinely missing
    # -- we never overwrite an existing one.
    env_file_check = SCRIPT_DIR / ".env"
    env_example    = SCRIPT_DIR / ".env.example"
    if not env_file_check.exists() and env_example.exists():
        import shutil
        shutil.copy2(env_example, env_file_check)
        print(f"  + Created .env from .env.example. Review it if your")
        print(f"    NAS path or library folder names differ from defaults:")
        print(f"      {env_file_check}")
        try:
            new_unc = input(
                f"  NAS UNC path [{NAS_UNC_PATH}]: ").strip()
            if new_unc:
                update_env_file(env_file_check, "NAS_UNC_PATH", new_unc)
                # Reload so the running process sees the new value
                os.environ["NAS_UNC_PATH"] = new_unc
                globals()["NAS_UNC_PATH"] = new_unc
        except EOFError:
            pass  # non-interactive run (CI etc.) -- accept default

    banner("MEDIA SERVER BOOTSTRAP — Jellyfin + ErsatzTV + Live TV")
    print(f"  Workspace          : {SCRIPT_DIR}")
    print(f"  NAS UNC path       : {NAS_UNC_PATH}")
    print(f"  NAS drive letter   : {NAS_DRIVE_LETTER}")
    print(f"  Jellyfin admin     : {JELLYFIN_ADMIN_USER}")
    print(f"  ErsatzTV DB        : {ETV_DB_PATH}")
    print(f"  ErsatzTV exe       : {ETV_EXE_PATH}")
    print(f"  ErsatzTV LAN URL   : {fs.ERSATZTV_LAN}")

    if not args.skip_nas or not args.skip_install:
        if not is_admin():
            fail("This script must be run as Administrator.")
            sys.exit(1)
        ok("Running as Administrator")

    global JELLYFIN_ADMIN_PASS, JELLYFIN_EXTRA_PASS
    env_file = SCRIPT_DIR / ".env"
    if not JELLYFIN_ADMIN_PASS:
        JELLYFIN_ADMIN_PASS = gen_password(20)
        update_env_file(env_file, "JELLYFIN_ADMIN_PASS", JELLYFIN_ADMIN_PASS)
        warn(f"Generated Jellyfin admin password and wrote it to {env_file}")
    if JELLYFIN_EXTRA_USER and not JELLYFIN_EXTRA_PASS:
        JELLYFIN_EXTRA_PASS = gen_password(20)
        update_env_file(env_file, "JELLYFIN_EXTRA_PASS", JELLYFIN_EXTRA_PASS)
        warn(f"Generated Jellyfin extra-user password and wrote it to {env_file}")

    # Phase 1: NAS
    if not args.skip_nas:
        if not mount_nas():
            fail("NAS mount failed — cannot continue.")
            sys.exit(1)
    else:
        info("Skipping NAS mount (--skip-nas)")
        if not is_nas_mounted():
            warn(f"  But {NAS_DRIVE_LETTER}\\ is not accessible.")

    # Phase 2: Install Jellyfin
    if not args.skip_install:
        if not install_jellyfin():
            fail("Jellyfin install failed.")
            sys.exit(1)
    else:
        info("Skipping Jellyfin install (--skip-install)")
        wait_for_url(f"{JELLYFIN_HOST}/System/Info/Public",
                     timeout=60, label="Jellyfin API")

    # Phase 2.5: Network profile + firewall rules (so LAN clients can connect)
    configure_windows_networking()

    # Phase 3: Jellyfin wizard
    if not args.skip_wizard:
        if not jellyfin_wizard(JELLYFIN_ADMIN_USER, JELLYFIN_ADMIN_PASS):
            fail("Jellyfin wizard failed.")
            sys.exit(1)
    else:
        info("Skipping Jellyfin wizard (--skip-wizard)")

    token = fs.jf_authenticate(JELLYFIN_ADMIN_USER, JELLYFIN_ADMIN_PASS)
    if not token:
        fail("Could not authenticate as Jellyfin admin — check .env credentials.")
        sys.exit(1)

    # Phase 4 + 5: Libraries + extra user
    if not args.skip_libs:
        configure_jellyfin_libraries(token)
        if JELLYFIN_EXTRA_USER:
            create_jellyfin_extra_user(token, JELLYFIN_EXTRA_USER,
                                       JELLYFIN_EXTRA_PASS)
        if JELLYFIN_MEDIA_USER:
            create_jellyfin_media_user(token, JELLYFIN_MEDIA_USER,
                                       JELLYFIN_MEDIA_PASS)
    else:
        info("Skipping library / user config (--skip-libs)")

    # Phase 5.5: Defender exclusions (pre-empt the _background.png file lock)
    configure_defender_exclusions()

    # Phase 6: Install ErsatzTV
    if not args.skip_install:
        exe = install_ersatztv()
    else:
        exe = ETV_EXE_PATH
        if not Path(exe).exists():
            fail(f"ErsatzTV exe not found at {exe}.")
            sys.exit(1)

    # Phase 7: First-run ErsatzTV
    if not first_run_ersatztv(exe):
        fail("ErsatzTV did not initialize correctly.")
        sys.exit(1)

    # Phase 8: ErsatzTV libraries (idempotent — skips if already configured)
    if not args.skip_libs:
        if not configure_ersatztv_library(exe):
            fail("ErsatzTV library configuration failed.")
            sys.exit(1)
    else:
        info("Skipping ErsatzTV library config (--skip-libs)")

    # Phase 9: Wai