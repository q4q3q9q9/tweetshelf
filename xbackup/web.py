"""Web UI + JSON API. LAN-only, password protected. Run: uv run xb web"""
from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import os
import secrets
import shutil
import threading
import time
import zipfile
from pathlib import Path

from fastapi import Body, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from . import impact, jobs, manual, media, oauth, profile, settings, sidebar
from . import setup as xsetup
from .db import connect, get_meta, now, set_meta, tx
from .log import kv, log, setup as setup_logging
from .sync import held_posts, set_fetch_state, set_folder_policy
from .watch import (add_watch, ensure_start, estimate, filters_key, reaches_account_start, resolve_target,
                    set_backfill)
from .xapi import XClient, spending

WEB_DIR = Path(__file__).resolve().parent.parent / "web"
FILE_ROOTS = ("media", "thumbs", "avatars")
COOKIE = "xb_session"
PAGE_MAX_WAIT_S = 30        # a page request waits at most this long on X's rate limit
FOLDER_IMPORT_MAX = 3000    # links per "导入到文件夹" paste


# ------------------------------------------------------------------ password / session
def hash_password(pw: str, salt: bytes | None = None) -> str:
    salt = salt or secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", pw.encode(), salt, 300_000)
    return f"pbkdf2${salt.hex()}${dk.hex()}"


def check_password(pw: str, stored: str) -> bool:
    try:
        _, salt, dk = stored.split("$")
        return hmac.compare_digest(hash_password(pw, bytes.fromhex(salt)), stored)
    except ValueError:
        return False


def _cred(conn) -> str:
    """Fingerprint of the current password(s): sessions opened with another one are void."""
    src = (os.environ.get("XB_PASSWORD") or "") + "|" + (get_meta(conn, "web_password_hash") or "")
    return hashlib.sha256(("xb-session:" + src).encode()).hexdigest()[:24]


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def open_session(conn, days: int) -> str:
    token = secrets.token_urlsafe(32)
    now_s = int(time.time())
    conn.execute("DELETE FROM web_sessions WHERE expires_at <= ?", (now_s,))
    conn.execute("INSERT INTO web_sessions(token_hash,cred,expires_at,created_at) VALUES(?,?,?,?)",
                 (_token_hash(token), _cred(conn), now_s + days * 86400, now()))
    return token


def session_valid(conn, token: str | None) -> bool:
    if not token:
        return False
    r = conn.execute("SELECT cred, expires_at FROM web_sessions WHERE token_hash=?", (_token_hash(token),)).fetchone()
    return bool(r) and r["expires_at"] > time.time() and hmac.compare_digest(r["cred"], _cred(conn))


# ------------------------------------------------------------------ helpers
def _row(r) -> dict:
    return {k: r[k] for k in r.keys()}


def _file_url(rel: str | None) -> str | None:
    return f"/files/{rel}" if rel else None


def _user_out(r) -> dict:
    return {"id": r["user_id"], "username": r["username"], "name": r["display_name"] or r["username"],
            "bio": r["bio"], "url": r["url"], "location": r["location"], "status": r["status"],
            "avatar": _file_url(r["avatar_path"]), "followers": r["followers_count"],
            "following": r["following_count"], "tweet_count": r["tweet_count"],
            "profile_fetched_at": r["profile_fetched_at"]}


def _media_for(conn, ids: list[str]) -> dict[str, list]:
    out: dict[str, list] = {i: [] for i in ids}
    if not ids:
        return out
    q = ",".join("?" * len(ids))
    for m in conn.execute(
            f"""SELECT tm.tweet_id, tm.position, m.* FROM tweet_media tm JOIN media m USING(media_key)
                WHERE tm.tweet_id IN ({q}) ORDER BY tm.tweet_id, tm.position""", ids):
        out[m["tweet_id"]].append(_media_out(m))
    return out


def _media_out(m) -> dict:
    return {
        "type": m["type"], "w": m["width"], "h": m["height"], "duration_ms": m["duration_ms"],
        "src": _file_url(m["local_path"]), "thumb": _file_url(m["thumb_path"] or (m["local_path"] if m["type"] == "photo" else None)),
        "status": m["download_status"], "alt": m["alt_text"], "key": m["media_key"],
        "bytes": m["bytes"], "skip": m["skip_reason"],
        # over the size limit, and the server did not say the size: bytes is only a lower bound
        "bytes_min": bool(m["skip_reason"] == "too_large" and "size unknown" in (m["last_error"] or ""))}


def _media_by_key(conn, keys: list[str]) -> dict[str, dict]:
    if not keys:
        return {}
    return {m["media_key"]: _media_out(m) for m in conn.execute(
        f"SELECT * FROM media WHERE media_key IN ({','.join('?' * len(keys))})", keys)}


def _running_out(cfg) -> dict | None:
    """The running job for the page; while media downloads in this process, with its progress."""
    r = jobs.running(cfg)
    if r and r.get("step") == "media" and media.PROGRESS.active:
        p = media.PROGRESS.snapshot(media.PROGRESS.seq)
        r = {**r, "media": {"done": p["done"], "total": p["total"]}}
    return r


def _tweets_out(conn, rows) -> list[dict]:
    rows = list(rows)
    ids = [r["tweet_id"] for r in rows]
    # a retweet is shown as the post it retweets (stored as a referenced post), marked with who
    # retweeted it; the retweet's own text is only a truncated "RT @name: ..." copy
    originals = {}
    rt_ids = [r["retweeted_id"] for r in rows if r["retweeted_id"]]
    if rt_ids:
        q = ",".join("?" * len(rt_ids))
        for r in conn.execute(f"SELECT * FROM tweets WHERE tweet_id IN ({q})", rt_ids):
            originals[r["tweet_id"]] = r
    shown = {r["tweet_id"]: originals.get(r["retweeted_id"], r) if r["retweeted_id"] else r for r in rows}
    quoted_ids = [v["quoted_id"] for v in shown.values() if v["quoted_id"]]
    media_of = _media_for(conn, ids + list(originals) + quoted_ids)
    users = {}
    quoted = {}
    if quoted_ids:
        q = ",".join("?" * len(quoted_ids))
        for r in conn.execute(f"SELECT * FROM tweets WHERE tweet_id IN ({q})", quoted_ids):
            quoted[r["tweet_id"]] = r
    folders: dict[str, list] = {}
    tags: dict[str, list] = {}
    if ids:
        q = ",".join("?" * len(ids))
        for r in conn.execute(f"""SELECT tf.tweet_id, f.folder_id, f.name FROM tweet_folders tf
                                  JOIN folders f USING(folder_id) WHERE tf.tweet_id IN ({q}) ORDER BY f.name""", ids):
            tags.setdefault(r["tweet_id"], []).append({"id": r["folder_id"], "name": r["name"]})
    if ids:
        q = ",".join("?" * len(ids))
        for r in conn.execute(f"""SELECT tf.tweet_id, f.folder_id, f.name FROM tweet_x_folders tf
                                  JOIN x_folders f USING(folder_id) WHERE tf.tweet_id IN ({q})""", ids):
            folders.setdefault(r["tweet_id"], []).append({"id": r["folder_id"], "name": r["name"]})

    def user(uid):
        if uid not in users:
            u = conn.execute("SELECT * FROM users WHERE user_id=?", (uid,)).fetchone()
            users[uid] = {"id": uid, "username": u["username"], "name": u["display_name"] or u["username"],
                          "avatar": _file_url(u["avatar_path"]), "status": u["status"]} if u else None
        return users[uid]

    out = []
    for r in rows:
        v = shown[r["tweet_id"]]                     # what to display (the original for a retweet)
        qt = quoted.get(v["quoted_id"]) if v["quoted_id"] else None
        out.append({
            "id": r["tweet_id"], "text": v["text"], "created_at": r["created_at"], "lang": v["lang"],
            "url": v["url"], "author": user(v["author_id"]), "media": media_of.get(v["tweet_id"], []),
            "retweeted_by": user(r["author_id"]) if v is not r else None,
            "bookmarked": bool(r["is_bookmarked"]), "folders": folders.get(r["tweet_id"], []),
            "tags": tags.get(r["tweet_id"], []),
            "is_reply": bool(v["reply_to_id"]),
            "partial": bool(v["partial"]),
            "quoted": {"id": qt["tweet_id"], "text": qt["text"], "author": user(qt["author_id"]),
                       "media": media_of.get(qt["tweet_id"], [])[:4], "url": qt["url"]} if qt else
                      ({"id": v["quoted_id"], "missing": True} if v["quoted_id"] else None),
        })
    return out


def delete_posts(conn, ids) -> set[str]:
    """Delete posts locally (inside the caller's transaction). They go on the ignore list so no
    later sync stores them again. Returns media files (relative paths) that no remaining post
    uses; the caller removes them after the commit."""
    files: set[str] = set()
    for tid in ids:
        conn.execute("INSERT OR IGNORE INTO ignored_tweets(tweet_id,ignored_at) VALUES(?,?)", (tid, now()))
        conn.execute("DELETE FROM tweet_x_folders WHERE tweet_id=?", (tid,))
        conn.execute("DELETE FROM owned_items WHERE tweet_id=?", (tid,))
        mk = [r[0] for r in conn.execute("SELECT media_key FROM tweet_media WHERE tweet_id=?", (tid,))]
        conn.execute("DELETE FROM tweets WHERE tweet_id=?", (tid,))      # cascades tweet_media
        for k in mk:
            # the same media object can belong to several posts (quotes, retweets): keep it
            if conn.execute("SELECT 1 FROM tweet_media WHERE media_key=?", (k,)).fetchone():
                continue
            row = conn.execute("SELECT local_path, thumb_path FROM media WHERE media_key=?", (k,)).fetchone()
            conn.execute("DELETE FROM media WHERE media_key=?", (k,))
            for col in ("local_path", "thumb_path"):
                path = row[col] if row else None
                # a file may also be shared by other media rows through sha256 dedup
                if path and not conn.execute(f"SELECT 1 FROM media WHERE {col}=?", (path,)).fetchone():
                    files.add(path)
    return files


# ------------------------------------------------------------------ app
def create_app(cfg) -> FastAPI:
    setup_logging(cfg.data_dir)
    app = FastAPI(title="xbackup", docs_url=None, redoc_url=None, openapi_url=None)
    wcfg = cfg.raw.get("web") or {}
    nets = [ipaddress.ip_network(n) for n in wcfg.get("allow_networks", ["127.0.0.0/8", "::1/128"])]
    session_days = int(wcfg.get("session_days", 30))
    balance_cache = {"at": 0.0, "usd": None}
    resolve_lock = threading.Lock()

    local = threading.local()      # one sqlite connection per worker thread

    def db():
        conn = getattr(local, "conn", None)
        if conn is None:
            conn = local.conn = connect(cfg.db_path)
        settings.apply(cfg, conn)
        return conn

    @app.middleware("http")
    async def gate(request: Request, call_next):
        ip = request.client.host if request.client else "0.0.0.0"
        try:
            addr = ipaddress.ip_address(ip)
            if addr.version == 6 and addr.ipv4_mapped:
                addr = addr.ipv4_mapped
            allowed = any(addr in n for n in nets)
        except ValueError:
            allowed = False
        if not allowed:
            log.warning(kv("web.denied_ip", ip=ip, path=request.url.path))
            return Response("forbidden", status_code=403)
        path = request.url.path
        public = path in ("/", "/api/auth", "/api/login") or path.startswith("/static/")
        if not public and not session_valid(db(), request.cookies.get(COOKIE)):
            return JSONResponse({"error": "login required"}, status_code=401)
        resp = await call_next(request)
        if path.startswith("/static/"):
            resp.headers["Cache-Control"] = "no-cache"      # revalidate so UI updates show up
        resp.headers["X-Robots-Tag"] = "noindex, nofollow"
        resp.headers["Referrer-Policy"] = "no-referrer"
        resp.headers["X-Content-Type-Options"] = "nosniff"
        return resp

    # ---------------- auth
    @app.get("/api/auth")
    def auth_state(request: Request):
        return {"logged_in": session_valid(db(), request.cookies.get(COOKIE))}

    fails: dict[str, list[float]] = {}

    @app.post("/api/login")
    def login(request: Request, body: dict = Body(...)):
        ip = request.client.host if request.client else "?"
        recent = [t for t in fails.get(ip, []) if t > time.time() - 600]
        if len(recent) >= 8:
            raise HTTPException(429, "too many attempts; wait 10 minutes")
        conn = db()
        pw = str(body.get("password") or "")
        env_pw = os.environ.get("XB_PASSWORD")
        stored = get_meta(conn, "web_password_hash")
        ok = bool((env_pw and hmac.compare_digest(pw.encode(), env_pw.encode()))
                  or (stored and check_password(pw, stored)))
        if not ok:
            fails.setdefault(ip, []).append(time.time())
            log.warning(kv("web.login_failed", ip=ip))
            raise HTTPException(401, "密码不对")
        resp = JSONResponse({"ok": True})
        resp.set_cookie(COOKIE, open_session(conn, session_days), max_age=session_days * 86400,
                        httponly=True, samesite="strict")
        return resp

    @app.post("/api/logout")
    def logout(request: Request):
        token = request.cookies.get(COOKIE)
        if token:
            db().execute("DELETE FROM web_sessions WHERE token_hash=?", (_token_hash(token),))
        resp = JSONResponse({"ok": True})
        resp.delete_cookie(COOKIE)
        return resp

    # ---------------- browse
    @app.get("/api/tweets")
    def tweets(view: str = "all", folder: str | None = None, user: str | None = None, bm: int = 0, tag: str | None = None,
               q: str | None = None, before: str | None = None, after: str | None = None, limit: int = 40,
               hide_rt: int = 0, hide_re: int = 0, hide_qt: int = 0):
        conn = db()
        where = ["t.tweet_id IN (SELECT tweet_id FROM tweet_sources WHERE source <> 'referenced')"]
        args: list = []
        if view == "bookmarks" or bm:
            where.append("b.tweet_id IS NOT NULL")
        if view == "tag" and tag:
            where.append("t.tweet_id IN (SELECT tweet_id FROM tweet_folders WHERE folder_id=?)")
            args.append(int(tag))
        if view in ("likes", "mine"):
            where.append("t.tweet_id IN (SELECT tweet_id FROM owned_items WHERE kind=?)")
            args.append("like" if view == "likes" else "mine")
        if view == "manual":
            where.append("t.tweet_id IN (SELECT tweet_id FROM tweet_sources WHERE source='manual')")
        if view == "folder" and folder:
            where.append("t.tweet_id IN (SELECT tweet_id FROM tweet_x_folders WHERE folder_id=?)")
            args.append(folder)
        if user:
            where = ["1=1"] + where[1:]           # a user's page also shows quoted-only posts of theirs
            where.append("t.author_id=?")
            args.append(user)
        # display filters (a user's page): nothing is deleted, the posts are just not listed
        if hide_rt:
            where.append("t.retweeted_id IS NULL")
        if hide_re:
            where.append("t.reply_to_id IS NULL")
        if hide_qt:
            where.append("t.quoted_id IS NULL")
        if q:
            q = q.strip()
            if len(q) >= 3:
                where.append("t.rowid IN (SELECT rowid FROM tweets_fts WHERE tweets_fts MATCH ?)")
                args.append('"' + q.replace('"', '""') + '"')
            else:
                where.append("t.text LIKE ?")
                args.append(f"%{q}%")
        # cursors are "created_at|tweet_id"; a bare date means "from that day"
        order = "DESC"
        if before:
            ca, _, tid = before.partition("|")
            if not tid:
                ca = ca + "T23:59:59.999Z" if len(ca) == 10 else ca
                tid = "99999999999999999999"
            where.append("(t.created_at < ? OR (t.created_at = ? AND t.tweet_id < ?))")
            args += [ca, ca, tid]
        elif after:
            ca, _, tid = after.partition("|")
            if not tid:
                ca = ca + "T00:00:00.000Z" if len(ca) == 10 else ca
                tid = ""
            where.append("(t.created_at > ? OR (t.created_at = ? AND t.tweet_id > ?))")
            args += [ca, ca, tid]
            order = "ASC"
        limit = max(1, min(limit, 100))
        rows = conn.execute(
            f"""SELECT t.*, (b.tweet_id IS NOT NULL) AS is_bookmarked FROM tweets t
                LEFT JOIN bookmarks b USING(tweet_id) WHERE {' AND '.join(where)}
                ORDER BY t.created_at {order}, t.tweet_id {order} LIMIT ?""", (*args, limit + 1)).fetchall()
        more = len(rows) > limit
        rows = rows[:limit]
        if order == "ASC":
            rows = rows[::-1]
        items = _tweets_out(conn, rows)
        cur = lambda r: f"{r['created_at']}|{r['tweet_id']}"
        if not rows:
            return {"items": [], "older": None, "newer": None}
        if order == "DESC":
            older = cur(rows[-1]) if more else None
            newer = cur(rows[0]) if before else None      # anchored: there may be newer posts
        else:
            older = cur(rows[-1])
            newer = cur(rows[0]) if more else None
        return {"items": items, "older": older, "newer": newer}

    @app.delete("/api/tweets/{tid}")
    def delete_tweet(tid: str):
        conn = db()
        with tx(conn):
            files = delete_posts(conn, [tid])
        for f in files:
            (cfg.media_dir / f).unlink(missing_ok=True)
        log.info(kv("web.delete_tweet", tweet_id=tid, files=len(files)))
        return {"ok": True}

    # ---------------- following list (pick accounts to archive)
    @app.get("/api/following")
    def following_list():
        conn = db()
        rows = conn.execute(
            """SELECT u.*, f.synced_at, COALESCE(w.enabled,0) AS watched, w.backfill_mode,
                      (SELECT COUNT(*) FROM tweets t WHERE t.author_id=u.user_id) AS stored
               FROM following f JOIN users u USING(user_id)
               LEFT JOIN watch_users w ON w.user_id=u.user_id
               ORDER BY watched DESC, u.display_name COLLATE NOCASE""").fetchall()
        synced = get_meta(conn, "following_synced_at")
        return {"synced_at": synced, "users": [{**_user_out(r), "watched": bool(r["watched"]),
                                                "stored": r["stored"]} for r in rows]}

    @app.post("/api/following/apply")
    def following_apply(body: dict = Body(...)):
        """Start archiving the picked accounts (with the default backfill), stop the unpicked."""
        conn = db()
        d = settings.current(cfg)
        mode, value = d["watch.default_backfill"], d["watch.default_value"]
        added = 0
        for uid in body.get("add") or []:
            if conn.execute("SELECT 1 FROM users WHERE user_id=?", (uid,)).fetchone():
                w = conn.execute("SELECT enabled FROM watch_users WHERE user_id=?", (uid,)).fetchone()
                if w:                                   # known before: just turn it back on
                    conn.execute("UPDATE watch_users SET enabled=1 WHERE user_id=?", (uid,))
                else:
                    add_watch(conn, uid, mode, value if mode in ("count", "months") else None,
                              retweets=d["watch.default_retweets"], replies=d["watch.default_replies"])
                added += 1
        removed = 0
        for uid in body.get("remove") or []:
            removed += conn.execute("UPDATE watch_users SET enabled=0 WHERE user_id=?", (uid,)).rowcount
        log.info(kv("following.apply", added=added, removed=removed))
        return {"added": added, "removed": removed}

    # ---------------- local tags (stored in the `folders` / `tweet_folders` tables)
    @app.get("/api/tags")
    def tags():
        rows = db().execute("""SELECT f.folder_id AS id, f.name,
                                      (SELECT COUNT(*) FROM tweet_folders tf WHERE tf.folder_id=f.folder_id) AS count
                               FROM folders f ORDER BY f.sort_order, f.name COLLATE NOCASE""").fetchall()
        return [_row(r) for r in rows]

    def _tag_name(body) -> str:
        name = str(body.get("name", "")).strip()
        if not name or len(name) > 30:
            raise HTTPException(400, "标签名 1～30 个字")
        return name

    @app.post("/api/tags")
    def tag_create(body: dict = Body(...)):
        conn = db()
        name = _tag_name(body)
        conn.execute("INSERT OR IGNORE INTO folders(name,created_at) VALUES(?,?)", (name, now()))
        r = conn.execute("SELECT folder_id AS id, name FROM folders WHERE name=?", (name,)).fetchone()
        return _row(r)

    @app.patch("/api/tags/{tag_id}")
    def tag_rename(tag_id: int, body: dict = Body(...)):
        conn = db()
        name = _tag_name(body)
        if conn.execute("SELECT 1 FROM folders WHERE name=? AND folder_id<>?", (name, tag_id)).fetchone():
            raise HTTPException(409, "已经有同名标签")
        conn.execute("UPDATE folders SET name=? WHERE folder_id=?", (name, tag_id))
        return {"ok": True}

    @app.delete("/api/tags/{tag_id}")
    def tag_delete(tag_id: int):
        conn = db()
        with tx(conn):
            conn.execute("DELETE FROM tweet_folders WHERE folder_id=?", (tag_id,))
            conn.execute("DELETE FROM folders WHERE folder_id=?", (tag_id,))
        return {"ok": True}

    @app.post("/api/tweets/{tid}/tags")
    def tweet_tag_add(tid: str, body: dict = Body(...)):
        """Tag a post: by tag id, or by name (created when new)."""
        conn = db()
        if body.get("id"):
            tag_id = int(body["id"])
        else:
            name = _tag_name(body)
            conn.execute("INSERT OR IGNORE INTO folders(name,created_at) VALUES(?,?)", (name, now()))
            tag_id = conn.execute("SELECT folder_id FROM folders WHERE name=?", (name,)).fetchone()[0]
        if not conn.execute("SELECT 1 FROM tweets WHERE tweet_id=?", (tid,)).fetchone():
            raise HTTPException(404, "unknown post")
        conn.execute("INSERT OR IGNORE INTO tweet_folders(tweet_id,folder_id,added_at) VALUES(?,?,?)", (tid, tag_id, now()))
        return {"ok": True, "id": tag_id}

    @app.delete("/api/tweets/{tid}/tags/{tag_id}")
    def tweet_tag_remove(tid: str, tag_id: int):
        db().execute("DELETE FROM tweet_folders WHERE tweet_id=? AND folder_id=?", (tid, tag_id))
        return {"ok": True}

    @app.post("/api/manual")
    def save_manual(body: dict = Body(...)):
        ids = manual.parse_ids(str(body.get("text", "")))
        if not ids:
            raise HTTPException(400, "没有找到推文链接或 ID")
        if len(ids) > 300:
            raise HTTPException(400, "一次最多 300 条")
        conn = db()
        with XClient(cfg, conn, job_key="manual") as cli:
            cli.max_wait_s = PAGE_MAX_WAIT_S
            try:
                r = manual.save_posts(cli, conn, ids, before_paid=cli.preflight)
            except Exception as e:
                raise HTTPException(400, f"{type(e).__name__}: {e}"[:300])
        if r["fetched"] or r["recovered"]:
            try:
                jobs.run_in_background(cfg, "media")
                r["media"] = "started"
            except RuntimeError:
                r["media"] = "queued"      # the running job downloads media at its end
        return r

    @app.get("/api/media/progress")
    def media_progress(since: int = 0, epoch: str = ""):
        """Light poll for the page while media downloads: in memory, plus the rows of media
        whose state changed since `since` (so cards update without reloading the page)."""
        P = media.PROGRESS
        since = max(0, since)
        # a cursor from before a restart (another epoch, even at 0, or ahead of this process's
        # count) says nothing about what changed since: the page reloads its state
        reset = bool(epoch and epoch != P.epoch) or since > P.seq
        if reset:
            # the page reloads everything it shows (lost), so it continues from here
            p = P.snapshot(P.seq)
            keys, cursor, more, lost = [], P.seq, False, True
        else:
            p = P.snapshot(since)
            keys, cursor, more, lost = P.changes(since, 200)
        p.pop("finished"), p.pop("lost")
        # seq: where the next call continues (only as far as returned); more: call again now;
        # lost: changes were dropped before this page asked, so it reloads what it shows
        return {**p, "seq": cursor, "epoch": P.epoch, "more": more, "lost": lost,
                "running": _running_out(cfg), "media": _media_by_key(db(), keys)}

    @app.post("/api/media/state")
    def media_state(body: dict = Body(...)):
        """Current state of the given media (the page reloads what it shows after `lost`)."""
        keys = list(dict.fromkeys(str(k) for k in (body.get("keys") or [])))[:500]
        return {"media": _media_by_key(db(), keys)}

    @app.post("/api/media/sizes")
    def media_sizes(body: dict = Body(...)):
        """Sizes of media not downloaded yet (one free HEAD request to X's CDN each, then kept)."""
        keys = list(dict.fromkeys(str(k) for k in (body.get("keys") or [])))[:60]
        return {"sizes": media.probe_sizes(cfg, db(), keys)}

    @app.post("/api/media/download")
    def media_force_many(body: dict = Body(...)):
        """Download several media items (e.g. all of one post) regardless of size limit / policy."""
        keys = [str(k) for k in (body.get("keys") or [])][:50]
        conn = db()
        n = 0
        with tx(conn):
            for k in keys:
                n += conn.execute("UPDATE media SET download_status='pending', skip_reason='forced', attempts=0 "
                                  "WHERE media_key=? AND download_status<>'done'", (k,)).rowcount
        if not n:
            raise HTTPException(404, "already downloaded or unknown")
        log.info(kv("media.force", count=n))
        try:
            jobs.run_in_background(cfg, "media")
            return {"queued": n, "started": True}
        except RuntimeError:
            return {"queued": n, "started": False}

    @app.post("/api/media/{key}/download")
    def media_force(key: str):
        """Download one media item regardless of the size limit / folder policy."""
        cur = db().execute("UPDATE media SET download_status='pending', skip_reason='forced', attempts=0 "
                           "WHERE media_key=? AND download_status<>'done'", (key,))
        if not cur.rowcount:
            raise HTTPException(404, "already downloaded or unknown")
        log.info(kv("media.force", media_key=key))
        try:
            jobs.run_in_background(cfg, "media")
            return {"queued": True, "started": True}
        except RuntimeError:
            return {"queued": True, "started": False}   # picked up when the running job reaches media

    @app.get("/api/users")
    def users(q: str = "", limit: int = 50):
        conn = db()
        q = q.strip()
        base = """SELECT u.*, (SELECT COUNT(*) FROM tweets t WHERE t.author_id=u.user_id AND t.tweet_id IN
                    (SELECT tweet_id FROM tweet_sources WHERE source<>'referenced')) AS n,
                  (SELECT COUNT(*) FROM tweets t JOIN bookmarks b USING(tweet_id) WHERE t.author_id=u.user_id) AS nb,
                  EXISTS(SELECT 1 FROM watch_users w WHERE w.user_id=u.user_id AND w.enabled=1) AS watched
                  FROM users u"""
        if q.startswith("@"):
            rows = conn.execute(base + " WHERE u.username LIKE ? ORDER BY n DESC LIMIT ?", (q[1:] + "%", limit))
        elif q:
            rows = conn.execute(base + " WHERE u.username LIKE ? OR u.display_name LIKE ? ORDER BY n DESC LIMIT ?",
                                (f"%{q}%", f"%{q}%", limit))
        else:
            rows = conn.execute(base + " WHERE n > 0 OR watched ORDER BY n DESC LIMIT ?", (limit,))
        return [{**_user_out(r), "stored": r["n"], "bookmarked": r["nb"], "watched": bool(r["watched"])}
                for r in rows if (r["n"] or r["watched"] or q) and r["user_id"] != "0"]

    @app.get("/api/users/{uid}")
    def user_detail(uid: str):
        conn = db()
        r = conn.execute("SELECT * FROM users WHERE user_id=?", (uid,)).fetchone()
        if not r:
            raise HTTPException(404, "unknown user")
        n = conn.execute("SELECT COUNT(*) FROM tweets WHERE author_id=?", (uid,)).fetchone()[0]
        nb = conn.execute("SELECT COUNT(*) FROM tweets t JOIN bookmarks b USING(tweet_id) WHERE author_id=?",
                          (uid,)).fetchone()[0]
        nh = conn.execute("SELECT COUNT(*) FROM user_profile_history WHERE user_id=?", (uid,)).fetchone()[0]
        w = conn.execute("SELECT * FROM watch_users WHERE user_id=?", (uid,)).fetchone()
        return {**_user_out(r), "stored": n, "bookmarked": nb, "history_count": nh,
                "watch": _row(w) if w else None}

    @app.delete("/api/users/{uid}")
    def delete_user(uid: str):
        """Delete an account locally: all its posts (ignored from now on) and their media, its
        profile and profile history, avatars, and its archiving task."""
        conn = db()
        if not conn.execute("SELECT 1 FROM users WHERE user_id=?", (uid,)).fetchone():
            raise HTTPException(404, "unknown user")
        if jobs.running(cfg):
            raise HTTPException(409, "有抓取任务正在运行，等它结束后再删除")
        with tx(conn):
            ids = [r[0] for r in conn.execute("SELECT tweet_id FROM tweets WHERE author_id=?", (uid,))]
            files = delete_posts(conn, ids)
            for sql in ("DELETE FROM watch_users WHERE user_id=?", "DELETE FROM user_coverage WHERE user_id=?",
                        "DELETE FROM following WHERE user_id=?", "DELETE FROM following_staging WHERE user_id=?",
                        "DELETE FROM users WHERE user_id=?"):          # users: cascades profile history
                conn.execute(sql, (uid,))
            conn.execute("DELETE FROM sync_state WHERE job_key=?", (f"user:{uid}",))
        for f in files:
            (cfg.media_dir / f).unlink(missing_ok=True)
        if uid.isdigit():
            shutil.rmtree(cfg.media_dir / "avatars" / uid, ignore_errors=True)
        profile.PENDING.pop(uid, None)
        log.info(kv("web.delete_user", user_id=uid, posts=len(ids), files=len(files)))
        return {"ok": True, "posts": len(ids)}

    @app.post("/api/users/{uid}/refresh")
    def user_refresh(uid: str):
        conn = db()
        with XClient(cfg, conn, job_key=f"refresh:{uid}") as cli:
            cli.max_wait_s = PAGE_MAX_WAIT_S
            try:
                cli.preflight()
                return profile.refresh(cfg, conn, cli, uid)
            except Exception as e:
                raise HTTPException(400, f"{type(e).__name__}: {e}"[:300])

    @app.post("/api/users/{uid}/confirm")
    def user_confirm(uid: str):
        return profile.confirm(cfg, db(), uid)

    @app.post("/api/users/{uid}/restore")
    def user_restore(uid: str, body: dict = Body(...)):
        return profile.restore(db(), uid, int(body["history_id"]))

    @app.get("/api/users/{uid}/history")
    def user_history(uid: str):
        out = profile.history(db(), uid)
        for h in out:
            h["avatar"] = _file_url(h.pop("avatar_path"))
        return out

    @app.get("/api/folders")
    def folders():
        conn = db()
        rows = conn.execute(
            """SELECT f.*, (SELECT COUNT(*) FROM tweet_x_folders tf JOIN tweets t USING(tweet_id)
                 WHERE tf.folder_id=f.folder_id) AS stored FROM x_folders f
               WHERE f.removed_at IS NULL ORDER BY f.name""").fetchall()
        st = conn.execute("SELECT last_run_at FROM sync_state WHERE job_key='folders'").fetchone()
        held = impact.held_summary(cfg, conn)["folders"]
        return {"folders": [{**_row(r), "held": held.get(r["folder_id"])} for r in rows], "last_check": st["last_run_at"] if st else None}

    @app.put("/api/folders/{fid}")
    def folder_policy(fid: str, body: dict = Body(...)):
        pol = body.get("media_policy")
        if pol not in settings.POLICY:
            raise HTTPException(400, "bad policy")
        set_folder_policy(db(), fid, pol, accept=True)     # the page showed the cost first
        return {"ok": True}

    @app.post("/api/folders/{fid}/held")
    def folder_held(fid: str, body: dict = Body(...)):
        """Answer for posts held by a folder check: {action: fetch | decline, posts: the number
        the page showed}. More posts than shown -> 409, so nothing unseen is paid for."""
        conn = db()
        ids = held_posts(conn, fid)
        if body.get("action") not in ("fetch", "decline"):
            raise HTTPException(400, "bad action")
        if not ids:
            raise HTTPException(404, "没有等待确认的推文")
        if len(ids) > int(body.get("posts") or 0):
            raise HTTPException(409, "等待确认的数量变了，请刷新后再看一次费用")
        if body["action"] == "decline":
            with tx(conn):
                set_fetch_state(conn, fid, ids, "declined")
            return {"declined": len(ids)}
        try:
            jobs.run_in_background(cfg, "folder-fetch", folder_id=fid, ids=ids)
        except RuntimeError as e:
            raise HTTPException(409, str(e))
        return {"started": True, "count": len(ids)}

    @app.post("/api/folders/{fid}/import")
    def folder_import(fid: str, body: dict = Body(...)):
        """Add pasted links to an X folder and fetch the posts not stored yet (background job)."""
        conn = db()
        f = conn.execute("SELECT * FROM x_folders WHERE folder_id=? AND removed_at IS NULL", (fid,)).fetchone()
        if not f:
            raise HTTPException(404, "unknown folder")
        if f["media_policy"] == "skip":
            raise HTTPException(400, "这个文件夹设为「跳过」，先改成「下载」或「只存文字」再导入")
        ids = manual.parse_ids(str(body.get("text", "")))
        if not ids:
            raise HTTPException(400, "没有找到推文链接或 ID")
        if len(ids) > FOLDER_IMPORT_MAX:
            raise HTTPException(400, f"一次最多 {FOLDER_IMPORT_MAX} 条")
        try:
            jobs.run_in_background(cfg, "folder-import", folder_id=fid, ids=ids)
        except RuntimeError as e:
            raise HTTPException(409, str(e))
        return {"started": True, "count": len(ids)}

    # ---------------- status / settings / jobs / costs
    @app.get("/api/status")
    def status():
        conn = db()
        if time.time() - balance_cache["at"] > 300:
            balance_cache["at"] = time.time()          # also after a failure: no retry every poll
            try:
                with XClient(cfg, conn) as cli:
                    balance_cache["usd"] = cli.balance()
            except Exception:
                pass
        q = lambda s, *a: conn.execute(s, a).fetchone()[0]
        sp = spending(conn)
        return {
            "balance": balance_cache["usd"], "balance_at": balance_cache["at"],
            "spent_total": round(sp["total"], 4), "spent_today": round(sp["today"], 4),
            "spent_month": round(sp["month"], 4),
            "budget": cfg["budget"], "halted": get_meta(conn, "halted"),
            "running": _running_out(cfg),
            "last_daily": _row(r) if (r := conn.execute(
                "SELECT * FROM job_runs WHERE job_key='daily' ORDER BY id DESC LIMIT 1").fetchone()) else None,
            "counts": {"tweets": q("SELECT COUNT(*) FROM tweets"), "bookmarks": q("SELECT COUNT(*) FROM bookmarks"),
                       "all": q("SELECT COUNT(DISTINCT tweet_id) FROM tweet_sources WHERE source<>'referenced'"),
                       "users": q("SELECT COUNT(*) FROM users"),
                       "watched": q("SELECT COUNT(*) FROM watch_users WHERE enabled=1"),
                       "manual": q("SELECT COUNT(*) FROM tweet_sources WHERE source='manual'"),
                       "likes": q("SELECT COUNT(*) FROM owned_items o JOIN tweets USING(tweet_id) WHERE kind='like'"),
                       "likes_partial": q("""SELECT COUNT(*) FROM owned_items o JOIN tweets t USING(tweet_id)
                                             WHERE kind='like' AND t.partial=1"""),
                       "mine": q("SELECT COUNT(*) FROM owned_items o JOIN tweets USING(tweet_id) WHERE kind='mine'"),
                       "media_pending": q("SELECT COUNT(*) FROM media WHERE download_status IN ('pending','failed')")},
            "token_error": get_meta(conn, "token_error"),
            "connected": xsetup.connected(cfg),
            "missing_scopes": sorted(xsetup.missing_scopes(cfg)),
            "sidebar": sidebar.load(conn),
            "held": impact.held_summary(cfg, conn),
            "configured": (lambda b, f, w: {"bookmarks": b, "folders": f, "accounts": w, "any": bool(b or f or w)})(
                bool(cfg["bookmarks"].get("enabled")),
                q("SELECT COUNT(*) FROM x_folders WHERE removed_at IS NULL AND media_policy<>'skip'"),
                q("SELECT COUNT(*) FROM watch_users WHERE enabled=1")),
        }

    @app.get("/api/settings")
    def get_settings():
        return settings.current(cfg)

    @app.post("/api/preview")
    def preview_changes(body: dict = Body(...)):
        """Cost/disk impact of a pending change; nothing is applied."""
        conn = db()
        changes = dict(body.get("changes") or {})
        bad = [k for k, v in changes.items() if k in settings.EDITABLE and not _valid_setting(k, v)]
        clean = {k: (settings.EDITABLE[k](v) if k in settings.EDITABLE else v)
                 for k, v in changes.items() if k not in bad}
        r = impact.preview(cfg, conn, clean)
        r["invalid"] = bad
        return r

    def _valid_setting(k, v):
        try:
            settings.EDITABLE[k](v)
            return True
        except (ValueError, TypeError):
            return False

    @app.put("/api/settings")
    def put_settings(body: dict = Body(...)):
        conn = db()
        r = settings.save(conn, body)
        if "errors" in r:
            raise HTTPException(400, json.dumps(r["errors"], ensure_ascii=False))
        log.info(kv("settings.saved", keys=list(r["saved"])))
        return r

    @app.post("/api/xauth/start")
    def xauth_start():
        try:
            return {"url": oauth.start(cfg, db())}
        except ValueError as e:
            raise HTTPException(400, str(e))

    @app.post("/api/xauth/finish")
    def xauth_finish(body: dict = Body(...)):
        try:
            r = oauth.finish(cfg, db(), str(body.get("url", "")))
        except ValueError as e:
            raise HTTPException(400, str(e))
        try:                       # free: show the account's folders right away
            r["folders"] = len(_refresh_folder_list())
        except Exception as e:     # noqa: BLE001 - authorization itself succeeded
            r["folders_error"] = str(e)[:300]
        return r

    # ---- first-run setup ("连接 X") --------------------------------------------------------
    def _refresh_folder_list():
        from .sync import fetch_folder_list
        conn = db()
        cli = XClient(cfg, conn, job_key="folders_list")
        try:
            return fetch_folder_list(cli, conn, cfg)
        finally:
            cli.close()

    @app.get("/api/setup")
    def setup_info():
        src = xsetup.sources(cfg)
        return {"fields": {k: {"masked": xsetup.mask(cfg.keys.get(k)), "source": src[k]} for k in xsetup.FIELDS},
                "redirect_uri": cfg.raw.get("auth", {}).get("redirect_uri", ""),
                "scopes": sorted(xsetup.REQUIRED_SCOPES), "connected": xsetup.connected(cfg),
                "username": get_meta(db(), "my_username"),
                "warnings": xsetup.lint(cfg.keys) + xsetup.lint_redirect(cfg.raw.get("auth", {}).get("redirect_uri", ""))}

    @app.put("/api/setup/keys")
    def setup_keys(body: dict = Body(...)):
        return xsetup.save_keys(cfg, {k: str(body.get(k) or "") for k in xsetup.FIELDS})

    @app.post("/api/setup/check")
    def setup_check():
        return {"items": xsetup.check(cfg, db())}

    @app.post("/api/folders/refresh")
    def folders_refresh():
        try:
            n = len(_refresh_folder_list())
        except Exception as e:     # noqa: BLE001
            raise HTTPException(400, str(e)[:400])
        return {"folders": n}

    @app.post("/api/resume")
    def resume():
        set_meta(db(), "halted", None)
        log.info(kv("budget.resume", via="web"))
        return {"ok": True}

    @app.post("/api/jobs/{name}")
    def start_job(name: str, body: dict = Body(default={})):
        if name not in ("daily", "bookmarks", "folders", "users", "user", "media", "following",
                        "likes", "mine", "likes-fill"):
            raise HTTPException(404, "unknown job")
        if name == "user" and not body.get("user_id"):
            raise HTTPException(400, "user_id missing")
        try:
            kw = {"user_id": body["user_id"]} if name == "user" else {}
            if name == "likes-fill" and body.get("limit"):
                kw["fill_limit"] = int(body["limit"])
            if name == "daily" and isinstance(body.get("parts"), list):
                # the parts the user saw in the preview and accepted: if what is due changed in
                # between (the day turned over, another run finished), ask again
                parts = [str(x) for x in body["parts"] if str(x) in jobs.PARTS]
                c_ = db()
                settings.apply(cfg, c_)
                if sorted(parts) != sorted(jobs.daily_parts(cfg, c_)):
                    raise HTTPException(409, "plan_changed: 要同步的内容和刚才预估的不一样了，请重新确认")
                kw["parts"] = parts
            jobs.run_in_background(cfg, name, **kw)
        except RuntimeError as e:
            raise HTTPException(409, str(e))
        return {"started": name}

    # ---- X archive zip: upload (raw body, streamed to disk), scan (free), import
    @app.get("/api/import/files")
    def import_files():
        from .archive import import_dir
        d = import_dir(cfg)
        return [{"name": f.name, "bytes": f.stat().st_size, "mtime": f.stat().st_mtime}
                for f in sorted(d.glob("*.zip"), key=lambda f: -f.stat().st_mtime)]

    @app.put("/api/import/upload")
    async def import_upload(request: Request, name: str):
        from .archive import import_dir, safe_name
        dest = import_dir(cfg) / safe_name(name)
        tmp = dest.with_name(dest.name + ".part")
        try:
            with open(tmp, "wb") as f:
                async for chunk in request.stream():
                    f.write(chunk)
            tmp.replace(dest)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
        os.chmod(dest, 0o600)
        return {"name": dest.name, "bytes": dest.stat().st_size}

    def _import_path(name: str):
        from .archive import import_dir, safe_name
        f = import_dir(cfg) / safe_name(name)
        if not f.is_file():
            raise HTTPException(404, "file not found")
        return f

    @app.post("/api/import/scan")
    def import_scan(body: dict = Body(...)):
        from .archive import ArchiveError, scan
        try:
            return scan(cfg, db(), _import_path(body.get("file", "")))
        except (ArchiveError, zipfile.BadZipFile, KeyError) as e:
            raise HTTPException(400, f"无法读取这个压缩包：{e}"[:400])

    @app.post("/api/import/run")
    def import_run(body: dict = Body(...)):
        from .archive import Archive, ArchiveError
        f = _import_path(body.get("file", ""))
        try:                       # refuse someone else's archive right away, not in the background
            a = Archive(f)
            try:
                acct = a.account()
            finally:
                a.close()
        except (ArchiveError, zipfile.BadZipFile, KeyError) as e:
            raise HTTPException(400, f"无法读取这个压缩包：{e}"[:400])
        if acct["accountId"] != get_meta(db(), "my_user_id"):
            raise HTTPException(400, "这个压缩包不是当前授权账号的，不能导入")
        kw = {"file": f.name, "likes": bool(body.get("likes", True)), "mine": bool(body.get("mine", True)),
              "fill": bool(body.get("fill"))}
        if body.get("media") is not None:
            settings.save(db(), {"likes.media_policy": "download" if body["media"] else "skip"})
        try:
            jobs.run_in_background(cfg, "import", **kw)
        except RuntimeError as e:
            raise HTTPException(409, str(e))
        return {"started": "import"}

    @app.delete("/api/import/files/{name}")
    def import_delete(name: str):
        _import_path(name).unlink()
        return {"ok": True}

    @app.put("/api/sidebar")
    def sidebar_save(body: dict = Body(...)):
        return {"items": sidebar.save(db(), body.get("items")) if body.get("items") is not None else
                         sidebar.save(db(), sidebar.default())}

    @app.get("/api/jobs")
    def job_list(limit: int = 30):
        conn = db()
        rows = conn.execute("SELECT * FROM job_runs ORDER BY id DESC LIMIT ?", (min(limit, 200),)).fetchall()
        # names for the folder and account ids in the summaries, so the page can say what changed
        fids, uids = set(), set()
        for r in rows:
            try:
                sm = json.loads(r["summary_json"] or "{}")
            except ValueError:
                continue
            if isinstance(sm.get("folders"), dict):
                fids.update(sm["folders"])
            if isinstance(sm.get("users"), dict):
                uids.update(sm["users"])
        q = lambda ids: ",".join("?" * len(ids))   # noqa: E731
        folders = {r_[0]: r_[1] for r_ in conn.execute(
            f"SELECT folder_id, name FROM x_folders WHERE folder_id IN ({q(fids)})", list(fids))} if fids else {}
        users = {r_[0]: r_[1] for r_ in conn.execute(
            f"SELECT user_id, username FROM users WHERE user_id IN ({q(uids)})", list(uids))} if uids else {}
        parts = {p_: {"on": jobs.part_on(cfg, p_), "every": jobs.part_every(cfg, p_),
                      "last_run": jobs.part_last_run(conn, p_), "due": jobs.part_due(cfg, conn, p_)}
                 for p_ in jobs.PARTS}
        return {"running": jobs.running(cfg), "runs": [_row(r) for r in rows],
                "names": {"folders": folders, "users": users}, "parts": parts}

    @app.get("/api/costs")
    def costs():
        conn = db()
        snaps = conn.execute("SELECT taken_at,total_usd FROM balance_snapshots ORDER BY id").fetchall()
        recon = []
        for a, b in zip(snaps, snaps[1:]):
            actual = round(a["total_usd"] - b["total_usd"], 4)
            est = conn.execute("SELECT COALESCE(SUM(est_cost_usd),0), COUNT(*) FROM api_calls WHERE called_at>? AND called_at<=?",
                               (a["taken_at"], b["taken_at"])).fetchone()
            if actual or est[1]:
                recon.append({"from": a["taken_at"], "to": b["taken_at"], "actual": actual, "estimate": round(est[0], 4),
                              "calls": est[1]})
        daily = [_row(r) for r in conn.execute(
            """SELECT date(called_at,'localtime') AS day, COUNT(*) AS calls, SUM(items_returned) AS items,
                      ROUND(SUM(est_cost_usd),4) AS est FROM api_calls GROUP BY day ORDER BY day DESC LIMIT 60""")]
        by_ep = [_row(r) for r in conn.execute(
            """SELECT endpoint, COUNT(*) AS calls, SUM(items_returned) AS items, ROUND(SUM(est_cost_usd),4) AS est
               FROM api_calls GROUP BY endpoint ORDER BY est DESC""")]
        errors = [_row(r) for r in conn.execute(
            """SELECT called_at, job_key, endpoint, http_status, substr(error_body,1,300) AS error
               FROM api_calls WHERE http_status<>200 ORDER BY id DESC LIMIT 20""")]
        unknown = [_row(r) for r in conn.execute(
            """SELECT id, called_at, job_key, endpoint, est_cost_usd FROM api_calls
               WHERE http_status=-1 ORDER BY id DESC LIMIT 100""")]
        return {"reconcile": recon[-30:][::-1], "daily": daily, "by_endpoint": by_ep, "errors": errors,
                "unknown": unknown}

    @app.post("/api/costs/unknown/{call_id}")
    def settle_unknown(call_id: int, body: dict = Body(...)):
        """A request whose answer was lost keeps its worst-case cost until the user settles it
        (e.g. after comparing with the balance): billed -> keep it, not billed -> 0."""
        billed = bool(body.get("billed"))
        cur = db().execute(
            """UPDATE api_calls SET http_status=-2, est_cost_usd=CASE WHEN ? THEN est_cost_usd ELSE 0 END,
               error_body=COALESCE(error_body,'') || ? WHERE id=? AND http_status=-1""",
            (int(billed), f" | settled by user: {'billed' if billed else 'not billed'}", call_id))
        if not cur.rowcount:
            raise HTTPException(404, "not an unsettled request")
        log.info(kv("budget.unknown_settled", call_id=call_id, billed=billed))
        return {"ok": True}

    # ---------------- watch (account tasks)
    @app.get("/api/watch")
    def watch_list():
        conn = db()
        rows = conn.execute(
            """SELECT w.*, u.username, u.display_name, u.avatar_path, u.status, u.tweet_count, s.last_run_at, s.last_status,
                      (SELECT COUNT(*) FROM tweets t WHERE t.author_id=w.user_id) AS stored,
                      (SELECT MAX(complete_to_start) FROM user_coverage c WHERE c.user_id=w.user_id) AS reached
               FROM watch_users w JOIN users u USING(user_id)
               LEFT JOIN sync_state s ON s.job_key='user:'||w.user_id ORDER BY w.added_at DESC""").fetchall()
        return [{**_row(r), "avatar": _file_url(r["avatar_path"]),
                 "older_missing": reaches_account_start(conn, r["user_id"]) is False} for r in rows]

    @app.post("/api/watch/resolve")
    def watch_resolve(body: dict = Body(...)):
        conn = db()
        with resolve_lock, XClient(cfg, conn, job_key="watch-resolve") as cli:
            cli.max_wait_s = PAGE_MAX_WAIT_S
            try:
                u = resolve_target(cli, conn, str(body.get("target", "")), before_paid=cli.preflight)
            except Exception as e:
                raise HTTPException(400, f"{e}"[:300])
        w = conn.execute("SELECT * FROM watch_users WHERE user_id=?", (u["user_id"],)).fetchone()
        return {**_user_out(conn.execute("SELECT * FROM users WHERE user_id=?", (u["user_id"],)).fetchone()),
                "already": _row(w) if w else None}

    @app.post("/api/watch/estimate")
    def watch_estimate(body: dict = Body(...)):
        conn = db()
        u = conn.execute("SELECT * FROM users WHERE user_id=?", (body["user_id"],)).fetchone()
        if not u:
            raise HTTPException(404, "unknown user")
        v = body.get("value")
        return estimate(cfg, _row(u), body.get("mode", "now"), int(v) if v else None, conn,
                        quotes=bool(body.get("quotes", True)))

    @app.post("/api/watch")
    def watch_add(body: dict = Body(...)):
        conn = db()
        mode = body.get("mode", "now")
        if mode not in settings.BACKFILL:
            raise HTTPException(400, "bad mode")
        v = body.get("value")
        add_watch(conn, body["user_id"], mode, int(v) if v else None, retweets=bool(body.get("retweets")),
                  replies=bool(body.get("replies")), quotes=body.get("quotes", True) is not False)
        return {"ok": True}

    @app.patch("/api/watch/{uid}")
    def watch_patch(uid: str, body: dict = Body(...)):
        conn = db()
        cols = {"enabled", "include_retweets", "include_replies", "keep_quotes"}
        sets = {k: int(bool(v)) for k, v in body.items() if k in cols}
        mode = body.get("backfill_mode")
        if not sets and not mode:
            raise HTTPException(400, "nothing to change")
        old = conn.execute("SELECT * FROM watch_users WHERE user_id=?", (uid,)).fetchone()
        if not old:
            raise HTTPException(404, "not an archived account")
        if mode:
            if mode not in settings.BACKFILL:
                raise HTTPException(400, "bad mode")
            value = _backfill_value(mode, body.get("backfill_value"))
            set_backfill(conn, uid, mode, value)
            if not sets:
                return {"ok": True}
        conn.execute(f"UPDATE watch_users SET {', '.join(f'{k}=?' for k in sets)} WHERE user_id=?",
                     (*sets.values(), uid))
        # new filters take over from where the old ones last synced; coverage still valid is kept
        ensure_start(conn, uid, filters_key(old["include_retweets"], old["include_replies"], old["keep_quotes"]))
        log.info(kv("watch.patch", user_id=uid, **sets))
        return {"ok": True}

    def _backfill_value(mode, v):
        if mode not in ("count", "months"):
            return None
        try:
            n = int(v)
        except (TypeError, ValueError):
            raise HTTPException(400, "需要填条数或月数")
        if n < 1:
            raise HTTPException(400, "需要填条数或月数")
        return n

    @app.delete("/api/watch/{uid}")
    def watch_delete(uid: str):
        db().execute("DELETE FROM watch_users WHERE user_id=?", (uid,))
        log.info(kv("watch.delete", user_id=uid))
        return {"ok": True}

    # ---------------- files + frontend
    @app.get("/files/{path:path}")
    def files(path: str):
        p = (cfg.media_dir / path).resolve()
        root = cfg.media_dir.resolve()
        if not str(p).startswith(str(root) + os.sep) or p.relative_to(root).parts[0] not in FILE_ROOTS:
            raise HTTPException(404)
        if not p.is_file():
            raise HTTPException(404)
        return FileResponse(p, headers={"Cache-Control": "private, max-age=31536000, immutable"})

    app.mount("/static", StaticFiles(directory=WEB_DIR), name="static")

    @app.get("/")
    def index():
        return FileResponse(WEB_DIR / "index.html", headers={"Cache-Control": "no-cache"})

    return app


def ensure_password(cfg) -> None:
    """Without XB_PASSWORD or a stored password, generate one and print it to stdout only
    (the container log), never to the log file or the web page."""
    if os.environ.get("XB_PASSWORD"):
        return
    conn = connect(cfg.db_path)
    try:
        if get_meta(conn, "web_password_hash"):
            return
        pw = secrets.token_urlsafe(12)
        set_meta(conn, "web_password_hash", hash_password(pw))
    finally:
        conn.close()
    print("=" * 60, flush=True)
    print(f"  Web password (generated, shown once): {pw}", flush=True)
    print("  Change it with:  xb set-password", flush=True)
    print("=" * 60, flush=True)
    log.info(kv("web.password_generated"))


def serve(cfg, host: str | None = None, port: int | None = None, scheduler: bool = True) -> None:
    import uvicorn
    w = cfg.raw.get("web") or {}
    host = host or os.environ.get("XB_HOST") or w.get("host", "127.0.0.1")
    port = int(port or os.environ.get("XB_PORT") or w.get("port", 8765))
    ensure_password(cfg)
    app = create_app(cfg)
    stop = threading.Event()
    if scheduler:
        threading.Thread(target=jobs.scheduler_loop, args=(cfg, stop), name="scheduler", daemon=True).start()
    log.info(kv("web.start", host=host, port=port, scheduler=scheduler))
    try:
        uvicorn.run(app, host=host, port=port, log_level="warning", access_log=False)
    finally:
        stop.set()
