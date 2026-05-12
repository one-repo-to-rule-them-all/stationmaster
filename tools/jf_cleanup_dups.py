#!/usr/bin/env python3
r"""
jf_cleanup_dups.py - prune duplicate ETV tuners + XMLTV listing providers
                     from Jellyfin.

Background: full_setup.py was reading the configured tuner/provider list
from `GET /LiveTv/Info`, which in Jellyfin 10.11.8 no longer includes
those fields. So the dedup never saw the existing entries and kept
appending new ones.

This tool reads from the right place (`/System/Configuration/livetv`),
identifies entries whose Url or Path contains `/iptv/channels.m3u` or
`/iptv/xmltv.xml` (the ETV signature), keeps ONE of each kind, and
DELETEs the rest.

Usage:
    # Dry-run (default)
    python tools\jf_cleanup_dups.py

    # Apply
    python tools\jf_cleanup_dups.py --apply

    # Override which entry to keep (default = first match)
    python tools\jf_cleanup_dups.py --apply --prefer-host 192.168.68.52
"""

import argparse
import os
import sys
from pathlib import Path

import requests

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

from dotenv import load_dotenv
load_dotenv()


JF_HOST = os.environ.get("JELLYFIN_HOST", "http://localhost:8096")


def jf_auth_header(token: str) -> dict:
    return {"X-Emby-Token": token}


def authenticate(user: str, pw: str) -> str:
    r = requests.post(
        f"{JF_HOST}/Users/AuthenticateByName",
        headers={
            "X-Emby-Authorization":
                'MediaBrowser Client="probe", Device="probe", '
                'DeviceId="probe", Version="1"',
        },
        json={"Username": user, "Pw": pw},
        timeout=15,
    )
    r.raise_for_status()
    return r.json()["AccessToken"]


def get_live_tv_config(token: str) -> dict:
    """Return the full LiveTvOptions blob from JF system config."""
    r = requests.get(
        f"{JF_HOST}/System/Configuration/livetv",
        headers=jf_auth_header(token),
        timeout=15,
    )
    r.raise_for_status()
    return r.json()


def is_etv_tuner(entry: dict) -> bool:
    for k in ("Url", "Path"):
        v = (entry.get(k) or "").lower()
        if "/iptv/channels.m3u" in v:
            return True
    return False


def is_etv_guide(entry: dict) -> bool:
    for k in ("Url", "Path"):
        v = (entry.get(k) or "").lower()
        if "/iptv/xmltv.xml" in v:
            return True
    return False


def _entry_url(e: dict) -> str:
    return e.get("Url") or e.get("Path") or "?"


def choose_survivor(entries: list, prefer_host: str | None):
    """Pick which entry to keep. Default: first. If --prefer-host given,
    prefer an entry whose URL contains that host string."""
    if not entries:
        return None
    if prefer_host:
        for e in entries:
            if prefer_host in _entry_url(e):
                return e
    return entries[0]


def delete_entry(token: str, kind_path: str, entry_id: str, apply: bool) -> bool:
    print(f"    {'DELETE' if apply else 'DRY-RUN would delete'} "
          f"{kind_path}?id={entry_id}")
    if not apply:
        return True
    # JF 10.10+ uses ?id= as a query param; older builds used path segment.
    # Try modern first, fall back to legacy on 404.
    for url, params in (
        (kind_path,                          {"id": entry_id}),
        (f"{kind_path}/{entry_id}",          None),
    ):
        try:
            r = requests.delete(
                f"{JF_HOST}{url}",
                headers=jf_auth_header(token),
                params=params,
                timeout=15,
            )
            if r.status_code in (200, 204):
                print(f"       OK ({r.status_code})")
                return True
            if r.status_code != 404:
                print(f"       FAILED {r.status_code}: {r.text[:200]}")
                return False
        except Exception as e:
            print(f"       ERROR {e}")
            return False
    print(f"       FAILED 404 on both URL shapes")
    return False


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--user", default=os.environ.get("JELLYFIN_ADMIN_USER", "rbjen"))
    ap.add_argument("--password",
                    default=os.environ.get("JELLYFIN_ADMIN_PASS", ""))
    ap.add_argument("--apply", action="store_true",
                    help="Actually delete (default is dry-run)")
    ap.add_argument("--prefer-host",
                    help="Prefer keeping the entry whose URL contains this "
                         "string (e.g. 192.168.68.52). Default: keep first.")
    args = ap.parse_args()

    if not args.password:
        print("ERROR: no password. Pass --password or set JELLYFIN_ADMIN_PASS",
              file=sys.stderr)
        return 2

    print(f"JF host        : {JF_HOST}")
    print(f"Mode           : {'APPLY' if args.apply else 'DRY-RUN'}")
    print(f"Prefer host    : {args.prefer_host or '(first match)'}")
    print()

    token = authenticate(args.user, args.password)
    cfg = get_live_tv_config(token)

    tuners = cfg.get("TunerHosts", []) or []
    guides = cfg.get("ListingProviders", []) or []

    print(f"=== Current state ===")
    print(f"Total tuners        : {len(tuners)}")
    for t in tuners:
        marker = "ETV" if is_etv_tuner(t) else "   "
        print(f"  [{marker}] id={t.get('Id'):<40s}  {_entry_url(t)}")
    print(f"Total guide providers: {len(guides)}")
    for g in guides:
        marker = "ETV" if is_etv_guide(g) else "   "
        print(f"  [{marker}] id={g.get('Id'):<40s}  {_entry_url(g)}")
    print()

    etv_tuners = [t for t in tuners if is_etv_tuner(t)]
    etv_guides = [g for g in guides if is_etv_guide(g)]

    if len(etv_tuners) <= 1 and len(etv_guides) <= 1:
        print("Nothing to prune — at most one ETV tuner and one ETV guide.")
        return 0

    # --- Tuners ---
    if len(etv_tuners) > 1:
        survivor = choose_survivor(etv_tuners, args.prefer_host)
        extras = [t for t in etv_tuners if t is not survivor]
        print(f"=== Tuner pruning ===")
        print(f"  KEEP id={survivor.get('Id')}  ({_entry_url(survivor)})")
        for t in extras:
            delete_entry(token, "/LiveTv/TunerHosts", t.get("Id"), args.apply)
        print()

    # --- Guide providers ---
    if len(etv_guides) > 1:
        survivor = choose_survivor(etv_guides, args.prefer_host)
        extras = [g for g in etv_guides if g is not survivor]
        print(f"=== Guide provider pruning ===")
        print(f"  KEEP id={survivor.get('Id')}  ({_entry_url(survivor)})")
        for g in extras:
            delete_entry(token, "/LiveTv/ListingProviders",
                         g.get("Id"), args.apply)
        print()

    if not args.apply:
        print("DRY-RUN complete. Re-run with --apply to commit.")
    else:
        print("Done. Recheck in Jellyfin UI -> Dashboard -> Live TV.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
