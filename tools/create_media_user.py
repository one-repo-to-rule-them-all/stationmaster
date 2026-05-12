#!/usr/bin/env python3
r"""
create_media_user.py — provision a view-only "media" account in Jellyfin.

What this is:
  A standalone helper that creates (or reconfigures, if it already exists) a
  Jellyfin user whose policy is:

    - Can sign in and play every library
    - Can use Live TV (watch channels, see the guide)
    - Can NOT delete content from any folder
    - Can NOT manage Live TV, schedules, server settings, or other users
    - Can NOT impersonate or remote-control other users
    - Is NOT an administrator

  Use this for the "kids open Jellyfin on the TV" account, the "guest"
  account, or anywhere you want playback access without exposing the
  destructive bits of the UI.

Why a separate script:
  bootstrap.py's Phase 5 creates an admin "extra user" with a random
  password. That's the wrong shape for a media-consumer account. This
  script lets you create a non-admin account at any time, set a memorable
  password, and lock down the policy explicitly.

Usage:
    # Defaults from .env (JELLYFIN_MEDIA_USER, JELLYFIN_MEDIA_PASS) or
    # falls back to "media" / "media123":
    python tools\create_media_user.py

    # Inline override:
    python tools\create_media_user.py --name family --password welcome123

    # Authenticate as a non-default admin:
    python tools\create_media_user.py --admin-user rbjen --admin-password <pw>

Exit codes:
  0 = user exists with the correct policy (created or already there)
  1 = could not authenticate to Jellyfin
  2 = could not create the user (server rejected the payload)
  3 = user created but policy verification failed
"""

import argparse
import json
import os
import sys

import requests
from dotenv import load_dotenv

load_dotenv()

# Force UTF-8 stdout — Windows defaults to cp1252 which can't
# encode the box-drawing chars and emoji in our output.
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass


# --- Config (sourced from .env when not overridden by CLI) -------------------

JELLYFIN_HOST       = os.environ.get("JELLYFIN_HOST", "http://localhost:8096")
DEFAULT_ADMIN_USER  = os.environ.get("JELLYFIN_ADMIN_USER", "")
DEFAULT_ADMIN_PASS  = os.environ.get("JELLYFIN_ADMIN_PASS", "")
DEFAULT_MEDIA_USER  = os.environ.get("JELLYFIN_MEDIA_USER", "media")
DEFAULT_MEDIA_PASS  = os.environ.get("JELLYFIN_MEDIA_PASS", "media123")


# --- Jellyfin API helpers (mirrors full_setup.py's style) --------------------

def _auth_header(token: str = "") -> dict:
    """Build the X-Emby-Authorization header Jellyfin requires on every call."""
    parts = [
        'MediaBrowser Client="MediaUserScript"',
        'Device="Auto"',
        'DeviceId="create-media-user"',
        'Version="1.0"',
    ]
    if token:
        parts.append(f'Token="{token}"')
    return {"X-Emby-Authorization": ", ".join(parts)}


def authenticate(user: str, password: str) -> str:
    """Returns AccessToken on success, empty string on failure."""
    r = requests.post(
        f"{JELLYFIN_HOST}/Users/AuthenticateByName",
        json={"Username": user, "Pw": password},
        headers={**_auth_header(), "Content-Type": "application/json"},
        timeout=10,
    )
    if not r.ok:
        print(f"  X Auth failed: {r.status_code} {r.text[:200]}",
              file=sys.stderr)
        return ""
    return r.json()["AccessToken"]


def list_users(token: str) -> list:
    """All Jellyfin users (admin endpoint). Returns list of user dicts."""
    r = requests.get(f"{JELLYFIN_HOST}/Users",
                     headers=_auth_header(token), timeout=10)
    r.raise_for_status()
    return r.json() or []


def find_user_by_name(users: list, name: str) -> dict | None:
    """Return the user dict whose Name matches `name` (case-insensitive), or None."""
    name_l = name.lower()
    for u in users:
        if (u.get("Name") or "").lower() == name_l:
            return u
    return None


def create_user(token: str, name: str, password: str) -> dict | None:
    """POST /Users/New. Returns the new user object, or None on failure."""
    r = requests.post(
        f"{JELLYFIN_HOST}/Users/New",
        json={"Name": name, "Password": password},
        headers={**_auth_header(token), "Content-Type": "application/json"},
        timeout=15,
    )
    if not r.ok:
        print(f"  X /Users/New failed: {r.status_code} {r.text[:200]}",
              file=sys.stderr)
        return None
    return r.json()


def set_user_password(token: str, user_id: str, new_password: str,
                      current_password: str = "") -> bool:
    """POST /Users/{Id}/Password. Use after creation if you want to force a
    password reset, or to change a forgotten password (when you're admin)."""
    r = requests.post(
        f"{JELLYFIN_HOST}/Users/{user_id}/Password",
        json={"CurrentPw": current_password, "NewPw": new_password,
              "ResetPassword": False},
        headers={**_auth_header(token), "Content-Type": "application/json"},
        timeout=15,
    )
    return r.status_code in (200, 204)


def fetch_user_policy(token: str, user_id: str) -> dict | None:
    """GET /Users/{Id} and return its `Policy` sub-object."""
    r = requests.get(f"{JELLYFIN_HOST}/Users/{user_id}",
                     headers=_auth_header(token), timeout=10)
    if not r.ok:
        return None
    return (r.json() or {}).get("Policy")


def set_user_policy(token: str, user_id: str, policy: dict) -> bool:
    """POST /Users/{Id}/Policy. Replaces the policy in full."""
    r = requests.post(
        f"{JELLYFIN_HOST}/Users/{user_id}/Policy",
        json=policy,
        headers={**_auth_header(token), "Content-Type": "application/json"},
        timeout=15,
    )
    return r.status_code in (200, 204)


# --- The "media user" policy -------------------------------------------------

def build_media_user_policy(existing: dict) -> dict:
    """
    Take whatever policy Jellyfin gave the freshly-created user and flip the
    specific fields we care about. Returning a full copy avoids accidentally
    clobbering fields we don't know about in newer Jellyfin versions.

    Read-only access intent:
      - watch everything in every library
      - watch and navigate the Live TV guide
      - NO deletion anywhere
      - NO management of users, Live TV, scheduled tasks, server settings
    """
    p = dict(existing) if existing else {}
    overrides = {
        # Identity ----------------------------------------------------------
        "IsAdministrator":                        False,
        "IsHidden":                               False,
        "IsHiddenRemotely":                       False,
        "IsDisabled":                             False,
        # Content ACL ------------------------------------------------------
        "EnableAllFolders":                       True,
        "EnabledFolders":                         [],
        "EnableAllChannels":                      True,
        "EnabledChannels":                        [],
        "EnableAllDevices":                       True,
        "EnabledDevices":                         [],
        # Playback ---------------------------------------------------------
        "EnableMediaPlayback":                    True,
        "EnableAudioPlaybackTranscoding":         True,
        "EnableVideoPlaybackTranscoding":         True,
        "EnablePlaybackRemuxing":                 True,
        "ForceRemoteSourceTranscoding":           False,
        # Live TV ----------------------------------------------------------
        "EnableLiveTvAccess":                     True,
        "EnableLiveTvManagement":                 False,
        # The "no destructive actions" knobs -------------------------------
        "EnableContentDeletion":                  False,
        "EnableContentDeletionFromFolders":       [],
        "EnableContentDownloading":               False,
        # No managing other users / server -------------------------------
        "EnableUserPreferenceAccess":             True,   # let them theme JF
        "EnableRemoteControlOfOtherUsers":        False,
        "EnableSharedDeviceControl":              False,
        "EnableRemoteAccess":                     True,
        "EnablePublicSharing":                    False,
        # Library / sync / collections ------------------------------------
        "EnableLibraryAccessControlOnPublicChannel": False,
        "EnableSyncTranscoding":                  True,
        "EnableMediaConversion":                  False,
        "EnableCollectionManagement":             False,
        "EnableSubtitleManagement":               False,
        "EnableLyricManagement":                  False,
    }
    p.update(overrides)
    return p


def verify_policy_locked_down(policy: dict) -> list:
    """Returns a list of fields that look wrong (should be empty)."""
    issues = []
    must_be_false = [
        "IsAdministrator",
        "EnableContentDeletion",
        "EnableLiveTvManagement",
        "EnableRemoteControlOfOtherUsers",
        "EnableCollectionManagement",
        "EnableContentDownloading",
    ]
    for k in must_be_false:
        if policy.get(k) is not False:
            issues.append(f"{k} should be False, got {policy.get(k)!r}")
    must_be_true = [
        "EnableMediaPlayback",
        "EnableLiveTvAccess",
        "EnableAllFolders",
    ]
    for k in must_be_true:
        if policy.get(k) is not True:
            issues.append(f"{k} should be True, got {policy.get(k)!r}")
    if policy.get("EnableContentDeletionFromFolders"):
        issues.append("EnableContentDeletionFromFolders is non-empty")
    return issues


# --- Main --------------------------------------------------------------------

def main() -> int:
    """CLI entry point — auth as admin, create/reuse the media user, lock down its policy, verify."""
    ap = argparse.ArgumentParser(
        description="Create a view-only media user in Jellyfin")
    ap.add_argument("--name", default=DEFAULT_MEDIA_USER,
                    help="Username for the media account (default: "
                         f"{DEFAULT_MEDIA_USER!r}; env JELLYFIN_MEDIA_USER)")
    ap.add_argument("--password", default=DEFAULT_MEDIA_PASS,
                    help="Password for the media account (default: "
                         "from JELLYFIN_MEDIA_PASS env, or 'media123')")
    ap.add_argument("--admin-user", default=DEFAULT_ADMIN_USER,
                    help="Admin to authenticate as (default: from "
                         "JELLYFIN_ADMIN_USER env)")
    ap.add_argument("--admin-password", default=DEFAULT_ADMIN_PASS,
                    help="Admin password (default: from JELLYFIN_ADMIN_PASS)")
    ap.add_argument("--force-password-reset", action="store_true",
                    help="If user exists, reset its password to --password")
    args = ap.parse_args()

    if not args.admin_user or not args.admin_password:
        print("X Need admin creds. Set JELLYFIN_ADMIN_USER / "
              "JELLYFIN_ADMIN_PASS in .env, or pass --admin-user / "
              "--admin-password.", file=sys.stderr)
        return 1

    print(f"create_media_user.py")
    print(f"  Jellyfin   : {JELLYFIN_HOST}")
    print(f"  Media user : {args.name}")
    print(f"  Admin      : {args.admin_user}")
    print()

    # 1. Auth as admin
    token = authenticate(args.admin_user, args.admin_password)
    if not token:
        return 1
    print(f"  + Authenticated as admin")

    # 2. Look up or create the media user
    users = list_users(token)
    existing = find_user_by_name(users, args.name)
    created_now = False
    if existing:
        user_id = existing["Id"]
        print(f"  + User {args.name!r} already exists (Id={user_id})")
        if args.force_password_reset:
            if set_user_password(token, user_id, args.password):
                print(f"  + Password reset")
            else:
                print(f"  ! Password reset failed")
    else:
        new_user = create_user(token, args.name, args.password)
        if not new_user:
            return 2
        user_id = new_user["Id"]
        created_now = True
        print(f"  + Created user {args.name!r} (Id={user_id})")

    # 3. Pull current policy, layer our overrides, push it back
    existing_policy = fetch_user_policy(token, user_id) or {}
    new_policy = build_media_user_policy(existing_policy)
    if not set_user_policy(token, user_id, new_policy):
        print(f"  X Failed to set policy", file=sys.stderr)
        return 3
    print(f"  + Policy applied (view-only, Live TV enabled, no delete)")

    # 4. Read it back and verify the critical flags
    final = fetch_user_policy(token, user_id) or {}
    issues = verify_policy_locked_down(final)
    if issues:
        print(f"  ! Policy verification found issues:", file=sys.stderr)
        for i in issues:
            print(f"      {i}", file=sys.stderr)
        return 3
    print(f"  + Policy verified")

    print()
    print(f"  Done. Sign in at {JELLYFIN_HOST} as:")
    print(f"    user     : {args.name}")
    print(f"    password : {args.password}")
    print(f"  This account can play all media and use Live TV but cannot")
    print(f"  delete content or change server settings.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
