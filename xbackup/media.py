"""Media + avatar downloader. Talks to the CDN only (no API cost)."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
from urllib.parse import urlparse

import httpx
from PIL import Image

from .db import now
from .log import kv, log

GONE = {403, 404, 410}
MAX_ATTEMPTS = 5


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
    try:
        r = http.head(url)
        if r.status_code == 200 and r.headers.get("content-length", "").isdigit():
            return int(r.headers["content-length"])
    except httpx.HTTPError:
        pass
    return None


def _fetch(http: httpx.Client, url: str, dest: Path, max_bytes: int = 0) -> tuple[int, str]:
    """Stream to dest.part, return (bytes, sha256); raises httpx.HTTPStatusError."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    h, n = hashlib.sha256(), 0
    try:
        with http.stream("GET", url) as r:
            r.raise_for_status()
            with open(part, "wb") as f:
                for chunk in r.iter_bytes(1 << 16):
                    n += len(chunk)
                    if max_bytes and n > max_bytes:
                        cl = r.headers.get("content-length", "")
                        raise TooLarge(int(cl), True) if cl.isdigit() else TooLarge(n, False)
                    h.update(chunk)
                    f.write(chunk)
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
    data = cfg.media_dir
    mcfg = cfg["media"]
    max_bytes = int(mcfg.get("max_video_mb") or 0) * 1024 * 1024
    http = httpx.Client(proxy=cfg.proxy, timeout=mcfg.get("timeout_s", 120), follow_redirects=True,
                        headers={"User-Agent": "Mozilla/5.0 xbackup/0.1"})
    stats = {"done": 0, "dedup": 0, "skipped": 0, "too_large": 0, "failed": 0, "gone": 0}

    # Re-queue media skipped earlier whose policy may have changed.
    rows = conn.execute(
        """SELECT m.*, tm.tweet_id, tm.position, t.created_at,
                  (SELECT group_concat(tm2.tweet_id) FROM tweet_media tm2 WHERE tm2.media_key=m.media_key) AS all_tweets
           FROM media m JOIN tweet_media tm USING(media_key) JOIN tweets t USING(tweet_id)
           WHERE m.download_status IN ('pending','skipped')
              OR (m.download_status='failed' AND m.attempts < ?)
           GROUP BY m.media_key ORDER BY t.created_at DESC""", (MAX_ATTEMPTS,)).fetchall()
    seen = {m["media_key"] for m in rows}

    def forced_since_start():
        # downloads asked for in the web page while this run was going: take them in the same run
        late = conn.execute(
            """SELECT m.*, tm.tweet_id, tm.position, t.created_at, NULL AS all_tweets
               FROM media m JOIN tweet_media tm USING(media_key) JOIN tweets t USING(tweet_id)
               WHERE m.download_status='pending' AND m.skip_reason='forced'
               GROUP BY m.media_key""").fetchall()
        return [m for m in late if m["media_key"] not in seen and not seen.add(m["media_key"])]

    def queue():
        yield from rows
        while True:
            late = forced_since_start()
            if not late:
                return
            yield from late

    for m in queue():
        if limit and stats["done"] + stats["dedup"] >= limit:
            break
        pol = "download" if m["skip_reason"] == "forced" else _policy_any(conn, cfg, m["all_tweets"])
        if pol != "download":
            if m["download_status"] != "skipped" or m["skip_reason"] != "policy":
                conn.execute("UPDATE media SET download_status='skipped', skip_reason='policy' WHERE media_key=?",
                             (m["media_key"],))
            stats["skipped"] += 1
            continue
        month = m["created_at"][:7]
        is_photo = m["type"] == "photo"
        ext = _ext(m["remote_url"], "jpg" if is_photo else "mp4")
        rel = Path("media") / month / f"{m['tweet_id']}_{m['position']}.{ext}"
        dest = data / rel
        thumb_rel = Path("thumbs") / month / f"{m['tweet_id']}_{m['position']}.webp"
        cap = 0 if is_photo or m["skip_reason"] == "forced" else max_bytes
        try:
            if cap:
                known = m["bytes"] if m["skip_reason"] == "too_large" else None
                size = known or _remote_size(http, m["remote_url"])
                if size and size > cap:
                    raise TooLarge(size)
            n, sha = _fetch(http, m["remote_url"], dest, cap)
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
            conn.execute(
                """UPDATE media SET download_status='skipped', skip_reason='too_large', bytes=?, thumb_path=?,
                   last_error=? WHERE media_key=?""",
                (e.size, str(thumb_rel) if (data / thumb_rel).exists() else None,
                 f"over {cap // 1048576} MB limit" + ("" if e.exact else " (size unknown; stopped there)"),
                 m["media_key"]))
            log.info(kv("media.too_large", media_key=m["media_key"], tweet_id=m["tweet_id"],
                        bytes=e.size, exact=e.exact, limit_mb=cap // 1048576))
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

    for u in conn.execute(
            "SELECT user_id, profile_image_url, avatar_path FROM users WHERE profile_image_url IS NOT NULL").fetchall():
        fetch_avatar(http, data, conn, u)
    http.close()
    log.info(kv("media.run", **stats))
    return stats


def make_http(cfg) -> httpx.Client:
    return httpx.Client(proxy=cfg.proxy, timeout=cfg["media"].get("timeout_s", 120), follow_redirects=True,
                        headers={"User-Agent": "Mozilla/5.0 xbackup/0.1"})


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
