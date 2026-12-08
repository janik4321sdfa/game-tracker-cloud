#!/usr/bin/env python3
"""
Game & Revenue Live Tracker for Discord
Tracks:
  1. CrazyGames (Firebase token refresh + GraphQL: submissions, QA, Basic/Full Launch, stats, revenue)
  2. Playgama (Supabase token refresh + REST: qualification targets, plays, avg playtime, ads/play, revenue, boost)
  3. itch.io (Official API: my-games views, downloads, purchases, earnings, published status)
  4. Poki (Public catalog check + submission status)
  5. QuoteCraft (Gmail IMAP replies check on jan.valasek01@gmail.com)

Maintains ONE pinned-style live dashboard embed (via PATCH) + posts instant event alerts
when status changes (approved, Basic/Full Launch, new plays milestones, first revenue, replies).
"""
import argparse
import email
import imaplib
import json
import os
import pathlib
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

BASE_DIR = pathlib.Path(os.environ.get("TRACKER_DIR") or pathlib.Path(__file__).resolve().parent)
SECRETS_PATH = BASE_DIR / ".secrets.json"
STATE_PATH = BASE_DIR / "state.json"
CONFIG_PATH = BASE_DIR / "config.json"
LOG_PATH = BASE_DIR / "tracker.log"

# Public client keys (extracted from web apps, not secret)
CG_FIREBASE_API_KEY = "AIzaSyAcnWHv0-RhlmU5ONOXzOSP0Q6ORQEMrNg"
PG_SUPABASE_URL = "https://sjytgtpfajawitsvmmdf.supabase.co"
PG_SUPABASE_ANON_KEY = (
    "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9."
    "eyJpc3MiOiJzdXBhYmFzZSIsInJlZiI6InNqeXRndHBmYWphd2l0c3ZtbWRmIiwicm9sZSI6ImFub24iLCJpYXQiOjE2OTk4Nzc3MjksImV4cCI6MjAxNTQ1MzcyOX0."
    "KLOHtt5M-Tgt1f5GKCBERKOoig39kCoV-B2nMOc2AQ8"
)

CG_HASHES = {
    "GetMySubmissions": "9c3080d0e94a3566b25687ba52b1cb0f6e9a4fc1b6d7b7c0f5fa908dd70fb9d3",
    "myGamesStats": "e2318b76453e8ce547741f1d3602bfd71ac838edb5498e7c4bccbb2f53f235a2",
    "GetMyGameRevenueBalances": "b1c931782b40645e77c55099379ef300e2a3f95f65dc6a97d78ca6529b7220d7",
}

DEFAULT_CONFIG = {
    "webhook_key": "goldnews_general",
    "custom_webhook_url": "",
    "dashboard_username": "Game & Revenue Tracker",
    "playgama_app_ids": ["cmxbvl51z340eil0hwvqni699"],
    "poki_games": [
        {
            "name": "Hex Bastion",
            "slug": "hex-bastion",
            "submitted_at": "2026-12-06",
            "email": "2.0zektor@gmail.com",
        }
    ],
    "poll_interval_sec": 900,
    "ping_on_change": True,
}


def log(msg: str):
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{ts}] {msg}"
    try:
        print(line, flush=True)
    except Exception:
        pass
    try:
        if LOG_PATH.exists() and LOG_PATH.stat().st_size > 2_000_000:
            LOG_PATH.replace(LOG_PATH.with_suffix(".log.old"))
        with LOG_PATH.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def load_json(path: pathlib.Path, default):
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8-sig"))
        except Exception:
            pass
    return json.loads(json.dumps(default))


def save_json(path: pathlib.Path, data):
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def http_json(url: str, method="GET", headers=None, data=None, timeout=20):
    hdrs = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) GameTracker/1.0"}
    if headers:
        hdrs.update(headers)
    body = None
    if data is not None:
        if isinstance(data, (dict, list)):
            body = json.dumps(data).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json")
        elif isinstance(data, str):
            body = data.encode("utf-8")
        else:
            body = data
    req = urllib.request.Request(url, data=body, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return resp.status, json.loads(raw) if raw.strip() else {}
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(raw)
        except Exception:
            parsed = {"raw": raw[:400]}
        return e.code, parsed


# ==================== 1. CRAZYGAMES ====================
def fetch_crazygames(secrets: dict) -> dict:
    cg = secrets.get("crazygames") or {}
    rt = cg.get("refresh_token")
    if not rt:
        return {"ok": False, "error": "missing refresh_token"}

    # Refresh Firebase ID token
    form = urllib.parse.urlencode({"grant_type": "refresh_token", "refresh_token": rt})
    st, tok = http_json(
        f"https://securetoken.googleapis.com/v1/token?key={CG_FIREBASE_API_KEY}",
        method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        data=form,
    )
    if st != 200 or not tok.get("id_token"):
        return {"ok": False, "error": f"firebase refresh HTTP {st}"}

    id_token = tok["id_token"]
    if tok.get("refresh_token") and tok["refresh_token"] != rt:
        cg["refresh_token"] = tok["refresh_token"]
        secrets["crazygames"] = cg
        save_json(SECRETS_PATH, secrets)

    def gql(op_name, variables):
        qs = urllib.parse.urlencode({
            "operationName": op_name,
            "variables": json.dumps(variables, separators=(",", ":")),
            "extensions": json.dumps(
                {"persistedQuery": {"version": 1, "sha256Hash": CG_HASHES[op_name]}},
                separators=(",", ":"),
            ),
        })
        return http_json(
            f"https://graph.crazygames.com/?{qs}",
            headers={
                "authorization": f"Bearer {id_token}",
                "content-type": "application/json",
                "origin": "https://developer.crazygames.com",
                "referer": "https://developer.crazygames.com/",
            },
        )

    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    now = datetime.now(timezone.utc)
    st1, subs_res = gql("GetMySubmissions", {})
    st2, stats_res = gql("myGamesStats", {"period": "ALL_TIME", "options": {"from": "2023-09-01", "until": today}})
    st3, rev_res = gql("GetMyGameRevenueBalances", {"input": {"month": now.month, "year": now.year}})

    if st1 != 200:
        return {"ok": False, "error": f"GQL submissions HTTP {st1}"}

    subs = ((subs_res.get("data") or {}).get("me") or {}).get("submissions") or []
    games_stats = ((stats_res.get("data") or {}).get("me") or {}).get("games") or []
    rev_games = ((rev_res.get("data") or {}).get("me") or {}).get("games") or []

    items = []
    for s in subs:
        b = s.get("latestNonDraftBuild") or {}
        items.append({
            "id": s.get("id"),
            "name": s.get("gameName"),
            "slug": s.get("slug"),
            "gameStatus": s.get("gameStatus"),
            "status": s.get("status"),
            "isFullLaunch": bool(s.get("isFullLaunch")),
            "hasActiveFeedback": bool(s.get("hasActiveFeedback")),
            "buildStatus": b.get("status"),
            "gameId": b.get("gameId"),
        })

    # Parse live stats / revenue if any games moved past submission
    total_plays = 0
    total_rev_usd = 0.0
    for g in games_stats:
        for k in ("plays", "totalPlays", "gameplays"):
            if isinstance(g.get(k), (int, float)):
                total_plays += int(g[k])
    for g in rev_games:
        for k in ("revenue", "balance", "totalRevenue", "adRevenue", "amount"):
            v = g.get(k)
            if isinstance(v, (int, float)):
                total_rev_usd += float(v)
            elif isinstance(v, dict) and isinstance(v.get("amount"), (int, float)):
                total_rev_usd += float(v["amount"])

    return {
        "ok": True,
        "submissions": items,
        "live_games_count": len(games_stats),
        "total_plays": total_plays,
        "revenue_usd": round(total_rev_usd, 2),
        "raw_stats_sample": games_stats[:3] if games_stats else [],
        "raw_rev_sample": rev_games[:3] if rev_games else [],
    }


# ==================== 2. PLAYGAMA ====================
def fetch_playgama(secrets: dict, cfg: dict) -> dict:
    pg = secrets.get("playgama") or {}
    at = pg.get("access_token")
    rt = pg.get("refresh_token")
    exp = pg.get("expires_at") or 0

    if not rt and not at:
        return {"ok": False, "error": "missing playgama token"}

    # Refresh Supabase token if expired or expiring within 5 min
    now_ts = int(time.time())
    if (not at) or (exp and now_ts >= int(exp) - 300):
        st, tok = http_json(
            f"{PG_SUPABASE_URL}/auth/v1/token?grant_type=refresh_token",
            method="POST",
            headers={
                "apikey": PG_SUPABASE_ANON_KEY,
                "Content-Type": "application/json",
            },
            data={"refresh_token": rt},
        )
        if st != 200 or not tok.get("access_token"):
            return {"ok": False, "error": f"supabase refresh HTTP {st}"}
        at = tok["access_token"]
        pg["access_token"] = at
        if tok.get("refresh_token"):
            pg["refresh_token"] = tok["refresh_token"]
        if tok.get("expires_at"):
            pg["expires_at"] = tok["expires_at"]
        secrets["playgama"] = pg
        save_json(SECRETS_PATH, secrets)

    hdrs = {
        "Authorization": f"Bearer {at}",
        "Origin": "https://developer.playgama.com",
        "Referer": "https://developer.playgama.com/",
    }

    # Fetch all apps from dashboard list
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    st_list, list_res = http_json(
        f"https://developer.playgama.com/api/dashboard/stats?limit=50&skip=0&statuses=[]&userId=[]&sort=updatedAt&order=desc&search=&dateFrom=2026-11-01&dateTo={today}",
        headers=hdrs,
    )
    if st_list == 401 and rt:
        # Force refresh once on 401
        st, tok = http_json(
            f"{PG_SUPABASE_URL}/auth/v1/token?grant_type=refresh_token",
            method="POST",
            headers={"apikey": PG_SUPABASE_ANON_KEY, "Content-Type": "application/json"},
            data={"refresh_token": rt},
        )
        if st == 200 and tok.get("access_token"):
            at = tok["access_token"]
            pg["access_token"] = at
            if tok.get("refresh_token"):
                pg["refresh_token"] = tok["refresh_token"]
            if tok.get("expires_at"):
                pg["expires_at"] = tok["expires_at"]
            secrets["playgama"] = pg
            save_json(SECRETS_PATH, secrets)
            hdrs["Authorization"] = f"Bearer {at}"
            st_list, list_res = http_json(
                f"https://developer.playgama.com/api/dashboard/stats?limit=50&skip=0&statuses=[]&userId=[]&sort=updatedAt&order=desc&search=&dateFrom=2026-11-01&dateTo={today}",
                headers=hdrs,
            )

    if st_list != 200:
        return {"ok": False, "error": f"playgama stats HTTP {st_list}"}

    apps_raw = list_res.get("applications") or []
    app_ids = [a["id"] for a in apps_raw] or cfg.get("playgama_app_ids") or []
    games = []
    total_plays = 0
    total_rev = 0.0

    for aid in app_ids:
        app_meta = next((a for a in apps_raw if a.get("id") == aid), {})
        st_s, s_stats = http_json(f"https://developer.playgama.com/api/applications/{aid}/sandbox/stats", headers=hdrs)
        st_sb, sb_info = http_json(f"https://developer.playgama.com/api/applications/{aid}/sandbox", headers=hdrs)
        st_p, pubs = http_json(f"https://developer.playgama.com/api/applications/{aid}/publications", headers=hdrs)

        bt = (s_stats.get("bridgeTotals") or {}) if st_s == 200 else {}
        tg = (s_stats.get("targets") or {}) if st_s == 200 else {}
        site = (sb_info.get("site") or {}) if st_sb == 200 else {}
        pub_list = pubs if (st_p == 200 and isinstance(pubs, list)) else []

        plays = int(bt.get("plays") or app_meta.get("totalGameplays") or 0)
        launches = int(bt.get("launches") or 0)
        avg_sec = int(bt.get("avgPlayTimeSec") or app_meta.get("avgPlaytime") or 0)
        earned = float(s_stats.get("earnedUsd") or app_meta.get("totalRevenue") or 0.0)
        total_plays += plays
        total_rev += earned

        games.append({
            "id": aid,
            "title": app_meta.get("title") or (site.get("revision") or {}).get("title") or aid,
            "publishState": s_stats.get("publishState") or app_meta.get("publishState"),
            "awaitingScreening": bool(s_stats.get("awaitingScreening")),
            "inCatalog": bool(app_meta.get("inCatalog")),
            "catalogAvailable": bool(s_stats.get("catalogAvailable")),
            "discoveryStatus": site.get("discoveryStatus"),
            "playUrl": site.get("url"),
            "plays": plays,
            "launches": launches,
            "avgPlayTimeSec": avg_sec,
            "earnedUsd": round(earned, 2),
            "likes": int(s_stats.get("likes") or 0),
            "dislikes": int(s_stats.get("dislikes") or 0),
            "targets": {
                "plays": (tg.get("plays") or {}).get("value"),
                "plays_goal": (tg.get("plays") or {}).get("goal"),
                "plays_met": bool((tg.get("plays") or {}).get("met")),
                "avg_sec": (tg.get("avgPlayTimeSec") or {}).get("value"),
                "avg_goal": (tg.get("avgPlayTimeSec") or {}).get("goal"),
                "avg_met": bool((tg.get("avgPlayTimeSec") or {}).get("met")),
                "ads": (tg.get("adShowsPerPlay") or {}).get("value"),
                "ads_goal": (tg.get("adShowsPerPlay") or {}).get("goal"),
                "ads_met": bool((tg.get("adShowsPerPlay") or {}).get("met")),
            },
            "publications_count": len(pub_list),
        })

    return {
        "ok": True,
        "games": games,
        "total_plays": total_plays,
        "revenue_usd": round(total_rev, 2),
    }


# ==================== 3. ITCH.IO ====================
def fetch_itchio(secrets: dict) -> dict:
    it = secrets.get("itchio") or {}
    key = it.get("api_key")
    if not key:
        return {"ok": False, "error": "missing itchio api_key"}

    st, res = http_json(f"https://itch.io/api/1/{key}/my-games")
    if st != 200 or "games" not in res:
        return {"ok": False, "error": f"itch.io HTTP {st}"}

    games = []
    total_views = 0
    total_dl = 0
    total_rev = 0.0
    for g in res.get("games") or []:
        views = int(g.get("views_count") or 0)
        dl = int(g.get("downloads_count") or 0)
        purch = int(g.get("purchases_count") or 0)
        earnings = g.get("earnings") or []
        rev_usd = 0.0
        for e in earnings:
            amt = float(e.get("amount") or 0) / 100.0
            rev_usd += amt
        total_views += views
        total_dl += dl
        total_rev += rev_usd
        games.append({
            "id": g.get("id"),
            "title": g.get("title"),
            "url": g.get("url"),
            "published": bool(g.get("published")),
            "views": views,
            "downloads": dl,
            "purchases": purch,
            "revenue_usd": round(rev_usd, 2),
        })

    return {
        "ok": True,
        "games": games,
        "total_views": total_views,
        "total_downloads": total_dl,
        "revenue_usd": round(total_rev, 2),
    }


# ==================== 4. POKI ====================
def fetch_poki(cfg: dict) -> dict:
    results = []
    for g in cfg.get("poki_games") or []:
        slug = g.get("slug")
        live = False
        try:
            req = urllib.request.Request(
                f"https://poki.com/en/g/{slug}",
                headers={"User-Agent": "Mozilla/5.0"},
            )
            with urllib.request.urlopen(req, timeout=10) as resp:
                live = resp.status == 200 and slug in resp.url
        except Exception:
            live = False
        results.append({
            "name": g.get("name"),
            "slug": slug,
            "submitted_at": g.get("submitted_at"),
            "email": g.get("email"),
            "live_on_poki": live,
        })
    return {"ok": True, "games": results}


# ==================== 5. QUOTECRAFT GMAIL REPLIES ====================
def fetch_quotecraft_inbox(secrets: dict) -> dict:
    gm = secrets.get("gmail_quotecraft") or {}
    addr = gm.get("email")
    pw = gm.get("app_password")
    if not addr or not pw:
        return {"ok": False, "error": "missing gmail creds"}
    try:
        m = imaplib.IMAP4_SSL("imap.gmail.com", 993, timeout=15)
        m.login(addr, pw)
        m.select("INBOX", readonly=True)
        # Search replies to our QuoteCraft threads since Dec 5 2026
        typ, data = m.search(None, '(SINCE "05-Dec-2026" SUBJECT "quote calculator")')
        ids1 = data[0].split() if (typ == "OK" and data and data[0]) else []
        typ2, data2 = m.search(None, '(SINCE "05-Dec-2026" SUBJECT "3D")')
        ids2 = data2[0].split() if (typ2 == "OK" and data2 and data2[0]) else []
        all_ids = sorted(set(ids1 + ids2), key=lambda x: int(x))
        replies = []
        bounces = 0
        for mid in all_ids[-20:]:
            _, msg_data = m.fetch(mid, "(BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE)])")
            raw_h = msg_data[0][1] if msg_data and isinstance(msg_data[0], tuple) else b""
            hdr = email.message_from_bytes(raw_h)
            frm = str(hdr.get("From") or "")
            subj = str(hdr.get("Subject") or "")
            if "mailer-daemon" in frm.lower() or "postmaster" in frm.lower():
                bounces += 1
            elif addr.lower() not in frm.lower():
                replies.append({"from": frm[:80], "subject": subj[:80]})
        m.logout()
        return {"ok": True, "replies_count": len(replies), "bounces": bounces, "replies": replies[-5:]}
    except Exception as e:
        return {"ok": False, "error": str(e)[:120]}


# ==================== FORMATTING & DISCORD ====================
def fmt_mmss(sec) -> str:
    if sec is None:
        return "—"
    sec = int(sec)
    return f"{sec // 60}:{sec % 60:02d}"


def build_embed(snap: dict) -> dict:
    cg = snap["crazygames"]
    pg = snap["playgama"]
    it = snap["itchio"]
    pk = snap["poki"]
    qc = snap["quotecraft"]

    total_rev = (
        (cg.get("revenue_usd") or 0)
        + (pg.get("revenue_usd") or 0)
        + (it.get("revenue_usd") or 0)
    )

    # Color: green if earning, blue if live/approved, gold if waiting review
    color = 0xF59E0B
    if total_rev > 0:
        color = 0x22C55E
    elif (cg.get("live_games_count", 0) > 0) or any(g.get("inCatalog") for g in pg.get("games", [])):
        color = 0x3B82F6

    fields = []

    # 1. CrazyGames
    if cg.get("ok"):
        lines = []
        for s in cg.get("submissions") or []:
            st_label = s.get("status") or s.get("gameStatus")
            phase = "Full Launch" if s.get("isFullLaunch") else ("Basic Launch" if s.get("gameStatus") == "PUBLISHED" else st_label)
            fb = " ⚠️ **FEEDBACK**" if s.get("hasActiveFeedback") else ""
            lines.append(f"**{s['name']}** (`#{s.get('gameId')}`) — `{phase}`{fb}")
        if cg.get("live_games_count", 0) > 0 or cg.get("total_plays", 0) > 0:
            lines.append(f"Plays: **{cg['total_plays']:,}** · Výdělek: **${cg['revenue_usd']:.2f}**")
        else:
            lines.append(f"Live her: **{cg.get('live_games_count', 0)}** · Výdělek: **${cg.get('revenue_usd', 0):.2f}**")
        cg_val = "\n".join(lines) or "Žádné hry"
    else:
        cg_val = f"⚠️ Chyba API: `{cg.get('error')}`"
    fields.append({"name": "🟣 CrazyGames", "value": cg_val, "inline": False})

    # 2. Playgama
    if pg.get("ok"):
        lines = []
        for g in pg.get("games") or []:
            t = g.get("targets") or {}
            status_str = "IN CATALOG ✅" if g.get("inCatalog") else (
                "Čeká na Content Check ⏳" if g.get("awaitingScreening") else f"Qualification ({g.get('publishState')})"
            )
            p_val = t.get("plays") if t.get("plays") is not None else g.get("plays", 0)
            a_val = fmt_mmss(t.get("avg_sec") if t.get("avg_sec") is not None else g.get("avgPlayTimeSec"))
            ad_val = f"{t['ads']:.2f}" if t.get("ads") is not None else "—"
            lines.append(
                f"**{g['title']}** — `{status_str}`\n"
                f"Plays: **{g['plays']}** (cíl {p_val}/{t.get('plays_goal') or 100}) · "
                f"Avg: **{a_val}** (/{fmt_mmss(t.get('avg_goal') or 630)}) · "
                f"Ads/play: **{ad_val}** (/{t.get('ads_goal') or 0.50})\n"
                f"Výdělek: **${g['earnedUsd']:.2f}** · 👍 {g['likes']} / 👎 {g['dislikes']}"
            )
        pg_val = "\n".join(lines) or "Žádné hry"
    else:
        pg_val = f"⚠️ Chyba API: `{pg.get('error')}`"
    fields.append({"name": "🟢 Playgama (Qualification → 20+ portálů)", "value": pg_val, "inline": False})

    # 3. itch.io
    if it.get("ok"):
        lines = []
        for g in it.get("games") or []:
            pub = "PUBLIC ✅" if g.get("published") else "DRAFT"
            lines.append(
                f"**[{g['title']}]({g['url']})** — `{pub}`\n"
                f"Views: **{g['views']}** · Downloads: **{g['downloads']}** · Výdělek: **${g['revenue_usd']:.2f}**"
            )
        it_val = "\n".join(lines) or "Žádné hry"
    else:
        it_val = f"⚠️ Chyba API: `{it.get('error')}`"
    fields.append({"name": "🔴 itch.io", "value": it_val, "inline": True})

    # 4. Poki
    pk_lines = []
    for g in pk.get("games") or []:
        st = "LIVE NA POKI 🚀" if g.get("live_on_poki") else f"Odesláno {g.get('submitted_at')} ⏳"
        pk_lines.append(f"**{g['name']}** — `{st}`")
    fields.append({"name": "🟡 Poki", "value": "\n".join(pk_lines) or "—", "inline": True})

    # 5. QuoteCraft inbox
    if qc.get("ok"):
        qc_val = f"Odpovědi v inboxu: **{qc['replies_count']}** (bounces: {qc['bounces']})"
        if qc.get("replies"):
            last = qc["replies"][-1]
            qc_val += f"\nPoslední: `{last['from'][:42]}`"
    else:
        qc_val = f"IMAP nedostupný ({qc.get('error')})"
    fields.append({"name": "📧 QuoteCraft US Outreach (51 doručeno)", "value": qc_val, "inline": False})

    now_local = datetime.now().strftime("%d.%m.%Y %H:%M:%S")
    return {
        "title": f"🎮 Portály & Příjmy — Live Tracker | Celkem ${total_rev:.2f}",
        "color": color,
        "fields": fields,
        "footer": {"text": f"Aktualizováno {now_local} · auto-kontrola každých 15 min"},
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


def detect_changes(prev: dict, curr: dict) -> list[str]:
    if not prev:
        return []
    alerts = []

    # CrazyGames status / feedback / revenue
    p_cg = {s["id"]: s for s in (prev.get("crazygames", {}).get("submissions") or [])}
    for s in (curr.get("crazygames", {}).get("submissions") or []):
        old = p_cg.get(s["id"])
        if not old:
            continue
        if old.get("status") != s.get("status") or old.get("gameStatus") != s.get("gameStatus"):
            alerts.append(f"🟣 **CrazyGames `{s['name']}` změna stavu:** `{old.get('status')}` → **`{s.get('status')}`** (`{s.get('gameStatus')}`)")
        if not old.get("isFullLaunch") and s.get("isFullLaunch"):
            alerts.append(f"🚀 **CrazyGames `{s['name']}` POSTOUPIL DO FULL LAUNCH!** Reklamy jedou na 100 %!")
        if not old.get("hasActiveFeedback") and s.get("hasActiveFeedback"):
            alerts.append(f"⚠️ **CrazyGames `{s['name']}` má QA FEEDBACK** — zkontroluj Developer Portal!")
    if (curr.get("crazygames", {}).get("revenue_usd") or 0) > (prev.get("crazygames", {}).get("revenue_usd") or 0):
        alerts.append(f"💰 **CrazyGames nový výdělek:** `${curr['crazygames']['revenue_usd']:.2f}`!")

    # Playgama screening / catalog / plays milestones / revenue
    p_pg = {g["id"]: g for g in (prev.get("playgama", {}).get("games") or [])}
    for g in (curr.get("playgama", {}).get("games") or []):
        old = p_pg.get(g["id"])
        if not old:
            continue
        if old.get("awaitingScreening") and not g.get("awaitingScreening"):
            alerts.append(f"🟢 **Playgama `{g['title']}` PROŠEL CONTENT CHECKEM!** Hra je v sekci New.")
        if not old.get("inCatalog") and g.get("inCatalog"):
            alerts.append(f"🚀 **Playgama `{g['title']}` JE V KATALOGU!** Distribuce na 20+ portálů odemčena!")
        if (g.get("earnedUsd") or 0) > (old.get("earnedUsd") or 0):
            alerts.append(f"💰 **Playgama `{g['title']}` výdělek:** `${g['earnedUsd']:.2f}`!")
        for m in (25, 50, 100, 500, 1000):
            if (old.get("plays") or 0) < m <= (g.get("plays") or 0):
                alerts.append(f"📈 **Playgama `{g['title']}` překonal {m} plays** (teď {g['plays']}, avg {fmt_mmss(g.get('avgPlayTimeSec'))})!")

    # itch.io views milestones / revenue
    p_it = {g["id"]: g for g in (prev.get("itchio", {}).get("games") or [])}
    for g in (curr.get("itchio", {}).get("games") or []):
        old = p_it.get(g["id"])
        if not old:
            continue
        for m in (25, 100, 500, 1000):
            if (old.get("views") or 0) < m <= (g.get("views") or 0):
                alerts.append(f"🔴 **itch.io `{g['title']}` překonal {m} views** ({g['views']})!")
        if (g.get("revenue_usd") or 0) > (old.get("revenue_usd") or 0):
            alerts.append(f"💰 **itch.io `{g['title']}` nový výdělek:** `${g['revenue_usd']:.2f}`!")

    # Poki live
    p_pk = {g["slug"]: g for g in (prev.get("poki", {}).get("games") or [])}
    for g in (curr.get("poki", {}).get("games") or []):
        old = p_pk.get(g["slug"])
        if old and not old.get("live_on_poki") and g.get("live_on_poki"):
            alerts.append(f"🟡🚀 **POKI `{g['name']}` JE LIVE NA POKI.COM!**")

    # QuoteCraft new reply
    if curr.get("quotecraft", {}).get("ok") and prev.get("quotecraft", {}).get("ok"):
        if curr["quotecraft"]["replies_count"] > prev["quotecraft"]["replies_count"]:
            last = (curr["quotecraft"].get("replies") or [{}])[-1]
            alerts.append(f"📧 **NOVÁ ODPOVĚĎ na QuoteCraft!** Od: `{last.get('from', '?')}` — `{last.get('subject', '')}`")

    return alerts


def get_webhook_url(secrets: dict, cfg: dict) -> str:
    if cfg.get("custom_webhook_url"):
        return cfg["custom_webhook_url"].strip()
    whs = secrets.get("webhooks") or {}
    key = cfg.get("webhook_key") or "goldnews_general"
    url = whs.get(key) or next(iter(whs.values()), "")
    if not url:
        raise RuntimeError("No Discord webhook configured in .secrets.json or config.json")
    return url.strip()


def discord_upsert_dashboard(webhook_url: str, state: dict, embed: dict, username: str):
    msg_id = state.get("dashboard_message_id")
    payload = {"username": username, "embeds": [embed]}
    if msg_id:
        st, res = http_json(f"{webhook_url}/messages/{msg_id}", method="PATCH", data=payload)
        if st in (200, 204):
            log(f"Discord dashboard PATCH OK (msg {msg_id})")
            return msg_id
        log(f"Discord PATCH failed HTTP {st}, creating new dashboard message")
    st, res = http_json(f"{webhook_url}?wait=true", method="POST", data=payload)
    if st not in (200, 201) or not res.get("id"):
        raise RuntimeError(f"Discord POST failed HTTP {st}: {res}")
    new_id = str(res["id"])
    state["dashboard_message_id"] = new_id
    log(f"Discord dashboard created (msg {new_id})")
    return new_id


def discord_send_alerts(webhook_url: str, alerts: list[str], username: str):
    if not alerts:
        return
    body = {
        "username": username,
        "content": "🔔 **NOVÁ UDÁLOST NA PORTÁLECH**\n" + "\n".join(alerts),
    }
    st, res = http_json(webhook_url, method="POST", data=body)
    log(f"Discord alert sent ({len(alerts)} events) -> HTTP {st}")


def run_once(no_discord=False):
    cfg = load_json(CONFIG_PATH, DEFAULT_CONFIG)
    if not CONFIG_PATH.exists():
        save_json(CONFIG_PATH, cfg)
    secrets = load_json(SECRETS_PATH, {})
    state = load_json(STATE_PATH, {})

    snap = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "crazygames": fetch_crazygames(secrets),
        "playgama": fetch_playgama(secrets, cfg),
        "itchio": fetch_itchio(secrets),
        "poki": fetch_poki(cfg),
        "quotecraft": fetch_quotecraft_inbox(secrets),
    }

    log(
        f"Snapshot: CG ok={snap['crazygames']['ok']} subs={len(snap['crazygames'].get('submissions', []))} | "
        f"PG ok={snap['playgama']['ok']} plays={snap['playgama'].get('total_plays', 0)} | "
        f"ITCH ok={snap['itchio']['ok']} views={snap['itchio'].get('total_views', 0)} | "
        f"QC replies={snap['quotecraft'].get('replies_count', '?')}"
    )

    alerts = detect_changes(state.get("last_snapshot") or {}, snap)
    embed = build_embed(snap)

    if not no_discord:
        wh = get_webhook_url(secrets, cfg)
        uname = cfg.get("dashboard_username") or "Game & Revenue Tracker"
        discord_upsert_dashboard(wh, state, embed, uname)
        if alerts and cfg.get("ping_on_change", True):
            discord_send_alerts(wh, alerts, uname)

    state["last_snapshot"] = snap
    state["last_run"] = snap["ts"]
    save_json(STATE_PATH, state)
    return snap, alerts


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true", help="Run once and exit")
    ap.add_argument("--dry-run", action="store_true", help="Fetch APIs without posting to Discord")
    ap.add_argument("--reset-message", action="store_true", help="Create fresh Discord dashboard message")
    args = ap.parse_args()

    if args.reset_message and STATE_PATH.exists():
        st = load_json(STATE_PATH, {})
        st.pop("dashboard_message_id", None)
        save_json(STATE_PATH, st)

    if args.once or args.dry_run:
        snap, alerts = run_once(no_discord=args.dry_run)
        if args.dry_run:
            print(json.dumps(snap, indent=2, ensure_ascii=False))
        return

    while True:
        try:
            run_once(no_discord=False)
        except Exception as e:
            log(f"ERROR in cycle: {e}")
        cfg = load_json(CONFIG_PATH, DEFAULT_CONFIG)
        time.sleep(max(60, int(cfg.get("poll_interval_sec", 900))))


if __name__ == "__main__":
    main()
