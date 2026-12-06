"""Import the X data archive ("Download an archive of your data", a .zip or its extracted folder).

Only these parts are read: data/account.js (whose archive it is), data/like.js (your likes:
post id + text, no author, no media), data/tweets*.js + data/note-tweet.js (your own posts,
long ones in full) and data/tweets_media/ (their images and videos). Nothing else is opened,
direct messages included. The archive normally contains no bookmarks.

Importing is free: your posts and their media come from the zip; liked posts are stored as
text only ("partial") and can be filled in later through the API (paid, optional)."""
from __future__ import annotations

import hashlib
import json
import re
import zipfile
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

from .db import get_meta, now, set_meta, tx
from .ingest import upsert_media, upsert_tweet
from .log import kv, log

TWEPOCH_MS = 1288834974657
PLACEHOLDER_USER = "0"
AVG_MEDIA_PER_LIKE = 1.0           # estimate only: real counts are known after the look-up
UNKNOWN_AUTHOR_SHARE = 0.4         # share of liked posts whose author is not stored yet (estimate)
ALLOWED = re.compile(r"^(?:.*/)?data/(account\.js|like\.js|tweets?(?:-part\d+)?\.js|note-tweet\.js|"
                     r"tweets?_media/[^/]+)$")


class ArchiveError(ValueError):
    pass


# ------------------------------------------------------------------ reading
class Archive:
    """Read-only access to the few allowed files of a zip or an extracted folder."""

    def __init__(self, path: Path):
        self.path = Path(path)
        if self.path.is_dir():
            self.zip = None
            names = [str(p.relative_to(self.path)).replace("\\", "/") for p in self.path.rglob("*") if p.is_file()]
        elif zipfile.is_zipfile(self.path):
            self.zip = zipfile.ZipFile(self.path)
            names = [n for n in self.zip.namelist() if not n.endswith("/")]
        else:
            raise ArchiveError("不是 zip 压缩包，也不是解压后的文件夹")
        self.names = [n for n in names if ALLOWED.match(n)]       # everything else is never opened
        if not any(n.endswith("data/account.js") for n in self.names):
            raise ArchiveError("没找到 data/account.js：这不像是 X 导出的存档")

    def close(self):
        if self.zip:
            self.zip.close()

    def _read(self, name: str) -> bytes:
        if name not in self.names:
            raise ArchiveError(f"not allowed: {name}")
        if self.zip:
            return self.zip.read(name)
        return (self.path / name).read_bytes()

    def _find(self, pattern: str) -> list[str]:
        rx = re.compile(r"^(?:.*/)?data/" + pattern + r"$")
        return sorted(n for n in self.names if rx.match(n))

    def _js(self, pattern: str) -> list:
        out = []
        for n in self._find(pattern):
            raw = self._read(n).decode("utf-8-sig")
            start = raw.find("[")                    # "window.YTD.like.part0 = [ ... ]"
            if start < 0:
                continue
            out += json.loads(raw[start:])
        return out

    def account(self) -> dict:
        items = self._js(r"account\.js")
        a = (items[0] if items else {}).get("account") or {}
        if not a.get("accountId"):
            raise ArchiveError("account.js 里没有账号 ID")
        return a

    def likes(self) -> list[dict]:
        return [x["like"] for x in self._js(r"like\.js") if isinstance(x, dict) and (x.get("like") or {}).get("tweetId")]

    def tweets(self) -> list[dict]:
        out = []
        for x in self._js(r"tweets?(?:-part\d+)?\.js"):
            t = x.get("tweet") if isinstance(x, dict) and "tweet" in x else x
            if isinstance(t, dict) and t.get("id_str"):
                out.append(t)
        return out

    def notes(self) -> list[dict]:
        return [x["noteTweet"] for x in self._js(r"note-tweet\.js") if isinstance(x, dict) and x.get("noteTweet")]

    def media_files(self) -> dict[str, list[str]]:
        """tweet id -> media file names in tweets_media/ ("<tweet id>-<name>")."""
        out: dict[str, list[str]] = {}
        for n in self._find(r"tweets?_media/[^/]+"):
            tid = PurePosixPath(n).name.split("-", 1)[0]
            out.setdefault(tid, []).append(n)
        return out


# ------------------------------------------------------------------ conversion
def snowflake_time(tid: str) -> str:
    try:
        ms = (int(tid) >> 22) + TWEPOCH_MS
        if ms > TWEPOCH_MS:
            return datetime.fromtimestamp(ms / 1000, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    except ValueError:
        pass
    return "2006-01-01T00:00:00.000Z"


def _iso(s: str) -> str:
    return datetime.strptime(s, "%a %b %d %H:%M:%S %z %Y").astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _is_retweet(t: dict) -> bool:
    return (t.get("full_text") or "").startswith("RT @")


def _media_key(m: dict) -> str:
    return {"photo": "3_", "video": "7_", "animated_gif": "16_"}.get(m.get("type"), "3_") + str(m.get("id_str"))


def to_v2(t: dict, uid: str, note: str | None) -> tuple[dict, list[dict]]:
    """An archive (v1.1-style) post -> (v2-style post, v2-style media list)."""
    ents = t.get("entities") or {}
    media = (t.get("extended_entities") or {}).get("media") or ents.get("media") or []
    urls = [{"url": u.get("url"), "expanded_url": u.get("expanded_url")} for u in ents.get("urls") or []]
    keys, out_media = [], []
    for m in media:
        k = _media_key(m)
        if k in keys:
            continue
        keys.append(k)
        urls.append({"url": m.get("url"), "media_key": k})
        info = m.get("original_info") or {}
        large = (m.get("sizes") or {}).get("large") or {}
        vm = {"media_key": k, "type": m.get("type") or "photo",
              "width": int(info.get("width") or large.get("w") or 0) or None,
              "height": int(info.get("height") or large.get("h") or 0) or None}
        if vm["type"] == "photo":
            vm["url"] = m.get("media_url_https")
        else:
            vi = m.get("video_info") or {}
            vm["preview_image_url"] = m.get("media_url_https")
            vm["duration_ms"] = vi.get("duration_millis") and int(vi["duration_millis"])
            vm["variants"] = [{"bit_rate": int(v.get("bitrate") or 0), "content_type": v.get("content_type"),
                               "url": v.get("url")} for v in vi.get("variants") or []]
        out_media.append(vm)
    refs = []
    if t.get("in_reply_to_status_id_str"):
        refs.append({"type": "replied_to", "id": t["in_reply_to_status_id_str"]})
    v2 = {"id": t["id_str"], "author_id": uid, "text": t.get("full_text") or "", "lang": t.get("lang"),
          "created_at": _iso(t["created_at"]), "entities": {"urls": urls},
          "public_metrics": {"like_count": int(t.get("favorite_count") or 0),
                             "retweet_count": int(t.get("retweet_count") or 0)},
          "_archive": True}
    if refs:
        v2["referenced_tweets"] = refs
    if keys:
        v2["attachments"] = {"media_keys": keys}
    if note:
        v2["note_tweet"] = {"text": note}
    return v2, out_media


def _match_notes(tweets: list[dict], notes: list[dict]) -> dict[str, str]:
    """Long posts: tweets.js holds the first 280 characters, note-tweet.js the full text. They
    share no id, so match by creation time (within 2 s) and the start of the text."""
    by_sec: dict[int, list[str]] = {}
    for n in notes:
        try:
            sec = int(datetime.fromisoformat(n["createdAt"].replace("Z", "+00:00")).timestamp())
        except (KeyError, ValueError):
            continue
        by_sec.setdefault(sec, []).append(((n.get("core") or {}).get("text")) or "")
    out = {}
    for t in tweets:
        try:
            sec = int(datetime.strptime(t["created_at"], "%a %b %d %H:%M:%S %z %Y").timestamp())
        except (KeyError, ValueError):
            continue
        head = re.sub(r"https://t\.co/\S+", "", t.get("full_text") or "").strip()[:30]
        for d in (0, -1, 1, -2, 2):
            for text in by_sec.get(sec + d, []):
                if head and text.startswith(head) and len(text) > len(head):
                    out[t["id_str"]] = text
                    break
            if t["id_str"] in out:
                break
    return out


# ------------------------------------------------------------------ scan (free, read only)
def scan(cfg, conn, path: Path) -> dict:
    a = Archive(path)
    try:
        acct = a.account()
        me = get_meta(conn, "my_user_id")
        likes = a.likes()
        tweets = [t for t in a.tweets() if not _is_retweet(t)]
        media = a.media_files()
        like_ids = [x["tweetId"] for x in likes]
        stored_full = _existing(conn, like_ids, full=True)
        stored_like = {r[0] for r in conn.execute("SELECT tweet_id FROM owned_items WHERE kind='like'")}
        own_ids = [t["id_str"] for t in tweets]
        own_stored = _existing(conn, own_ids, full=True)
        to_fill = [i for i in like_ids if i not in stored_full]
        p = cfg["prices"]
        n = len(to_fill)
        fill = {"posts": n,
                "posts_usd": round(n * p["post_read"], 2),
                "media_usd": round(n * AVG_MEDIA_PER_LIKE * p.get("media_read", 0), 2),
                "authors_usd": round(n * UNKNOWN_AUTHOR_SHARE * p["user_read"], 2)}
        fill["total_usd"] = round(fill["posts_usd"] + fill["media_usd"] + fill["authors_usd"], 2)
        return {
            "account": {"id": acct["accountId"], "username": acct.get("username")},
            "account_matches": (me == acct["accountId"]) if me else None,
            "likes": {"total": len(likes), "new": len([i for i in like_ids if i not in stored_like]),
                      "already_full": len(like_ids) - n},
            "mine": {"total": len(tweets), "new": len([i for i in own_ids if i not in own_stored]),
                     "media_files": sum(len(media.get(i, [])) for i in own_ids)},
            "fill": fill,
            "bookmarks_in_archive": False,
        }
    finally:
        a.close()


def _existing(conn, ids: list[str], full: bool) -> set[str]:
    out = set()
    q = "SELECT tweet_id FROM tweets WHERE tweet_id IN ({})" + (" AND partial=0" if full else "")
    for k in range(0, len(ids), 500):
        part = ids[k:k + 500]
        out |= {r[0] for r in conn.execute(q.format(",".join("?" * len(part))), part)}
    return out


# ------------------------------------------------------------------ import
def import_archive(cfg, conn, path: Path, *, likes: bool = True, mine: bool = True, echo=print) -> dict:
    """Free part of the import. Raises ArchiveError if the archive belongs to another account."""
    a = Archive(path)
    try:
        acct = a.account()
        me = get_meta(conn, "my_user_id")
        if not me:
            raise ArchiveError("先在「连接 X」页授权你的账号，再导入（用来确认存档是你自己的）")
        if acct["accountId"] != me:
            raise ArchiveError(f"这是 @{acct.get('username')} 的存档，不是当前授权的账号，已拒绝导入")
        out = {}
        if mine:
            out["mine"] = _import_mine(cfg, conn, a, me, acct)
        if likes:
            out["likes"] = _import_likes(conn, a)
        log.info(kv("archive.import", **{k: v.get("new") for k, v in out.items()}))
        return out
    finally:
        a.close()


def _import_likes(conn, a: Archive) -> dict:
    items = a.likes()                       # newest first
    ts = now()
    low = conn.execute("SELECT MIN(seq) FROM owned_items WHERE kind='like'").fetchone()[0]
    with tx(conn):
        conn.execute(
            """INSERT INTO users(user_id,username,display_name,status,raw_json,first_seen_at,updated_at)
               VALUES(?,?,?,'not_found','{}',?,?) ON CONFLICT(user_id) DO NOTHING""",
            (PLACEHOLDER_USER, "unknown", "（未补全）", ts, ts))
        new = placeholders = 0
        # archive order is newest first: number below what the API already numbered
        seq = (low - 1) if low is not None else 0
        for x in items:
            tid = x["tweetId"]
            if conn.execute("SELECT 1 FROM ignored_tweets WHERE tweet_id=?", (tid,)).fetchone():
                continue
            if not conn.execute("SELECT 1 FROM tweets WHERE tweet_id=?", (tid,)).fetchone():
                conn.execute(
                    """INSERT INTO tweets(tweet_id,author_id,text,created_at,raw_json,first_seen_at,partial)
                       VALUES(?,?,?,?,?,?,1)""",
                    (tid, PLACEHOLDER_USER, x.get("fullText") or "", snowflake_time(tid),
                     json.dumps({"archive_like": True, "expandedUrl": x.get("expandedUrl")}), ts))
                placeholders += 1
            conn.execute("INSERT OR IGNORE INTO tweet_sources(tweet_id,source,first_seen_at) VALUES(?,?,?)",
                         (tid, "like", ts))
            cur = conn.execute(
                "INSERT OR IGNORE INTO owned_items(kind,tweet_id,seq,origin,pending,seen_at) VALUES('like',?,?,'archive',0,?)",
                (tid, seq, ts))
            if cur.rowcount:
                new += 1
                seq -= 1
        # the archive holds every like: the first API sync only needs what is newer
        set_meta(conn, "likes_backfill_done", 1)
    return {"total": len(items), "new": new, "text_only": placeholders}


def _import_mine(cfg, conn, a: Archive, me: str, acct: dict) -> dict:
    from .media import _thumb
    tweets = [t for t in a.tweets() if not _is_retweet(t)]
    if tweets:          # your own profile may not be stored yet: the posts need an author row
        ts0 = now()
        conn.execute(
            """INSERT INTO users(user_id,username,display_name,status,raw_json,first_seen_at,updated_at)
               VALUES(?,?,?,'active','{}',?,?) ON CONFLICT(user_id) DO NOTHING""",
            (me, acct.get("username") or me, acct.get("accountDisplayName") or acct.get("username") or me, ts0, ts0))
    notes = _match_notes(tweets, a.notes())
    files = a.media_files()
    ts = now()
    new = copied = 0
    tweets.sort(key=lambda t: int(t["id_str"]), reverse=True)
    low = conn.execute("SELECT MIN(seq) FROM owned_items WHERE kind='mine'").fetchone()[0]
    seq = (low - 1) if low is not None else 0
    for t in tweets:
        v2, media = to_v2(t, me, notes.get(t["id_str"]))
        with tx(conn):
            full = conn.execute("SELECT 1 FROM tweets WHERE tweet_id=? AND partial=0", (v2["id"],)).fetchone()
            if full:       # already stored from the API: keep that version, just mark it as yours
                conn.execute("INSERT OR IGNORE INTO tweet_sources(tweet_id,source,first_seen_at) VALUES(?,?,?)",
                             (v2["id"], "mine", ts))
            else:
                for m in media:
                    upsert_media(conn, m)
                upsert_tweet(conn, v2, "mine")
            cur = conn.execute(
                "INSERT OR IGNORE INTO owned_items(kind,tweet_id,seq,origin,pending,seen_at) VALUES('mine',?,?,'archive',0,?)",
                (v2["id"], seq, ts))
            if cur.rowcount:
                new += 1
                seq -= 1
        # media files from the zip: no download needed
        names = files.get(t["id_str"], [])
        for pos, m in enumerate(media):
            row = conn.execute("SELECT download_status FROM media WHERE media_key=?", (m["media_key"],)).fetchone()
            if not row or row["download_status"] == "done":
                continue
            src = _pick_file(names, m)
            if not src:
                continue
            ext = PurePosixPath(src).suffix.lower().lstrip(".") or ("jpg" if m["type"] == "photo" else "mp4")
            month = v2["created_at"][:7]
            rel = Path("media") / month / f"{v2['id']}_{pos}.{ext}"
            dest = cfg.media_dir / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            data = a._read(src)
            tmp = dest.with_name(dest.name + ".part")
            tmp.write_bytes(data)
            tmp.replace(dest)
            thumb_rel = Path("thumbs") / month / f"{v2['id']}_{pos}.webp"
            try:
                if m["type"] == "photo":
                    _thumb(dest, cfg.media_dir / thumb_rel, cfg["media"]["thumb_width"])
                else:              # video poster: the archive has none, X's image server does (free)
                    _poster(cfg, m.get("preview_image_url"), cfg.media_dir / thumb_rel)
            except Exception:          # noqa: BLE001 - a missing thumbnail is not fatal
                thumb_rel = None
            conn.execute(
                """UPDATE media SET local_path=?, thumb_path=?, bytes=?, sha256=?, download_status='done',
                   skip_reason=NULL, downloaded_at=? WHERE media_key=?""",
                (str(rel), str(thumb_rel) if thumb_rel else None, len(data), hashlib.sha256(data).hexdigest(),
                 now(), m["media_key"]))
            copied += 1
    set_meta(conn, "mine_backfill_done", 1)
    return {"total": len(tweets), "new": new, "media_copied": copied, "long_posts": len(notes)}


def _poster(cfg, url: str | None, dest: Path) -> None:
    import httpx
    from .media import _thumb
    if not url:
        raise ValueError("no poster")
    with httpx.Client(proxy=cfg.proxy, timeout=20, follow_redirects=True) as http:
        r = http.get(url)
        r.raise_for_status()
    tmp = dest.with_name(dest.name + ".src")
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp.write_bytes(r.content)
    try:
        _thumb(tmp, dest, cfg["media"]["thumb_width"])
    finally:
        tmp.unlink(missing_ok=True)


def _pick_file(names: list[str], m: dict) -> str | None:
    if m["type"] == "photo":
        base = PurePosixPath((m.get("url") or "").split("?")[0]).name
        for n in names:
            if base and n.endswith("-" + base):
                return n
        return None
    for n in names:
        if n.lower().endswith(".mp4"):
            return n
    return None


def import_dir(cfg) -> Path:
    d = cfg.data_dir / "import"
    d.mkdir(parents=True, exist_ok=True)
    return d


def safe_name(name: str) -> str:
    base = re.sub(r"[^A-Za-z0-9._-]+", "_", PurePosixPath(name or "").name).strip("._") or "archive"
    return base if base.lower().endswith(".zip") else base + ".zip"
