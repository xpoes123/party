"""Party social graph — FastAPI + SQLite, single file.

Guests scan a QR, pick who they are, tap others to connect. Connecting swaps
contact info (hidden until connected) and draws an edge on a live graph.
Host controls who's `present` via /admin. See docs/superpowers/specs.
"""
import asyncio
import base64
import json
import os
import random
import re
import secrets
import sqlite3
import time
import urllib.parse
from contextlib import closing

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

DB = os.path.join(os.path.dirname(__file__), "party.db")
STATIC = os.path.join(os.path.dirname(__file__), "static")
ADMIN_KEY = os.environ.get("PARTY_ADMIN_KEY", "letmein")

SPOTIFY_ID = os.environ.get("SPOTIFY_CLIENT_ID", "")
SPOTIFY_SECRET = os.environ.get("SPOTIFY_CLIENT_SECRET", "")
SPOTIFY_REDIRECT = os.environ.get("SPOTIFY_REDIRECT_URI", "https://party.djiang.xyz/spotify/callback")
SPOTIFY_SCOPES = "user-modify-playback-state user-read-playback-state user-read-currently-playing"

# base playlist the autopilot draws from when the guest queue runs low. dev-mode
# apps can't read playlist tracks via the API (403), so we scrape the public embed.
BASE_PLAYLIST_ID = os.environ.get("BASE_PLAYLIST_ID", "4SnVveu2gorR1fPe81Un4A")
AUTOPILOT_SEED = 10   # songs queued on first prime
AUTOPILOT_FLOOR = 3   # keep at least this many upcoming

app = FastAPI()


@app.middleware("http")
async def no_cache_html(request: Request, call_next):
    """Never cache the app pages/scenes — the wall is a long-lived tab and must
    pick up changes on reload. Static assets (/static) keep caching."""
    resp = await call_next(request)
    p = request.url.path
    if p == "/" or p.startswith(("/music", "/e/", "/wall", "/scene", "/welcome", "/admin")):
        resp.headers["Cache-Control"] = "no-store"
    return resp


def db():
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init():
    with closing(db()) as conn, conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS guests (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                present INTEGER NOT NULL DEFAULT 1,
                contacts TEXT NOT NULL DEFAULT '[]'
            );
            CREATE TABLE IF NOT EXISTS edges (
                a INTEGER NOT NULL,
                b INTEGER NOT NULL,
                weight INTEGER NOT NULL DEFAULT 50,
                PRIMARY KEY (a, b)
            );
            CREATE TABLE IF NOT EXISTS polls (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                question TEXT NOT NULL,
                opt_a TEXT NOT NULL,
                opt_b TEXT NOT NULL,
                active INTEGER NOT NULL DEFAULT 1
            );
            CREATE TABLE IF NOT EXISTS votes (
                poll_id INTEGER NOT NULL,
                guest_id INTEGER NOT NULL,
                choice TEXT NOT NULL,
                PRIMARY KEY (poll_id, guest_id)
            );
            CREATE TABLE IF NOT EXISTS songs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL,
                by_name TEXT NOT NULL DEFAULT '',
                played INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS arena_scores (
                name TEXT PRIMARY KEY,
                points INTEGER NOT NULL DEFAULT 0,
                wins INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS events (
                slug TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                starts TEXT NOT NULL DEFAULT '',
                place TEXT NOT NULL DEFAULT '',
                blurb TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS invites (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                slug TEXT NOT NULL REFERENCES events(slug) ON DELETE CASCADE,
                name TEXT NOT NULL,
                phone TEXT NOT NULL,
                token TEXT NOT NULL UNIQUE,
                status TEXT NOT NULL DEFAULT '',
                source TEXT NOT NULL DEFAULT 'invite',
                updated INTEGER NOT NULL DEFAULT 0,
                UNIQUE (slug, phone)
            );
            CREATE TABLE IF NOT EXISTS contacts (
                phone TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                tags TEXT NOT NULL DEFAULT '',
                hidden INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS games (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE,
                rules TEXT NOT NULL DEFAULT '',
                on_wheel INTEGER NOT NULL DEFAULT 0,
                liked INTEGER NOT NULL DEFAULT 0,
                played INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS ledger (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                night TEXT NOT NULL,
                name TEXT NOT NULL,
                venmo TEXT NOT NULL DEFAULT '',
                buyin REAL NOT NULL DEFAULT 0,
                cashout REAL,
                early INTEGER NOT NULL DEFAULT 0,
                cash REAL NOT NULL DEFAULT 0,
                UNIQUE (night, name)
            );
            """
        )
        # migrate older DBs that predate the weight column
        cols = [r["name"] for r in conn.execute("PRAGMA table_info(edges)")]
        if "weight" not in cols:
            conn.execute("ALTER TABLE edges ADD COLUMN weight INTEGER NOT NULL DEFAULT 50")
        # event details added after the first RSVP release
        cols = [r["name"] for r in conn.execute("PRAGMA table_info(events)")]
        for col in ("at", "address", "cover", "host", "theme", "ends"):  # at = local 'YYYY-MM-DDTHH:MM', ends = 'HH:MM'
            if col not in cols:
                conn.execute(f"ALTER TABLE events ADD COLUMN {col} TEXT NOT NULL DEFAULT ''")
        cols = [r["name"] for r in conn.execute("PRAGMA table_info(invites)")]
        if "plus" not in cols:  # how many +1s this guest may bring
            conn.execute("ALTER TABLE invites ADD COLUMN plus INTEGER NOT NULL DEFAULT 0")
        if "via" not in cols:  # invite id of the guest who brought this +1
            conn.execute("ALTER TABLE invites ADD COLUMN via INTEGER")
        if "mac" not in [r["name"] for r in conn.execute("PRAGMA table_info(contacts)")]:  # 0 = not yet on the Mac/iPhone
            conn.execute("ALTER TABLE contacts ADD COLUMN mac INTEGER NOT NULL DEFAULT 1")
        if "eta" not in cols:  # '' on time, else expected arrival 'HH:MM' (24h)
            conn.execute("ALTER TABLE invites ADD COLUMN eta TEXT NOT NULL DEFAULT ''")
        if "note" not in cols:  # host's line shown only on this guest's page, e.g. "we're at capacity"
            conn.execute("ALTER TABLE invites ADD COLUMN note TEXT NOT NULL DEFAULT ''")
        if "texted" not in cols:  # 1 once the "you're confirmed" text went out
            conn.execute("ALTER TABLE invites ADD COLUMN texted INTEGER NOT NULL DEFAULT 0")
        if "max_players" not in [r["name"] for r in conn.execute("PRAGMA table_info(games)")]:  # NULL = no limit
            conn.execute("ALTER TABLE games ADD COLUMN max_players INTEGER")
        if "even" not in [r["name"] for r in conn.execute("PRAGMA table_info(games)")]:  # team games need pairs
            conn.execute("ALTER TABLE games ADD COLUMN even INTEGER NOT NULL DEFAULT 0")
        if "cash" not in [r["name"] for r in conn.execute("PRAGMA table_info(ledger)")]:  # 1 = settles with the host in cash at the end
            conn.execute("ALTER TABLE ledger ADD COLUMN cash REAL NOT NULL DEFAULT 0")


init()


def pair(a, b):
    """Normalize an edge to (min, max) so it's undirected + unique."""
    a, b = int(a), int(b)
    if a == b:
        raise HTTPException(400, "can't connect to yourself")
    return (a, b) if a < b else (b, a)


def require_admin(request: Request):
    if request.headers.get("x-admin-key") != ADMIN_KEY:
        raise HTTPException(403, "bad admin key")


# ---- pages ----
@app.get("/music")
def index():
    return FileResponse(os.path.join(STATIC, "index.html"))


@app.get("/wall")
def wall():
    return FileResponse(os.path.join(STATIC, "wall.html"))


@app.get("/admin")
def admin():
    # page itself is harmless HTML; the admin API endpoints are what's gated
    # (via X-Admin-Key header). no-referrer so the ?key= bootstrap can't leak.
    return FileResponse(
        os.path.join(STATIC, "admin.html"),
        headers={"Referrer-Policy": "no-referrer"},
    )


# ---- state ----
@app.get("/roster")
def roster():
    """Everyone (present or not), for the identity picker. No contacts."""
    with closing(db()) as conn:
        rows = conn.execute("SELECT id, name, present FROM guests ORDER BY name").fetchall()
    return [{"id": r["id"], "name": r["name"], "present": bool(r["present"])} for r in rows]


@app.get("/guest/{gid}")
def guest_detail(gid: int):
    """Anyone's name + contacts — for tapping a node on the graph."""
    with closing(db()) as conn:
        r = conn.execute("SELECT id, name, contacts FROM guests WHERE id=?", (gid,)).fetchone()
    if not r:
        raise HTTPException(404, "no such guest")
    return {"id": r["id"], "name": r["name"], "contacts": json.loads(r["contacts"])}


@app.post("/guest")
async def add_self(request: Request):
    """Public self-add for walk-in +1s. Trust-based, present immediately."""
    name = str((await request.json()).get("name", "")).strip()
    if not name:
        raise HTTPException(400, "name required")
    with closing(db()) as conn, conn:
        cur = conn.execute("INSERT INTO guests (name, present, contacts) VALUES (?, 1, '[]')", (name[:40],))
    return {"ok": True, "id": cur.lastrowid}


@app.post("/checkin/{gid}")
def checkin(gid: int):
    """Guest self-check-in — marks themselves present. Trust-based, no auth."""
    with closing(db()) as conn, conn:
        cur = conn.execute("UPDATE guests SET present=1 WHERE id=?", (gid,))
        if cur.rowcount == 0:
            raise HTTPException(404, "no such guest")
    return {"ok": True}


@app.get("/state")
def state(me: int | None = None):
    """Present guests + edges. Contacts only revealed for `me`'s connections."""
    with closing(db()) as conn:
        guests = conn.execute(
            "SELECT id, name, contacts FROM guests WHERE present=1 ORDER BY name"
        ).fetchall()
        present_ids = {g["id"] for g in guests}
        edges = [
            {"a": r["a"], "b": r["b"], "weight": r["weight"]}
            for r in conn.execute("SELECT a, b, weight FROM edges").fetchall()
            if r["a"] in present_ids and r["b"] in present_ids
        ]
    # who is `me` connected to?
    connected = set()
    if me is not None:
        for e in edges:
            if e["a"] == me:
                connected.add(e["b"])
            elif e["b"] == me:
                connected.add(e["a"])
    out = []
    for g in guests:
        reveal = me is not None and (g["id"] == me or g["id"] in connected)
        out.append(
            {
                "id": g["id"],
                "name": g["name"],
                "connected": g["id"] in connected,
                "contacts": json.loads(g["contacts"]) if reveal else None,
            }
        )
    return {"guests": out, "edges": edges}


# ---- actions ----
@app.post("/connect")
async def connect(request: Request):
    body = await request.json()
    a, b = pair(body["a"], body["b"])
    w = max(0, min(100, int(body.get("weight", 50))))
    with closing(db()) as conn, conn:
        # OR IGNORE: a live connect never clobbers a preseeded weight
        conn.execute("INSERT OR IGNORE INTO edges (a, b, weight) VALUES (?, ?, ?)", (a, b, w))
    return {"ok": True}


@app.post("/disconnect")
async def disconnect(request: Request):
    body = await request.json()
    a, b = pair(body["a"], body["b"])
    with closing(db()) as conn, conn:
        conn.execute("DELETE FROM edges WHERE a=? AND b=?", (a, b))
    return {"ok": True}


@app.post("/profile/{gid}")
async def profile(gid: int, request: Request):
    body = await request.json()
    contacts = body.get("contacts", [])
    # keep only well-formed, non-empty rows
    clean = [
        {"label": str(c.get("label", "")).strip(), "value": str(c.get("value", "")).strip()}
        for c in contacts
        if str(c.get("value", "")).strip()
    ]
    with closing(db()) as conn, conn:
        cur = conn.execute(
            "UPDATE guests SET contacts=? WHERE id=?", (json.dumps(clean), gid)
        )
        if cur.rowcount == 0:
            raise HTTPException(404, "no such guest")
    return {"ok": True, "contacts": clean}


# ---- admin ----
@app.get("/admin/guests")
def admin_guests(request: Request):
    require_admin(request)
    with closing(db()) as conn:
        rows = conn.execute(
            "SELECT id, name, present, contacts FROM guests ORDER BY name"
        ).fetchall()
    return [
        {"id": r["id"], "name": r["name"], "present": bool(r["present"]),
         "contacts": json.loads(r["contacts"])}
        for r in rows
    ]


@app.post("/admin/guest")
async def admin_add_guest(request: Request):
    require_admin(request)
    body = await request.json()
    name = str(body.get("name", "")).strip()
    if not name:
        raise HTTPException(400, "name required")
    contacts = body.get("contacts", [])
    with closing(db()) as conn, conn:
        cur = conn.execute(
            "INSERT INTO guests (name, contacts) VALUES (?, ?)",
            (name, json.dumps(contacts)),
        )
    return {"ok": True, "id": cur.lastrowid}


@app.post("/admin/present/{gid}")
async def admin_present(gid: int, request: Request):
    require_admin(request)
    body = await request.json()
    present = 1 if body.get("present") else 0
    with closing(db()) as conn, conn:
        cur = conn.execute("UPDATE guests SET present=? WHERE id=?", (present, gid))
        if cur.rowcount == 0:
            raise HTTPException(404, "no such guest")
    return {"ok": True}


@app.get("/admin/edges")
def admin_edges(request: Request):
    require_admin(request)
    with closing(db()) as conn:
        rows = conn.execute("SELECT a, b, weight FROM edges").fetchall()
    return [{"a": r["a"], "b": r["b"], "weight": r["weight"]} for r in rows]


@app.post("/admin/edges/set")
async def admin_set_edges(request: Request):
    """Replace all of one person's connections. body: {person, links:[{other, weight}]}.
    weight 0 (or missing) removes that edge; >0 upserts it."""
    require_admin(request)
    body = await request.json()
    person = int(body["person"])
    with closing(db()) as conn, conn:
        for link in body.get("links", []):
            a, b = pair(person, link["other"])
            w = max(0, min(100, int(link.get("weight", 0))))
            if w > 0:
                conn.execute(
                    "INSERT INTO edges (a, b, weight) VALUES (?, ?, ?) "
                    "ON CONFLICT(a, b) DO UPDATE SET weight=excluded.weight",
                    (a, b, w),
                )
            else:
                conn.execute("DELETE FROM edges WHERE a=? AND b=?", (a, b))
    return {"ok": True}


# ---- polls ----
def _poll_row(conn, p, me):
    counts = {"a": 0, "b": 0}
    for r in conn.execute("SELECT choice, COUNT(*) c FROM votes WHERE poll_id=? GROUP BY choice", (p["id"],)):
        counts[r["choice"]] = r["c"]
    mine = None
    if me is not None:
        r = conn.execute("SELECT choice FROM votes WHERE poll_id=? AND guest_id=?", (p["id"], me)).fetchone()
        mine = r["choice"] if r else None
    return {"id": p["id"], "question": p["question"], "opt_a": p["opt_a"], "opt_b": p["opt_b"],
            "a": counts["a"], "b": counts["b"], "mine": mine}


@app.get("/polls")
def polls(me: int | None = None):
    with closing(db()) as conn:
        ps = conn.execute("SELECT * FROM polls WHERE active=1 ORDER BY id").fetchall()
        return [_poll_row(conn, p, me) for p in ps]


@app.post("/polls/vote")
async def vote(request: Request):
    body = await request.json()
    choice = body.get("choice")
    if choice not in ("a", "b"):
        raise HTTPException(400, "choice must be a or b")
    with closing(db()) as conn, conn:
        conn.execute(
            "INSERT INTO votes (poll_id, guest_id, choice) VALUES (?, ?, ?) "
            "ON CONFLICT(poll_id, guest_id) DO UPDATE SET choice=excluded.choice",
            (int(body["poll_id"]), int(body["me"]), choice),
        )
    return {"ok": True}


@app.get("/admin/polls")
def admin_polls(request: Request):
    require_admin(request)
    with closing(db()) as conn:
        ps = conn.execute("SELECT * FROM polls ORDER BY id").fetchall()
        return [{**_poll_row(conn, p, None), "active": bool(p["active"])} for p in ps]


@app.post("/admin/poll")
async def admin_add_poll(request: Request):
    require_admin(request)
    body = await request.json()
    q, a, b = body.get("question", "").strip(), body.get("opt_a", "").strip(), body.get("opt_b", "").strip()
    if not (q and a and b):
        raise HTTPException(400, "question and both options required")
    with closing(db()) as conn, conn:
        cur = conn.execute("INSERT INTO polls (question, opt_a, opt_b) VALUES (?, ?, ?)", (q, a, b))
    return {"ok": True, "id": cur.lastrowid}


@app.post("/admin/poll/{pid}")
async def admin_edit_poll(pid: int, request: Request):
    require_admin(request)
    body = await request.json()
    with closing(db()) as conn, conn:
        if body.get("delete"):
            conn.execute("DELETE FROM votes WHERE poll_id=?", (pid,))
            conn.execute("DELETE FROM polls WHERE id=?", (pid,))
        else:
            conn.execute("UPDATE polls SET active=? WHERE id=?", (1 if body.get("active") else 0, pid))
    return {"ok": True}


# ---- songs ----
@app.get("/songs")
def songs():
    with closing(db()) as conn:
        rows = conn.execute("SELECT * FROM songs WHERE played=0 ORDER BY id").fetchall()
    return [{"id": r["id"], "title": r["title"], "by": r["by_name"]} for r in rows]


@app.post("/songs")
async def add_song(request: Request):
    body = await request.json()
    title = body.get("title", "").strip()
    if not title:
        raise HTTPException(400, "title required")
    with closing(db()) as conn, conn:
        cur = conn.execute("INSERT INTO songs (title, by_name) VALUES (?, ?)",
                           (title[:120], body.get("by", "").strip()[:40]))
    return {"ok": True, "id": cur.lastrowid}


@app.post("/admin/song/{sid}")
async def admin_song(sid: int, request: Request):
    require_admin(request)
    body = await request.json()
    with closing(db()) as conn, conn:
        if body.get("delete"):
            conn.execute("DELETE FROM songs WHERE id=?", (sid,))
        else:
            conn.execute("UPDATE songs SET played=? WHERE id=?", (1 if body.get("played") else 0, sid))
    return {"ok": True}


# ---- spotify ----
_tok = {"cc": None, "cc_exp": 0, "user": None, "user_exp": 0}


def kv_get(k):
    with closing(db()) as conn:
        r = conn.execute("SELECT v FROM kv WHERE k=?", (k,)).fetchone()
    return r["v"] if r else None


def kv_set(k, v):
    with closing(db()) as conn, conn:
        conn.execute("INSERT INTO kv (k, v) VALUES (?, ?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, v))


def spotify_configured():
    return bool(SPOTIFY_ID and SPOTIFY_SECRET)


def _basic():
    return base64.b64encode(f"{SPOTIFY_ID}:{SPOTIFY_SECRET}".encode()).decode()


async def _post_token(data):
    async with httpx.AsyncClient(timeout=10) as cx:
        r = await cx.post("https://accounts.spotify.com/api/token", data=data,
                          headers={"Authorization": "Basic " + _basic()})
    if r.status_code != 200:
        raise HTTPException(502, f"spotify token error: {r.text[:200]}")
    return r.json()


async def cc_token():
    """App-only token for catalog search."""
    if _tok["cc"] and time.time() < _tok["cc_exp"]:
        return _tok["cc"]
    j = await _post_token({"grant_type": "client_credentials"})
    _tok["cc"], _tok["cc_exp"] = j["access_token"], time.time() + j["expires_in"] - 60
    return _tok["cc"]


async def user_token():
    """Host token for queue/playback, refreshed from the stored refresh token."""
    if _tok["user"] and time.time() < _tok["user_exp"]:
        return _tok["user"]
    refresh = kv_get("spotify_refresh")
    if not refresh:
        raise HTTPException(409, "spotify not connected")
    j = await _post_token({"grant_type": "refresh_token", "refresh_token": refresh})
    _tok["user"], _tok["user_exp"] = j["access_token"], time.time() + j["expires_in"] - 60
    if j.get("refresh_token"):
        kv_set("spotify_refresh", j["refresh_token"])
    return _tok["user"]


@app.get("/music/status")
def music_status():
    return {"configured": spotify_configured(), "connected": bool(kv_get("spotify_refresh")),
            "base": _base["loaded"], "primed": _base["primed"]}


@app.get("/spotify/login")
def spotify_login(request: Request):
    # browser navigation can't send headers, so gate via ?key= for this one
    if request.query_params.get("key") != ADMIN_KEY:
        raise HTTPException(403, "bad admin key")
    if not spotify_configured():
        raise HTTPException(409, "set SPOTIFY_CLIENT_ID / SPOTIFY_CLIENT_SECRET first")
    state = secrets.token_urlsafe(16)
    kv_set("spotify_state", state)
    url = "https://accounts.spotify.com/authorize?" + urllib.parse.urlencode({
        "client_id": SPOTIFY_ID, "response_type": "code", "redirect_uri": SPOTIFY_REDIRECT,
        "scope": SPOTIFY_SCOPES, "state": state})
    return RedirectResponse(url)


@app.get("/spotify/callback")
async def spotify_callback(code: str = "", state: str = "", error: str = ""):
    if error:
        return HTMLResponse(f"<h1>Spotify auth failed: {error}</h1>", status_code=400)
    if not state or state != kv_get("spotify_state"):
        raise HTTPException(400, "bad state")
    j = await _post_token({"grant_type": "authorization_code", "code": code,
                           "redirect_uri": SPOTIFY_REDIRECT})
    kv_set("spotify_refresh", j["refresh_token"])
    _tok["user"], _tok["user_exp"] = j["access_token"], time.time() + j["expires_in"] - 60
    return HTMLResponse(
        "<body style='background:#0a0714;color:#f5eeff;font-family:sans-serif;text-align:center;padding:20vh'>"
        "<h1 style='color:#7cf6a0'>✓ Spotify connected</h1>"
        "<p>Guests can now queue songs. Keep Spotify playing on any device.</p></body>")


def _track(t):
    imgs = (t.get("album") or {}).get("images") or []
    return {"uri": t["uri"], "title": t["name"],
            "artist": ", ".join(a["name"] for a in t.get("artists", [])),
            "art": (imgs[-1]["url"] if imgs else "")}


@app.get("/music/search")
async def music_search(q: str):
    if not spotify_configured():
        raise HTTPException(409, "spotify not configured")
    q = q.strip()
    if not q:
        return []
    async with httpx.AsyncClient(timeout=10) as cx:
        r = await cx.get("https://api.spotify.com/v1/search",
                         params={"q": q, "type": "track", "limit": 10},
                         headers={"Authorization": "Bearer " + await cc_token()})
    if r.status_code != 200:
        raise HTTPException(502, "search failed")
    return [_track(t) for t in r.json().get("tracks", {}).get("items", [])]


@app.post("/music/queue")
async def music_queue(request: Request):
    body = await request.json()
    uri = body.get("uri", "")
    if not uri.startswith("spotify:track:"):
        raise HTTPException(400, "bad track uri")
    tok = await user_token()
    async with httpx.AsyncClient(timeout=10) as cx:
        r = await cx.post("https://api.spotify.com/v1/me/player/queue",
                          params={"uri": uri}, headers={"Authorization": "Bearer " + tok})
    if r.status_code == 404:
        raise HTTPException(409, "no active device — start playing Spotify on a device first")
    if r.status_code not in (200, 204):
        raise HTTPException(502, f"queue failed: {r.text[:150]}")
    return {"ok": True}


@app.post("/music/control")
async def music_control(request: Request):
    """Host playback control: next / pause / play. Spotify's API can't remove a
    specific queued item, so 'master control' = skip + pause/play + see the queue."""
    require_admin(request)
    action = (await request.json()).get("action")
    verb, path = {"next": ("POST", "next"), "pause": ("PUT", "pause"),
                  "play": ("PUT", "play")}.get(action, (None, None))
    if not verb:
        raise HTTPException(400, "action must be next/pause/play")
    tok = await user_token()
    async with httpx.AsyncClient(timeout=10) as cx:
        r = await cx.request(verb, f"https://api.spotify.com/v1/me/player/{path}",
                             headers={"Authorization": "Bearer " + tok})
    if r.status_code == 404:
        raise HTTPException(409, "no active device")
    if r.status_code not in (200, 204):
        raise HTTPException(502, f"control failed: {r.text[:150]}")
    return {"ok": True}


_now_cache = {"t": 0.0, "v": None}


@app.get("/music/now")
async def music_now():
    """Now-playing + up-next for the wall/phones. Cached ~3s so many pollers
    (every guest on the songs tab + the wall) collapse into one Spotify call,
    keeping us well under the rate limit."""
    if not kv_get("spotify_refresh"):
        return {"connected": False, "playing": None, "queue": []}
    if _now_cache["v"] is not None and time.time() - _now_cache["t"] < 3:
        return _now_cache["v"]
    try:
        tok = await user_token()
        async with httpx.AsyncClient(timeout=10) as cx:
            r = await cx.get("https://api.spotify.com/v1/me/player/queue",
                             headers={"Authorization": "Bearer " + tok})
        if r.status_code == 200:
            j = r.json()
            cur = j.get("currently_playing")
            v = {"connected": True, "playing": _track(cur) if cur else None,
                 "queue": [_track(t) for t in (j.get("queue") or [])[:8]]}
        else:
            v = _now_cache["v"] or {"connected": True, "playing": None, "queue": []}
    except Exception:
        v = _now_cache["v"] or {"connected": True, "playing": None, "queue": []}
    _now_cache["t"], _now_cache["v"] = time.time(), v
    return v


@app.post("/music/reorder")
async def music_reorder(request: Request):
    """Reorder hack: Spotify has no queue-reorder endpoint, so replace playback
    with [current-song, *desired-order] via PUT play, resuming the current song
    at its position. body: {uris:[...]} = the desired up-next order."""
    require_admin(request)
    uris = [u for u in (await request.json()).get("uris", [])
            if isinstance(u, str) and u.startswith("spotify:track:")]
    tok = await user_token()
    async with httpx.AsyncClient(timeout=10) as cx:
        pb = await cx.get("https://api.spotify.com/v1/me/player",
                          headers={"Authorization": "Bearer " + tok})
        cur, pos = None, 0
        if pb.status_code == 200 and pb.content:
            j = pb.json()
            cur = (j.get("item") or {}).get("uri")
            pos = j.get("progress_ms") or 0
        body = {"uris": ([cur] if cur else []) + uris, "position_ms": pos}
        if not body["uris"]:
            raise HTTPException(400, "nothing to play")
        r = await cx.put("https://api.spotify.com/v1/me/player/play",
                         json=body, headers={"Authorization": "Bearer " + tok})
    if r.status_code == 404:
        raise HTTPException(409, "no active device")
    if r.status_code not in (200, 204):
        raise HTTPException(502, f"reorder failed: {r.text[:150]}")
    _now_cache["t"] = 0.0  # bust cache so the new order shows immediately
    return {"ok": True}


# ---- autopilot: keep music flowing from a base playlist ----
_base = {"order": [], "idx": 0, "primed": False, "loaded": 0}


async def load_base():
    """Scrape the public embed page for the base playlist's track URIs."""
    url = f"https://open.spotify.com/embed/playlist/{BASE_PLAYLIST_ID}"
    async with httpx.AsyncClient(timeout=12) as cx:
        r = await cx.get(url, headers={"User-Agent": "Mozilla/5.0"})
    m = re.search(r'id="__NEXT_DATA__"[^>]*>(.*?)</script>', r.text, re.S)
    if not m:
        return
    def find_list(o):
        if isinstance(o, dict):
            if isinstance(o.get("trackList"), list):
                return o["trackList"]
            for v in o.values():
                got = find_list(v)
                if got:
                    return got
        elif isinstance(o, list):
            for v in o:
                got = find_list(v)
                if got:
                    return got
    tl = find_list(json.loads(m.group(1))) or []
    uris = [t["uri"] for t in tl if str(t.get("uri", "")).startswith("spotify:track:")]
    random.shuffle(uris)
    _base["order"], _base["idx"], _base["loaded"] = uris, 0, len(uris)


def next_base_uri():
    if not _base["order"]:
        return None
    if _base["idx"] >= len(_base["order"]):
        random.shuffle(_base["order"])
        _base["idx"] = 0
    uri = _base["order"][_base["idx"]]
    _base["idx"] += 1
    return uri


async def autopilot():
    await asyncio.sleep(12)
    while True:
        try:
            if kv_get("spotify_refresh"):
                if not _base["order"]:
                    await load_base()
                if _base["order"]:
                    tok = await user_token()
                    async with httpx.AsyncClient(timeout=10) as cx:
                        q = await cx.get("https://api.spotify.com/v1/me/player/queue",
                                         headers={"Authorization": "Bearer " + tok})
                        if q.status_code == 200:
                            data = q.json()
                            # only act while something's actually playing on a device
                            if data.get("currently_playing"):
                                upcoming = len(data.get("queue") or [])
                                target = AUTOPILOT_SEED if not _base["primed"] else AUTOPILOT_FLOOR
                                added = 0
                                for _ in range(max(0, target - upcoming)):
                                    uri = next_base_uri()
                                    r = await cx.post("https://api.spotify.com/v1/me/player/queue",
                                                      params={"uri": uri},
                                                      headers={"Authorization": "Bearer " + tok})
                                    if r.status_code not in (200, 204):
                                        break
                                    added += 1
                                if added:  # seed-10 only "spends" once we actually top up a low queue
                                    _base["primed"] = True
        except Exception:
            pass
        await asyncio.sleep(60)


@app.on_event("startup")
async def _start_autopilot():
    asyncio.create_task(autopilot())


# ---- arena leaderboard ----
@app.post("/arena/win")
async def arena_win(request: Request):
    b = await request.json()
    name = str(b.get("name", "")).strip()
    if not name:
        raise HTTPException(400, "name required")
    w = max(1, min(12, int(b.get("weight", 1))))  # points = size of the field beaten
    with closing(db()) as conn, conn:
        conn.execute("INSERT INTO arena_scores (name, points, wins) VALUES (?, ?, 1) "
                     "ON CONFLICT(name) DO UPDATE SET points=points+?, wins=wins+1", (name, w, w))
    return {"ok": True}


@app.get("/arena/leaderboard")
def arena_leaderboard():
    with closing(db()) as conn:
        rows = conn.execute("SELECT name, points, wins FROM arena_scores "
                            "ORDER BY points DESC, wins DESC LIMIT 12").fetchall()
    return [{"name": r["name"], "points": r["points"], "wins": r["wins"]} for r in rows]


@app.post("/arena/reset")
def arena_reset(request: Request):
    require_admin(request)
    with closing(db()) as conn, conn:
        conn.execute("DELETE FROM arena_scores")
    return {"ok": True}


# ---- pages: wall deck, scenes, welcome ----
@app.get("/welcome")
def welcome():
    return FileResponse(os.path.join(STATIC, "welcome.html"))


@app.get("/scene/{name}")
def scene(name: str):
    path = os.path.join(STATIC, "scenes", os.path.basename(name) + ".html")
    if not os.path.exists(path):
        raise HTTPException(404, "no such scene")
    return FileResponse(path)


from rsvp import router as rsvp_router  # noqa: E402  (needs db/require_admin above)

app.include_router(rsvp_router)
from host import router as host_router  # noqa: E402

app.include_router(host_router)
app.mount("/static", StaticFiles(directory=STATIC), name="static")
