#!/usr/bin/env python3
"""
verify_schedule.py — guide-vs-playback drift diagnostic for ErsatzTV + Jellyfin.

Symptom this tool exists to chase:
  The Jellyfin guide says channel N is airing show X right now, but the
  channel actually plays Y. Three places that can disagree:

    1. ErsatzTV's SQLite PlayoutItem table  (ground truth — what ETV will stream)
    2. ErsatzTV's XMLTV feed at /iptv/xmltv.xml  (what it tells Jellyfin)
    3. Jellyfin's cached LiveTv guide  (what your TV/phone clients see)

  Any pairwise disagreement is a bug worth knowing about. This script walks
  all three and prints a per-channel report flagging mismatches.

Usage:
    python verify_schedule.py                         # report on all channels
    python verify_schedule.py --channel 2             # focus on one channel
    python verify_schedule.py --window 6              # look 6h ahead (default 4)
    python verify_schedule.py --check-jellyfin       \
        --jellyfin-user rbjen --jellyfin-password <pw>
    python verify_schedule.py --json                  # machine-readable output

Exit code 0 if no drift, 1 if drift detected, 2 on hard error.
"""

import argparse
import json
import os
import re
import sqlite3
import sys
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests
from dotenv import load_dotenv

load_dotenv()

# Force UTF-8 stdout — Windows defaults to cp1252 which can't
# encode the box-drawing chars and emoji in our output.
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass


# --- Config (mirrors full_setup.py) ------------------------------------------

def _user_home() -> str:
    return os.environ.get("USERPROFILE") or str(Path.home())


def _default_etv_db() -> str:
    return str(Path(_user_home()) / "AppData" / "Local" / "ersatztv" /
               "ersatztv.sqlite3")


ETV_DB_PATH   = os.environ.get("ETV_DB_PATH", _default_etv_db())
ETV_HOST      = os.environ.get("ETV_HOST", "http://localhost:8409")
JELLYFIN_HOST = os.environ.get("JELLYFIN_HOST", "http://localhost:8096")

# Drift tolerance — XMLTV times are rounded to seconds, PlayoutItem is ticks.
# A mismatch <= this many seconds is considered "same slot".
SLOT_TOLERANCE_S = 30


# --- DB helpers --------------------------------------------------------------

def open_db(path: str) -> sqlite3.Connection:
    """Open the ETV SQLite DB read-only. Exits if the file is missing."""
    if not os.path.exists(path):
        print(f"X ErsatzTV DB not found: {path}", file=sys.stderr)
        sys.exit(2)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    return conn


def fetch_channels(conn) -> list:
    """Return [{id, number, name, playout_id, schedule_kind, schedule_name}]."""
    rows = conn.execute("""
        SELECT  c.Id            AS channel_id,
                c.Number        AS number,
                c.Name          AS name,
                p.Id            AS playout_id,
                p.ScheduleKind  AS schedule_kind,
                ps.Name         AS schedule_name,
                ps.Id           AS schedule_id
        FROM    Channel c
        LEFT JOIN Playout p          ON p.ChannelId = c.Id
        LEFT JOIN ProgramSchedule ps ON ps.Id = p.ProgramScheduleId
        ORDER BY CAST(c.Number AS INTEGER)
    """).fetchall()
    return [dict(r) for r in rows]


def fetch_playout_items(conn, playout_id: int, window_h: int) -> list:
    """
    Return PlayoutItem rows for this playout from now to now+window_h hours.
    Resolved to MediaItem title (Episode / Movie / OtherVideo).
    """
    if not playout_id:
        return []

    now = datetime.now(timezone.utc)
    horizon = now + timedelta(hours=window_h)

    # ErsatzTV stores datetimes as ISO strings or ticks depending on version.
    # Pull a wider window and let Python filter — defensive.
    pi_cols = {r[1] for r in conn.execute("PRAGMA table_info(PlayoutItem)")}
    start_col = "Start" if "Start" in pi_cols else "StartOffset"
    finish_col = "Finish" if "Finish" in pi_cols else "FinishOffset"
    mid_col = "MediaItemId" if "MediaItemId" in pi_cols else None

    if not mid_col:
        print(f"  ! PlayoutItem schema missing MediaItemId column "
              f"— have: {sorted(pi_cols)}", file=sys.stderr)
        return []

    rows = conn.execute(f"""
        SELECT  pi.{start_col}      AS start,
                pi.{finish_col}     AS finish,
                pi.{mid_col}        AS media_item_id
        FROM    PlayoutItem pi
        WHERE   pi.PlayoutId = ?
        ORDER BY pi.{start_col}
    """, (playout_id,)).fetchall()

    items = []
    # Dedup on (start_timestamp, media_item_id). ETV's flood-schedule
    # build emits each PlayoutItem twice in some configurations — once for
    # the schedule's primary item and once for the flood follow-up. The
    # second row never plays back but it inflates drift counts (db=22 vs
    # xmltv=11 etc.) and clutters the report. Drop the duplicates.
    seen = set()
    for r in rows:
        start = _parse_dt(r["start"])
        finish = _parse_dt(r["finish"])
        if start is None:
            continue
        if finish and finish < now:
            continue
        if start > horizon:
            break
        key = (start.isoformat(), r["media_item_id"])
        if key in seen:
            continue
        seen.add(key)
        title = _resolve_media_title(conn, r["media_item_id"])
        items.append({
            "start": start,
            "finish": finish,
            "media_item_id": r["media_item_id"],
            "title": title,
        })
    return items


def _parse_dt(val) -> datetime | None:
    """ErsatzTV may store datetimes as ISO string, sortable numeric, or ticks."""
    if val is None:
        return None
    if isinstance(val, (int, float)):
        # .NET DateTime ticks: 100-nanosecond intervals since 0001-01-01
        # Heuristic: if > 1e16, treat as ticks; else as unix seconds.
        if val > 1e16:
            try:
                return (datetime(1, 1, 1, tzinfo=timezone.utc)
                        + timedelta(microseconds=val / 10))
            except (OverflowError, ValueError):
                return None
        return datetime.fromtimestamp(val, tz=timezone.utc)
    s = str(val).strip()
    # Drop trailing Z/+TZ for fromisoformat compatibility on older Python
    s = re.sub(r'(\.\d+)?$', '', s) if s.count(':') == 2 else s
    try:
        # Try ISO 8601
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except Exception:
        return None


_TITLE_CACHE: dict = {}


def _ep_select_clause(conn) -> tuple:
    """Inspect Episode / EpisodeMetadata / Season / SeasonMetadata schemas
    once and decide which alias to put EpisodeNumber / SeasonNumber on.

    ETV's legacy schema had `Episode.EpisodeNumber` and `Season.SeasonNumber`;
    later schemas moved them to the corresponding *Metadata tables. We probe
    PRAGMA table_info(...) to see which form this DB uses."""
    def cols(t):
        return {r[1] for r in conn.execute(f"PRAGMA table_info({t})")}
    ep_cols = cols("Episode")
    em_cols = cols("EpisodeMetadata")
    se_cols = cols("Season")
    sm_cols = cols("SeasonMetadata") if "SeasonMetadata" in {
        r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )} else set()
    en_sel = ("e.EpisodeNumber"  if "EpisodeNumber" in ep_cols
              else "em.EpisodeNumber" if "EpisodeNumber" in em_cols
              else "NULL")
    sn_sel = ("sea.SeasonNumber" if "SeasonNumber" in se_cols
              else "smd.SeasonNumber" if "SeasonNumber" in sm_cols
              else "NULL")
    sn_join = ("LEFT JOIN SeasonMetadata smd ON smd.SeasonId = sea.Id"
               if "SeasonNumber" not in se_cols and sm_cols else "")
    return en_sel, sn_sel, sn_join


_EP_CLAUSE_CACHE = {}


def _resolve_media_title(conn, mid: int) -> str:
    if mid in _TITLE_CACHE:
        return _TITLE_CACHE[mid]
    title = None
    # Episode -> ShowTitle - SxxEyy - EpTitle. Some ETV versions moved
    # EpisodeNumber and SeasonNumber out to their *Metadata tables, so we
    # introspect once and build the select clause to match.
    if "ep_clause" not in _EP_CLAUSE_CACHE:
        _EP_CLAUSE_CACHE["ep_clause"] = _ep_select_clause(conn)
    en_sel, sn_sel, sn_join = _EP_CLAUSE_CACHE["ep_clause"]
    row = conn.execute(f"""
        SELECT sm.Title AS show, em.Title AS ep,
               {en_sel} AS en,
               {sn_sel} AS sn
        FROM   Episode e
        JOIN   Season sea       ON sea.Id = e.SeasonId
        {sn_join}
        JOIN   Show s           ON s.Id   = sea.ShowId
        JOIN   ShowMetadata sm  ON sm.ShowId = s.Id
        LEFT JOIN EpisodeMetadata em ON em.EpisodeId = e.Id
        WHERE  e.Id = ?
    """, (mid,)).fetchone()
    if row and row["show"]:
        sn = row["sn"] if row["sn"] is not None else 0
        en = row["en"] if row["en"] is not None else 0
        ep = row["ep"] or ""
        title = f"{row['show']} - S{sn:02d}E{en:02d}"
        if ep:
            title += f" - {ep}"
    if not title:
        row = conn.execute("""
            SELECT mm.Title AS t
            FROM   Movie m
            JOIN   MovieMetadata mm ON mm.MovieId = m.Id
            WHERE  m.Id = ?
        """, (mid,)).fetchone()
        if row and row["t"]:
            title = row["t"]
    if not title:
        row = conn.execute("""
            SELECT ovm.Title AS t
            FROM   OtherVideo ov
            LEFT JOIN OtherVideoMetadata ovm ON ovm.OtherVideoId = ov.Id
            WHERE  ov.Id = ?
        """, (mid,)).fetchone()
        if row and row["t"]:
            title = row["t"]
    title = title or f"<MediaItem #{mid}>"
    _TITLE_CACHE[mid] = title
    return title


# --- XMLTV feed --------------------------------------------------------------

def fetch_xmltv(host: str) -> ET.Element | None:
    """GET /iptv/xmltv.xml and parse it into an ElementTree. Returns None on failure."""
    url = f"{host}/iptv/xmltv.xml"
    try:
        r = requests.get(url, timeout=15)
    except Exception as e:
        print(f"  X XMLTV fetch failed: {e}", file=sys.stderr)
        return None
    if not r.ok:
        print(f"  X XMLTV returned {r.status_code}", file=sys.stderr)
        return None
    try:
        return ET.fromstring(r.text)
    except ET.ParseError as e:
        print(f"  X XMLTV parse error: {e}", file=sys.stderr)
        return None


def _xmltv_channel_key(raw_id: str) -> str:
    """Normalize an XMLTV channel id to its leading numeric portion.

    ErsatzTV emits things like `channel="3.etv"` or `channel="channel.3"` in
    different versions; we strip everything except the run of digits so
    a CHANNEL row whose Number is "3" still matches."""
    m = re.search(r"\d+", raw_id or "")
    return m.group(0) if m else (raw_id or "")


def xmltv_programmes_by_channel(root: ET.Element, window_h: int) -> dict:
    """
    Group XMLTV `<programme>` entries by channel number string.
    Tolerant of ETV's suffix variants — see _xmltv_channel_key.
    """
    now = datetime.now(timezone.utc)
    horizon = now + timedelta(hours=window_h)

    out: dict = {}
    for p in root.findall("programme"):
        ch = _xmltv_channel_key(p.get("channel", ""))
        start = _parse_xmltv_time(p.get("start", ""))
        stop = _parse_xmltv_time(p.get("stop", ""))
        if start is None:
            continue
        if stop and stop < now:
            continue
        if start > horizon:
            continue
        title_el = p.find("title")
        sub_el = p.find("sub-title")
        title = title_el.text if title_el is not None else ""
        sub = sub_el.text if sub_el is not None else ""
        out.setdefault(ch, []).append({
            "start": start,
            "stop": stop,
            "title": title.strip() if title else "",
            "sub": sub.strip() if sub else "",
        })
    for ch in out:
        out[ch].sort(key=lambda x: x["start"])
    return out


def _parse_xmltv_time(s: str) -> datetime | None:
    """XMLTV: YYYYMMDDHHMMSS [+/-HHMM]"""
    if not s:
        return None
    s = s.strip()
    m = re.match(r"^(\d{14})\s*([+-]\d{4})?$", s)
    if not m:
        return None
    dt = datetime.strptime(m.group(1), "%Y%m%d%H%M%S")
    if m.group(2):
        sign = 1 if m.group(2)[0] == "+" else -1
        off_h = int(m.group(2)[1:3])
        off_m = int(m.group(2)[3:5])
        tz = timezone(sign * timedelta(hours=off_h, minutes=off_m))
        dt = dt.replace(tzinfo=tz).astimezone(timezone.utc)
    else:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


# --- Jellyfin guide ----------------------------------------------------------

def jf_auth_header(token: str = "") -> dict:
    """Build the X-Emby-Authorization header Jellyfin requires on every API call."""
    parts = ['MediaBrowser Client="VerifySchedule"',
             'Device="Auto"', 'DeviceId="verify-schedule"', 'Version="1.0"']
    if token:
        parts.append(f'Token="{token}"')
    return {"X-Emby-Authorization": ", ".join(parts)}


def jf_login(user: str, password: str) -> str:
    """Authenticate to Jellyfin and return the AccessToken, or '' on failure."""
    r = requests.post(
        f"{JELLYFIN_HOST}/Users/AuthenticateByName",
        json={"Username": user, "Pw": password},
        headers={**jf_auth_header(), "Content-Type": "application/json"},
        timeout=10,
    )
    if not r.ok:
        print(f"  X Jellyfin auth failed: {r.status_code} {r.text[:200]}",
              file=sys.stderr)
        return ""
    return r.json()["AccessToken"]


def jf_programs_for_channel(token: str, jf_channel_id: str,
                             window_h: int) -> list:
    """Pull /LiveTv/Programs for one channel in [now, now+window_h]. Returns list of {start,stop,title,sub}."""
    now = datetime.now(timezone.utc)
    horizon = now + timedelta(hours=window_h)
    params = {
        "ChannelIds": jf_channel_id,
        "StartDateTime": now.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
        "EndDateTime":   horizon.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
    }
    r = requests.get(f"{JELLYFIN_HOST}/LiveTv/Programs",
                     headers=jf_auth_header(token), params=params, timeout=15)
    if not r.ok:
        return []
    items = (r.json() or {}).get("Items", [])
    out = []
    for it in items:
        start = _parse_dt(it.get("StartDate"))
        stop = _parse_dt(it.get("EndDate"))
        title = it.get("Name", "")
        sub = it.get("EpisodeTitle", "")
        if start:
            out.append({"start": start, "stop": stop,
                        "title": title, "sub": sub})
    return out


def jf_channel_map(token: str) -> dict:
    """{ channel_number_str: jellyfin_channel_id }"""
    r = requests.get(f"{JELLYFIN_HOST}/LiveTv/Channels",
                     headers=jf_auth_header(token), timeout=15)
    if not r.ok:
        return {}
    out = {}
    for ch in (r.json() or {}).get("Items", []):
        n = ch.get("Number") or ch.get("ChannelNumber") or ""
        if n:
            out[str(n)] = ch["Id"]
    return out


# --- Drift detection ---------------------------------------------------------

def normalize_title(t: str) -> str:
    """Compare loosely: lowercase, collapse separators, drop quality tags."""
    if not t:
        return ""
    t = t.lower()
    t = re.sub(r'\b(720p|1080p|2160p|4k|hdr|brrip|webrip|web-?dl|bluray|'
               r'hevc|x264|x265|h264|h265|aac|dts|10bit|10-bit|remastered|'
               r'extended|unrated|director.?s.?cut|imax)\b', ' ', t)
    t = re.sub(r'[._\-:,!?\'"()\[\]]', ' ', t)
    t = re.sub(r'\s+', ' ', t).strip()
    return t


def titles_match(a: str, b: str) -> bool:
    """Loose title comparison after normalize_title: equal, or one contains the other."""
    na, nb = normalize_title(a), normalize_title(b)
    if not na or not nb:
        return False
    if na == nb:
        return True
    # One contains the other (episode title vs full "Show - SxxEyy" form)
    return na in nb or nb in na


def compare_channel(channel: dict, db_items: list, xmltv_items: list,
                    jf_items: list) -> dict:
    """
    Returns:
      {
        channel_number, channel_name,
        db_count, xmltv_count, jf_count,
        db_vs_xmltv: [ {expected_at, db_title, xmltv_title, delta_s} ],
        xmltv_vs_jf: [ ... ],
        warnings: [str],
      }
    """
    rep = {
        "channel_number": channel["number"],
        "channel_name": channel["name"],
        "db_count": len(db_items),
        "xmltv_count": len(xmltv_items),
        "jf_count": len(jf_items),
        "db_vs_xmltv": [],
        "xmltv_vs_jf": [],
        "warnings": [],
    }

    if channel.get("schedule_kind") not in (1, 2, 3, 4):
        rep["warnings"].append(
            f"Playout.ScheduleKind = {channel.get('schedule_kind')} "
            f"(0=None, 1=Classic — anything else means no playout build)")

    if not db_items:
        rep["warnings"].append(
            "No PlayoutItem rows in window — channel has no scheduled content. "
            "Click ErsatzTV -> Playouts -> Build for this channel.")

    if db_items and not xmltv_items:
        rep["warnings"].append(
            "DB has scheduled items but XMLTV feed has none. "
            "ErsatzTV may not have regenerated the feed yet.")

    # Pair DB items to XMLTV by start time (within SLOT_TOLERANCE_S)
    xi = list(xmltv_items)
    for db in db_items:
        # find the XMLTV item whose start is closest to db.start
        best = None
        best_delta = None
        for x in xi:
            d = abs((x["start"] - db["start"]).total_seconds())
            if best_delta is None or d < best_delta:
                best, best_delta = x, d
        if best is None:
            rep["db_vs_xmltv"].append({
                "expected_at": db["start"].isoformat(),
                "db_title": db["title"],
                "xmltv_title": "<no xmltv programme>",
                "delta_s": None,
                "drift": True,
            })
            continue
        drift = (best_delta > SLOT_TOLERANCE_S) or \
                (not titles_match(db["title"], best["title"]))
        rep["db_vs_xmltv"].append({
            "expected_at": db["start"].isoformat(),
            "db_title": db["title"],
            "xmltv_title": best["title"] +
                           (f" — {best['sub']}" if best.get("sub") else ""),
            "delta_s": round(best_delta, 1),
            "drift": drift,
        })

    # XMLTV vs Jellyfin — only if we pulled JF data
    if jf_items:
        ji = list(jf_items)
        for x in xmltv_items:
            best = None
            best_delta = None
            for j in ji:
                d = abs((j["start"] - x["start"]).total_seconds())
                if best_delta is None or d < best_delta:
                    best, best_delta = j, d
            if best is None:
                rep["xmltv_vs_jf"].append({
                    "expected_at": x["start"].isoformat(),
                    "xmltv_title": x["title"],
                    "jf_title": "<no jellyfin program>",
                    "delta_s": None,
                    "drift": True,
                })
                continue
            drift = (best_delta > SLOT_TOLERANCE_S) or \
                    (not titles_match(x["title"], best["title"]))
            rep["xmltv_vs_jf"].append({
                "expected_at": x["start"].isoformat(),
                "xmltv_title": x["title"],
                "jf_title": best["title"],
                "delta_s": round(best_delta, 1),
                "drift": drift,
            })

    return rep


# --- Reporting ---------------------------------------------------------------

def print_report(reports: list, verbose: bool = False) -> int:
    """Render the per-channel drift report. Returns 0 if clean, 1 if drift detected."""
    any_drift = 0
    for r in reports:
        drift_db_xmltv = sum(1 for x in r["db_vs_xmltv"] if x["drift"])
        drift_xmltv_jf = sum(1 for x in r["xmltv_vs_jf"] if x["drift"])
        has_warnings = bool(r["warnings"])
        clean = (drift_db_xmltv == 0 and drift_xmltv_jf == 0
                 and not has_warnings)

        marker = "+" if clean else "X"
        print(f"\n{marker} Channel #{r['channel_number']:>3} "
              f"{r['channel_name']:<32}  "
              f"db={r['db_count']:>3}  xmltv={r['xmltv_count']:>3}  "
              f"jf={r['jf_count']:>3}")

        for w in r["warnings"]:
            any_drift = 1
            print(f"   ! {w}")

        if drift_db_xmltv:
            any_drift = 1
            print(f"   DB vs XMLTV mismatches: {drift_db_xmltv} "
                  f"of {len(r['db_vs_xmltv'])}")
            shown = [x for x in r["db_vs_xmltv"] if x["drift"]][:5]
            for d in shown:
                ds = f"{d['delta_s']:>5.1f}s" if d["delta_s"] is not None else "  --  "
                print(f"     {d['expected_at']}  Δ{ds}")
                print(f"       DB    : {d['db_title']}")
                print(f"       XMLTV : {d['xmltv_title']}")

        if drift_xmltv_jf:
            any_drift = 1
            print(f"   XMLTV vs Jellyfin mismatches: {drift_xmltv_jf} "
                  f"of {len(r['xmltv_vs_jf'])}")
            shown = [x for x in r["xmltv_vs_jf"] if x["drift"]][:5]
            for d in shown:
                ds = f"{d['delta_s']:>5.1f}s" if d["delta_s"] is not None else "  --  "
                print(f"     {d['expected_at']}  Δ{ds}")
                print(f"       XMLTV : {d['xmltv_title']}")
                print(f"       JF    : {d['jf_title']}")

        if verbose and clean:
            for d in r["db_vs_xmltv"][:3]:
                print(f"     {d['expected_at']}  {d['db_title']}")
    return any_drift


# --- Main --------------------------------------------------------------------

def main() -> int:
    """CLI entry point — walk DB+XMLTV(+JF), compare per channel, exit nonzero on drift."""
    ap = argparse.ArgumentParser(description="ErsatzTV/Jellyfin guide drift "
                                              "diagnostic")
    ap.add_argument("--channel", type=int, default=None,
                    help="Only check this channel number (default: all)")
    ap.add_argument("--window", type=int, default=4,
                    help="Hours ahead to inspect (default: 4)")
    ap.add_argument("--check-jellyfin", action="store_true",
                    help="Also fetch Jellyfin /LiveTv/Programs and "
                         "compare to XMLTV (requires --jellyfin-user/password)")
    ap.add_argument("--jellyfin-user", default=os.environ.get(
        "JELLYFIN_ADMIN_USER", ""))
    ap.add_argument("--jellyfin-password", default=os.environ.get(
        "JELLYFIN_ADMIN_PASS", ""))
    ap.add_argument("--verbose", action="store_true",
                    help="Also print first few scheduled items for clean "
                         "channels")
    ap.add_argument("--json", action="store_true",
                    help="Emit machine-readable JSON instead of text")
    args = ap.parse_args()

    print(f"verify_schedule.py")
    print(f"  DB     : {ETV_DB_PATH}")
    print(f"  ETV    : {ETV_HOST}")
    print(f"  JF     : {JELLYFIN_HOST}")
    print(f"  Window : {args.window}h")
    print(f"  Now    : {datetime.now().isoformat(timespec='seconds')}")

    conn = open_db(ETV_DB_PATH)
    channels = fetch_channels(conn)
    if args.channel is not None:
        channels = [c for c in channels if str(c["number"]) == str(args.channel)]
        if not channels:
            print(f"X Channel {args.channel} not found", file=sys.stderr)
            return 2

    root = fetch_xmltv(ETV_HOST)
    xmltv_by_ch = xmltv_programmes_by_channel(root, args.window) if root \
        is not None else {}

    jf_token = ""
    jf_channels = {}
    if args.check_jellyfin:
        if not (args.jellyfin_user and args.jellyfin_password):
            print("  ! --check-jellyfin requires --jellyfin-user and "
                  "--jellyfin-password (or JELLYFIN_ADMIN_* env vars)",
                  file=sys.stderr)
        else:
            jf_token = jf_login(args.jellyfin_user, args.jellyfin_password)
            if jf_token:
                jf_channels = jf_channel_map(jf_token)
                print(f"  JF map : {len(jf_channels)} channels visible")

    reports = []
    for ch in channels:
        db_items = fetch_playout_items(conn, ch["playout_id"], args.window)
        xmltv_items = xmltv_by_ch.get(str(ch["number"]), [])
        jf_items = []
        if jf_token:
            jfid = jf_channels.get(str(ch["number"]))
            if jfid:
                jf_items = jf_programs_for_channel(jf_token, jfid, args.window)
        reports.append(compare_channel(ch, db_items, xmltv_items, jf_items))

    conn.close()

    if args.json:
        # Serialize datetimes
        def _ser(o):
            if isinstance(o, datetime):
                return o.isoformat()
            raise TypeError
        print(json.dumps(reports, default=_ser, indent=2))
        any_drift = any(
            any(x["drift"] for x in r["db_vs_xmltv"]) or
            any(x["drift"] for x in r["xmltv_vs_jf"]) or
            r["warnings"]
            for r in reports
        )
        return 1 if any_drift else 0

    rc = print_report(reports, verbose=args.verbose)
    print()
    if rc == 0:
        print("  + No drift detected.")
    else:
        print("  X Drift detected — see channels marked X above.")
        print("  Common fixes:")
        print("    - Stale XMLTV  : restart ErsatzTV ("
              "taskkill /F /IM ErsatzTV.exe & relaunch)")
        print("    - Stale JF EPG : Dashboard -> Live TV -> Refresh Guide")
        print("    - Drifted PI   : DELETE FROM PlayoutAnchor; "
              "DELETE FROM PlayoutItem; restart ETV (rebuilds anchored at now)")
    return rc


if __name__ == "__main__":
    sys.exit(main())
