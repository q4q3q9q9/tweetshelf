"""Media + avatar downloader. Talks to the CDN only (no API cost)."""
from __future__ import annotations

import hashlib
import secrets
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlparse

import httpx
from PIL import Image

from .db import now
from .log import kv, log

GONE = {403, 404, 410}
MAX_ATTEMPTS = 5

# Media is fetched only from X's CDN. Addresses come from X API answers, but also from an
# uploaded archive zip, so a crafted file could otherwise make the server fetch an address on
# the local network. Every request is checked, redirects included.
CDN_SUFFIX = ".twimg.com"


# a download the user asked for (forced) that has not run yet; NULL-safe (skip_reason may be NULL)
NOT_FORCED = "NOT (download_status='pending' AND COALESCE(skip_reason,'')='forced')"


class BadHost(ValueError):
    """The address is not on X's CDN; nothing was requested."""


def cdn_url_ok(url: str | None) -> bool:
    try:
        p = urlparse(url or "")
    except ValueError:
        return False
    host = (p.hostname or "").lower()
    return p.scheme == "https" and host.endswith(CDN_SUFFIX) and not p.username and not p.password


def _guard(request: httpx.Request) -> None:
    if not cdn_url_ok(str(request.url)):
        raise BadHost(f"not an X CDN address: {request.url.host}")


def cdn_client(cfg, timeout: float | None = None, transport=None) -> httpx.Client:
    """httpx client for X's CDN only: each request (and each redirect it follows) is checked."""
    kw = {"transport": transport} if transport is not None else {}
    return httpx.Client(proxy=cfg.proxy, timeout=timeout or cfg["media"].get("timeout_s", 120),
                        follow_redirects=True, headers={"User-Agent": "Mozilla/5.0 xbackup/0.1"},
                        event_hooks={"request": [_guard]}, **kw)


class Progress:
    """What the media download is doing right now, for the web page (in memory only: nothing
    is written for it). `finished` lists media whose state changed, newest last, so a page
    asking with `since` learns which cards to update."""

    def __init__(self):
        self.lock = threading.Lock()
        self.active = False
        self.done = 0
        self.total = 0
        self.items: dict[str, dict] = {}       # media_key -> {got, total}
        self.finished: deque = deque(maxlen=500)   # (seq, media_key)
        self.seq = 0
        # the cursor only means something within this process: a page that asks with another
        # epoch (the server restarted) starts over and reloads what it shows
        self.epoch = secrets.token_hex(4)

    def start(self, total: int) -> None:
        with self.lock:
            self.active, self.done, self.total, self.items = True, 0, total, {}

    def grow(self, n: int) -> None:
        with self.lock:
            self.total += n

    def begin(self, key: str, total: int | None) -> None:
        with self.lock:
            self.items[key] = {"got": 0, "total": total}

    def advance(self, key: str, got: int, total: int | None) -> None:
        it = self.items.get(key)            # a dict update; the lock guards the dict itself
        if it is not None:
            it["got"], it["total"] = got, total or it["total"]

    def end(self, key: str, changed: bool = True) -> None:
        with self.lock:
            self.items.pop(key, None)
            self.done += 1
            if changed:
                self.seq += 1
                self.finished.append((self.seq, key))

    def changed(self, key: str) -> None:
        """A media row changed outside a download (e.g. its size became known)."""
        with self.lock:
            self.seq += 1
            self.finished.append((self.seq, key))

    def stop(self) -> None:
        with self.lock:
            self.active, self.items = False, {}

    def changes(self, since: int, limit: int) -> tuple[list[str], int, bool, bool]:
        """Media changed after `since`, oldest first, at most `limit` entries:
        (keys, cursor for the next call, more waiting, lost: older changes already dropped)."""
        with self.lock:
            oldest = self.finished[0][0] if self.finished else self.seq + 1
            lost = since < self.seq and since + 1 < oldest
            after = [(q, k) for q, k in self.finished if q > since]
            part = after[:limit]
            cursor = part[-1][0] if len(after) > limit else self.seq
            return list(dict.fromkeys(k for _, k in part)), cursor, len(after) > limit, lost

    def snapshot(self, since: int = 0) -> dict:
        with self.lock:
            oldest = self.finished[0][0] if self.finished else self.seq + 1
            return {"active": self.active, "done": self.done, "total": self.total,
                    "items": [{"key": k, **v} for k, v in self.items.items()],
                    "finished": [k for q, k in self.finished if q > since],
                    "seq": self.seq, "lost": since + 1 < oldest and since < self.seq}


PROGRESS = Progress()


def media_policy(conn, cfg, tweet_id: str, depth: int = 0) -> str:
    """download | text_only | skip for one tweet."""
    srcs = {r["source"] for r in conn.execute(
        "SELECT source FROM tweet_sources WHERE tweet_id=?", (tweet_id,))}
    if srcs & {"user", "manual", "import", "mine"}:
        return "download"
    if "like" in srcs:
        own = cfg["likes"].get("media_policy", "skip")
        if own == "download":
            return own
    pols = {r["media_policy"] for r in conn.execute(
        """SELECT f.media_policy FROM tweet_x_folders tf JOIN x_folders f USING(folder_id)
           WHERE tf.tweet_id=? AND f.removed_at IS NULL""", (tweet_id,))}
    if pols:
        for p in ("download", "text_only", "skip"):
            if p in pols:
                return p
    if "bookmark" in srcs:
        return cfg["folders"]["unfiled_policy"]
    if "like" in srcs:
        return cfg["likes"].get("media_policy", "skip")
    if depth < 2:  # referenced tweet: inherit from tweets that quote / retweet / reply to it
        parents = conn.execute(
            "SELECT tweet_id FROM tweets WHERE quoted_id=? OR retweeted_id=? OR reply_to_id=?",
            (tweet_id, tweet_id, tweet_id)).fetchall()
        best = "skip"
        for p in parents:
            pol = media_policy(conn, cfg, p["tweet_id"], depth + 1)
            if pol == "download":
                return pol
            if pol == "text_only":
                best = pol
        return best
    return "skip"


def _policy_any(conn, cfg, tweet_ids: str | None) -> str:
    """A media object shared by several posts is downloaded if any of them wants it."""
    best = "skip"
    for tid in (tweet_ids or "").split(","):
        if not tid:
            continue
        p = media_policy(conn, cfg, tid)
        if p == "download":
            return p
        if p == "text_only":
            best = p
    return best


def _ext(url: str, default: str) -> str:
    suf = Path(urlparse(url).path).suffix.lower().lstrip(".")
    return suf if suf in {"jpg", "jpeg", "png", "gif", "webp", "mp4"} else default


class TooLarge(Exception):
    def __init__(self, size: int, exact: bool = True):
        super().__init__(f"larger than limit ({'' if exact else 'at least '}{size} bytes)")
        self.size = size          # exact size, or a lower bound when the server did not say
        self.exact = exact


def _remote_size(http: httpx.Client, url: str) -> int | None:
    """Content-Length via HEAD (CDN, free). None when the server does not say."""
    if not cdn_url_ok(url):
        return None
    try:
        r = http.head(url)
        if r.status_code == 200 and r.headers.get("content-length", "").isdigit():
            return int(r.headers["content-length"])
    except (httpx.HTTPError, BadHost):
        pass
    return None


def _fetch(http: httpx.Client, url: str, dest: Path, max_bytes: int = 0, progress=None) -> tuple[int, str]:
    """Stream to dest.part, return (bytes, sha256); raises httpx.HTTPStatusError.
    progress(got, total): called as bytes arrive (total None when the server does not say)."""
    if not cdn_url_ok(url):
        raise BadHost(f"not an X CDN address: {urlparse(url or '').hostname}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    h, n = hashlib.sha256(), 0
    try:
        with http.stream("GET", url) as r:
            r.raise_for_status()
            cl = r.headers.get("content-length", "")
            size = int(cl) if cl.isdigit() else None
            if progress:
                progress(0, size)
            with open(part, "wb") as f:
                for chunk in r.iter_bytes(1 << 16):
                    n += len(chunk)
                    if max_bytes and n > max_bytes:
                        cl = r.headers.get("content-length", "")
                        raise TooLarge(int(cl), True) if cl.isdigit() else TooLarge(n, False)
                    h.update(chunk)
                    f.write(chunk)
                    if progress:
                        progress(n, size)
        part.replace(dest)
        return n, h.hexdigest()
    finally:
        if part.exists():
            part.unlink()


def _thumb(src: Path, dest: Path, width: int) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    with Image.open(src) as im:
        im = im.convert("RGB") if im.mode not in ("RGB", "L") else im
        if im.width > width:
            im = im.resize((width, round(im.height * width / im.width)), Image.LANCZOS)
        tmp = dest.with_name(dest.name + ".part")
        im.save(tmp, "WEBP", quality=80)
        tmp.replace(dest)


def run_media(conn, cfg, limit: int = 0, echo=print) -> dict:
    try:
        return _run_media(conn, cfg, limit, echo)
    finally:
        PROGRESS.stop()


def _run_media(conn, cfg, limit: int, echo) -> dict:
    data = cfg.media_dir
    mcfg = cfg["media"]
    max_bytes = int(mcfg.get("max_video_mb") or 0) * 1024 * 1024
    http = cdn_client(cfg)
    stats = {"done": 0, "dedup": 0, "skipped": 0, "too_large": 0, "failed": 0, "gone": 0}

    # Re-queue media skipped earlier whose policy may have changed.
    rows = conn.execute(
        """SELECT m.*, tm.tweet_id, tm.position, t.created_at,
                  (SELECT group_concat(tm2.tweet_id) FROM tweet_media tm2 WHERE tm2.media_key=m.media_key) AS all_tweets
           FROM media m JOIN tweet_media tm USING(media_key) JOIN tweets t USING(tweet_id)
           WHERE m.download_status IN ('pending','skipped')
              OR (m.download_status='failed' AND m.attempts < ?)
           GROUP BY m.media_key ORDER BY t.created_at DESC""", (MAX_ATTEMPTS,)).fetchall()
    tried: set[str] = set()     # downloads attempted in this run (a skip is not an attempt)
    # decide the policy first, so the page's "n of total" counts only files to download
    pols = {m["media_key"]: ("download" if m["skip_reason"] == "forced" else _policy_any(conn, cfg, m["all_tweets"]))
            for m in rows}
    PROGRESS.start(sum(p == "download" for p in pols.values()))

    def forced_since_start():
        # downloads asked for in the web page while this run was going: take them in the same run
        late = conn.execute(
            """SELECT m.*, tm.tweet_id, tm.position, t.created_at, NULL AS all_tweets
               FROM media m JOIN tweet_media tm USING(media_key) JOIN tweets t USING(tweet_id)
               WHERE m.download_status='pending' AND m.skip_reason='forced'
               GROUP BY m.media_key""").fetchall()
        # also posts this run passed over by policy: the user may have asked for them since
        return [m for m in late if m["media_key"] not in tried]

    def queue():
        yield from rows
        while True:
            late = forced_since_start()
            if not late:
                return
            PROGRESS.grow(len(late))
            yield from late

    for m in queue():
        if limit and stats["done"] + stats["dedup"] >= limit:
            break
        pol = "download" if m["skip_reason"] == "forced" else pols.get(m["media_key"]) or "download"
        if pol != "download":
            if m["download_status"] != "skipped" or m["skip_reason"] != "policy":
                # never over a download the user asked for after this run read its list
                if conn.execute("""UPDATE media SET download_status='skipped', skip_reason='policy' WHERE media_key=?
                                   AND """ + NOT_FORCED,
                                (m["media_key"],)).rowcount:
                    PROGRESS.changed(m["media_key"])
            stats["skipped"] += 1
            continue
        month = m["created_at"][:7]
        is_photo = m["type"] == "photo"
        ext = _ext(m["remote_url"], "jpg" if is_photo else "mp4")
        rel = Path("media") / month / f"{m['tweet_id']}_{m['position']}.{ext}"
        dest = data / rel
        thumb_rel = Path("thumbs") / month / f"{m['tweet_id']}_{m['position']}.webp"
        cap = 0 if is_photo or m["skip_reason"] == "forced" else max_bytes
        key = m["media_key"]
        if key in tried:
            continue
        tried.add(key)
        PROGRESS.begin(key, m["bytes"])
        try:
            if cap:
                known = m["bytes"] if m["skip_reason"] == "too_large" else None
                size = known or _remote_size(http, m["remote_url"])
                if size and size > cap:
                    raise TooLarge(size)
            n, sha = _fetch(http, m["remote_url"], dest, cap,
                            progress=lambda got, total, key=key: PROGRESS.advance(key, got, total))
            dup = conn.execute(
                "SELECT local_path, thumb_path FROM media WHERE sha256=? AND media_key<>? AND local_path IS NOT NULL",
                (sha, m["media_key"])).fetchone()
            if dup and dup["local_path"] != str(rel) and (data / dup["local_path"]).exists():
                dest.unlink()
                rel, thumb_rel = Path(dup["local_path"]), dup["thumb_path"]
                stats["dedup"] += 1
            else:
                try:
                    if is_photo:
                        _thumb(dest, data / thumb_rel, mcfg["thumb_width"])
                    elif m["preview_url"]:
                        tmp = data / "thumbs" / ".tmp_preview"
                        _fetch(http, m["preview_url"], tmp)
                        _thumb(tmp, data / thumb_rel, mcfg["thumb_width"])
                        tmp.unlink(missing_ok=True)
                    else:
                        thumb_rel = None
                except Exception as e:  # thumbnail failure is non-fatal
                    echo(f"  thumb failed for {m['media_key']}: {e}")
                    thumb_rel = None
                stats["done"] += 1
            conn.execute(
                """UPDATE media SET local_path=?, thumb_path=?, bytes=?, sha256=?, download_status='done',
                   skip_reason=NULL, attempts=attempts+1, last_error=NULL, downloaded_at=? WHERE media_key=?""",
                (str(rel), str(thumb_rel) if thumb_rel else None, n, sha, now(), m["media_key"]))
        except TooLarge as e:
            # Keep a poster thumbnail so the card still shows something; no retries until the
            # limit is raised (then it is picked up automatically) or the user forces it.
            stats["too_large"] += 1
            if m["preview_url"] and not (data / thumb_rel).exists():
                try:
                    tmp = data / "thumbs" / ".tmp_preview"
                    _fetch(http, m["preview_url"], tmp)
                    _thumb(tmp, data / thumb_rel, mcfg["thumb_width"])
                    tmp.unlink(missing_ok=True)
                except Exception:
                    pass
            if not conn.execute(
                    """UPDATE media SET download_status='skipped', skip_reason='too_large', bytes=?, thumb_path=?,
                       last_error=? WHERE media_key=? AND """ + NOT_FORCED,
                    (e.size, str(thumb_rel) if (data / thumb_rel).exists() else None,
                     f"over {cap // 1048576} MB limit" + ("" if e.exact else " (size unknown; stopped there)"),
                     key)).rowcount:
                # the user asked for it while its size was checked: keep that request and take it
                # again in this run, without the size limit
                tried.discard(key)
                conn.execute("UPDATE media SET bytes=? WHERE media_key=? AND bytes IS NULL", (e.size, key))
                log.info(kv("media.forced_while_checked", media_key=key, bytes=e.size))
            log.info(kv("media.too_large", media_key=m["media_key"], tweet_id=m["tweet_id"],
                        bytes=e.size, exact=e.exact, limit_mb=cap // 1048576))
        except BadHost as e:
            # not X's CDN (e.g. an address from an uploaded archive): never requested, no retries
            stats["failed"] += 1
            log.warning(kv("media.bad_host", media_key=key, tweet_id=m["tweet_id"], error=str(e)[:200]))
            conn.execute("UPDATE media SET download_status='unsupported', last_error=? WHERE media_key=?",
                         (str(e)[:300], key))
        except httpx.HTTPStatusError as e:
            code = e.response.status_code
            st = "gone" if code in GONE else "failed"
            stats[st] += 1
            log.warning(kv("media.http_error", media_key=m["media_key"], tweet_id=m["tweet_id"],
                           status=code, host=urlparse(m["remote_url"]).netloc, result=st))
            conn.execute("UPDATE media SET download_status=?, attempts=attempts+1, last_error=? WHERE media_key=?",
                         (st, f"HTTP {code}", m["media_key"]))
        except Exception as e:
            stats["failed"] += 1
            log.warning(kv("media.failed", media_key=m["media_key"], tweet_id=m["tweet_id"],
                           error=f"{type(e).__name__}: {e}"[:300]))
            conn.execute("UPDATE media SET download_status='failed', attempts=attempts+1, last_error=? WHERE media_key=?",
                         (str(e)[:300], m["media_key"]))
        PROGRESS.end(key)

    for u in conn.execute(
            "SELECT user_id, profile_image_url, avatar_path FROM users WHERE profile_image_url IS NOT NULL").fetchall():
        fetch_avatar(http, data, conn, u)
    http.close()
    log.info(kv("media.run", **stats))
    return stats


def make_http(cfg) -> httpx.Client:
    return cdn_client(cfg)


def fetch_avatar(http, data: Path, conn, u) -> None:
    """One file per distinct image URL so old avatars survive profile changes (undo works)."""
    tag = hashlib.sha1(u["profile_image_url"].encode()).hexdigest()[:10]
    rel = Path("avatars") / u["user_id"] / f"{tag}.{_ext(u['profile_image_url'], 'jpg')}"
    if u["avatar_path"] == str(rel) and (data / rel).exists():
        return
    try:
        if not (data / rel).exists():
            _fetch(http, u["profile_image_url"], data / rel)
        conn.execute("UPDATE users SET avatar_path=? WHERE user_id=?", (str(rel), u["user_id"]))
    except Exception as e:
        log.warning(kv("avatar.failed", user_id=u["user_id"], error=str(e)[:200]))


def probe_sizes(cfg, conn, keys: list[str], workers: int = 4) -> dict[str, int]:
    """File sizes of media not downloaded yet, by a HEAD request to X's CDN (free, no API
    call), stored in media.bytes so each is asked once. Returns the sizes now known."""
    rows = conn.execute(
        f"""SELECT media_key, remote_url, bytes FROM media WHERE media_key IN ({",".join("?" * len(keys))})
            AND download_status<>'done'""", keys).fetchall() if keys else []
    out = {r["media_key"]: r["bytes"] for r in rows if r["bytes"]}
    ask = [r for r in rows if not r["bytes"] and cdn_url_ok(r["remote_url"])]
    if not ask:
        return out
    t0 = time.monotonic()
    with cdn_client(cfg, timeout=15) as http, ThreadPoolExecutor(workers) as ex:
        sizes = list(ex.map(lambda r: _remote_size(http, r["remote_url"]), ask))
    for r, n in zip(ask, sizes):
        if n:
            out[r["media_key"]] = n
            conn.execute("UPDATE media SET bytes=? WHERE media_key=? AND bytes IS NULL", (n, r["media_key"]))
    log.info(kv("media.probe", asked=len(ask), known=sum(1 for n in sizes if n),
                ms=int((time.monotonic() - t0) * 1000)))
    return out
