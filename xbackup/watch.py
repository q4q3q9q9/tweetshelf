"""Watched accounts: resolve a target, then backfill / incrementally fetch its own posts."""
from __future__ import annotations

import re
import time
from datetime import datetime, timedelta, timezone

from .db import now, tx
from .ingest import ingest_payload, resolve, stash, unstash, upsert_user
from .log import kv, log
from .xapi import TWEET_PARAMS, USER_FIELDS, XApiError, XClient

TWEPOCH_MS = 1288834974657
# Upper bounds for estimates. 'all' stops after ~800 recent activities. 'all-max' (no exclude) is
# documented as 3200 but was seen paging further back, so its bound is the account's own post
# count when known (3200 only when it is not).
TIMELINE_LIMIT = {"all": 800, "all-max": 3200}
# Incremental windows end this long before "now": a post a few seconds old may not be in the
# timeline yet, or the host clock may run ahead of X's. Whatever lies above the window is read
# by the next run, so the margin skips nothing and costs nothing.
SYNC_MARGIN = timedelta(minutes=5)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def snowflake_at(dt: datetime) -> str:
    """Smallest possible post id created at `dt` (used as a free since_id for 'from now')."""
    ms = int(dt.timestamp() * 1000)
    return str((ms - TWEPOCH_MS) << 22)


def parse_target(s: str) -> tuple[str, str]:
    """-> ('id'|'username'|'tweet', value)"""
    s = s.strip()
    m = re.search(r"(?:x|twitter)\.com/[^/\s]+/status(?:es)?/(\d+)", s)
    if m:
        return "tweet", m.group(1)
    m = re.search(r"(?:x|twitter)\.com/([A-Za-z0-9_]{1,15})/?(?:[?#].*)?$", s)
    if m:
        return "username", m.group(1)
    if re.fullmatch(r"\d{2,20}", s):
        return "id", s
    m = re.fullmatch(r"@?([A-Za-z0-9_]{1,15})", s)
    if m:
        return "username", m.group(1)
    raise ValueError(f"cannot understand target {s!r}")


def resolve_target(cli: XClient, conn, target: str, before_paid=None) -> dict:
    """Local first (free); otherwise one paid lookup. Returns the users row as dict."""
    kind, val = parse_target(target)
    row = None
    if kind == "username":
        row = conn.execute("SELECT * FROM users WHERE username=? COLLATE NOCASE", (val,)).fetchone()
    elif kind == "id":
        row = conn.execute("SELECT * FROM users WHERE user_id=?", (val,)).fetchone()
    elif kind == "tweet":
        row = conn.execute("SELECT u.* FROM tweets t JOIN users u ON u.user_id=t.author_id "
                           "WHERE t.tweet_id=?", (val,)).fetchone()
    if row:
        log.info(kv("watch.resolve", target_kind=kind, user_id=row["user_id"], cost="local"))
        return dict(row)
    if before_paid:
        before_paid()
    if kind == "tweet":
        j = cli.get("/2/tweets", {**TWEET_PARAMS, "ids": val}, kind="post", endpoint="tweets/lookup")
        pid = stash(conn, j, "manual")
        resolve(cli, conn, j)
        with tx(conn):
            unstash(conn, pid)
            ingest_payload(conn, j, "manual")
        uid = (j.get("data") or [{}])[0].get("author_id")
        if not uid:
            err = (j.get("errors") or [{}])[0]
            raise ValueError(f"这条推文拿不到（可能已删除或锁推）：{err.get('detail') or err.get('title') or ''}".rstrip("："))
    else:
        path = f"/2/users/by/username/{val}" if kind == "username" else f"/2/users/{val}"
        j = cli.get(path, {"user.fields": USER_FIELDS}, kind="user", endpoint="users/lookup_one")
        if not j.get("data"):
            raise ValueError(f"user not found: {(j.get('errors') or [{}])[0].get('detail')}")
        with tx(conn):
            upsert_user(conn, j["data"])
        uid = j["data"]["id"]
    row = conn.execute("SELECT * FROM users WHERE user_id=?", (uid,)).fetchone()
    if row is None:
        raise ValueError("推文的作者资料拿不到（可能已被封禁或删除）")
    log.info(kv("watch.resolve", target_kind=kind, user_id=uid, cost="api"))
    return dict(row)


def estimate(cfg, user: dict, mode: str, value: int | None, conn=None, *, quotes: bool = True) -> dict:
    """Cost of the initial backfill: an upper bound on the number of posts, priced with the
    average media per post seen in this archive (1 until there is history). Authors and quoted
    posts that are not stored yet are looked up on top of this."""
    avg_media = 1.0
    if conn is not None:
        from .impact import _avg_media
        avg_media = _avg_media(conn, "t.tweet_id IN (SELECT tweet_id FROM tweet_sources WHERE source='user')")
    price = cfg["prices"]["post_read"] + cfg["prices"].get("media_read", 0) * avg_media
    tc = user.get("tweet_count") or 0
    if mode == "now":
        n = 0
    elif mode == "count":
        full, rest = divmod(max(value or 0, 1), 100)   # pages hold 5..100 posts
        n = full * 100 + (max(rest, 5) if rest else 0)
    elif mode == "all-max":
        n = tc or TIMELINE_LIMIT[mode]
    elif mode in TIMELINE_LIMIT:
        n = min(tc, TIMELINE_LIMIT[mode]) if tc else TIMELINE_LIMIT[mode]
    elif mode == "months":
        n = min(tc, 3200) if tc else 3200     # unknown rate; the bound is the API limit
    else:
        raise ValueError(mode)
    out = {"max_posts": n, "max_usd": round(n * price, 3), "avg_media": round(avg_media, 2)}
    if mode == "count" and not quotes:
        # quotes cannot be excluded on X's side: "last N" reads (and pays for) the quotes it
        # skips until N others are kept, up to the end of the timeline
        cap = max(n, min(tc, TIMELINE_LIMIT["all-max"]) if tc else TIMELINE_LIMIT["all-max"])
        out.update(max_posts=cap, max_usd=round(cap * price, 3), keep_posts=value,
                   note=(f"没勾选「保留引用转推」：跳过的引用 X 照样计费，会一直往前读到存够 {value} 条为止。"
                         f"费用取决于 TA 发引用的多少，最坏要读到 {cap} 条"))
    return out


def filters_key(retweets, replies, quotes) -> str:
    """Which posts a coverage range holds. Ranges fetched with other settings do not count:
    e.g. after turning on replies, older replies were never kept and must be fetched again."""
    return f"rt{int(bool(retweets))}re{int(bool(replies))}q{int(bool(quotes))}"


def _wkey(w) -> str:
    return filters_key(w["include_retweets"], w["include_replies"], w["keep_quotes"])


def covers(a: str, b: str) -> bool:
    """Posts kept under filters `a` include every post kept under filters `b` (each of
    retweets / replies / quotes is on in `a` whenever it is on in `b`)."""
    pa, pb = re.fullmatch(r"rt([01])re([01])q([01])", a or ""), re.fullmatch(r"rt([01])re([01])q([01])", b or "")
    return bool(pa and pb) and all(x >= y for x, y in zip(pa.groups(), pb.groups()))


def _top(conn, uid: str, key: str) -> int | None:
    r = conn.execute("SELECT MAX(CAST(to_id AS INTEGER)) FROM user_coverage WHERE user_id=? AND filters=?",
                     (uid, key)).fetchone()[0]
    return int(r) if r is not None else None


def _latest_key(conn, uid: str, exclude: str) -> str | None:
    """The filters whose coverage reaches furthest: the ones that were in use most recently."""
    r = conn.execute("""SELECT filters FROM user_coverage WHERE user_id=? AND filters<>?
                        ORDER BY CAST(to_id AS INTEGER) DESC LIMIT 1""", (uid, exclude)).fetchone()
    return r["filters"] if r else None


def history_refetch_needed(conn, uid: str, new_key: str) -> bool:
    """Would switching to `new_key` have to read the history again? Only when no stored
    coverage keeps at least what the new filters keep (i.e. something was turned on that was
    never fetched before)."""
    keys = [r[0] for r in conn.execute("SELECT DISTINCT filters FROM user_coverage WHERE user_id=?", (uid,))]
    return bool(keys) and not any(k == new_key or covers(k, new_key) for k in keys)


def switch_filters(conn, uid: str, old_key: str | None, new_key: str) -> dict:
    """Coverage for `new_key` after the retweet / reply / quote settings changed (run inside a
    transaction). The new settings take effect from where the old ones last synced, so posts
    made since that sync are fetched with the new settings rather than skipped.

    * Ranges fetched with filters that keep at least as much stay valid and are copied (turning
      something off never re-reads anything).
    * Filters used for the first time that keep more than anything stored: start at the old
      settings' last position, and the configured backfill reads the history again.
    * Filters used before: the period under the old settings counts as done for them too."""
    if old_key == new_key:
        return {"switched": False}
    had_own = _top(conn, uid, new_key) is not None
    for r in conn.execute("SELECT filters, from_id, to_id, complete_to_start FROM user_coverage "
                          "WHERE user_id=? AND filters<>?", (uid, new_key)).fetchall():
        if covers(r["filters"], new_key):
            _add_coverage(conn, uid, r["from_id"], r["to_id"], r["complete_to_start"], key=new_key)
    if old_key is None or old_key == new_key or _top(conn, uid, old_key) is None:
        old_key = _latest_key(conn, uid, new_key)
    old_top = _top(conn, uid, old_key) if old_key else None
    new_top = _top(conn, uid, new_key)
    refetch = False
    if new_top is None:
        start = old_top if old_top is not None else int(snowflake_at(_utcnow()))
        _add_coverage(conn, uid, str(start), str(start), key=new_key)
        refetch = old_top is not None and not had_own
    elif old_top is not None and new_top < old_top:
        for r in conn.execute("SELECT from_id, to_id FROM user_coverage WHERE user_id=? AND filters=?",
                              (uid, old_key)).fetchall():
            lo, hi = max(int(r["from_id"]), new_top), int(r["to_id"])
            if hi > new_top:
                _add_coverage(conn, uid, str(lo), str(hi), key=new_key)
    if refetch:
        conn.execute("""UPDATE watch_users SET backfill_done=0, backfill_progress=0, backfill_kept=0, backfill_check=0
                        WHERE user_id=?""", (uid,))
    log.info(kv("watch.filters_switched", user_id=uid, old=old_key, new=new_key, history_refetch=refetch))
    return {"switched": True, "history_refetch": refetch}


def ensure_start(conn, uid: str, prev_key: str | None = None) -> None:
    """Call after the account's settings changed (prev_key: the filters before the change)."""
    w = conn.execute("SELECT * FROM watch_users WHERE user_id=?", (uid,)).fetchone()
    if not w:
        return
    key = _wkey(w)
    if prev_key == key or (prev_key is None and _top(conn, uid, key) is not None):
        return
    with tx(conn):
        switch_filters(conn, uid, prev_key, key)


def add_watch(conn, user_id: str, mode: str, value: int | None, *, retweets=False, replies=False,
              quotes=True) -> None:
    with tx(conn):
        prev = conn.execute("SELECT * FROM watch_users WHERE user_id=?", (user_id,)).fetchone()
        conn.execute(
            """INSERT INTO watch_users(user_id,enabled,include_retweets,include_replies,keep_quotes,
               added_at,backfill_mode,backfill_value,backfill_done,backfill_kept) VALUES(?,1,?,?,?,?,?,?,0,0)
               ON CONFLICT(user_id) DO UPDATE SET enabled=1, include_retweets=excluded.include_retweets,
               include_replies=excluded.include_replies, keep_quotes=excluded.keep_quotes,
               backfill_mode=excluded.backfill_mode, backfill_value=excluded.backfill_value,
               backfill_done=0, backfill_progress=0, backfill_kept=0, backfill_check=0""",
            (user_id, int(retweets), int(replies), int(quotes), now(), mode, value),
        )
        # Fix the starting point now: everything posted after this moment is fetched by the first
        # sync, however much later it runs. Re-adding an account keeps its existing coverage.
        key = filters_key(retweets, replies, quotes)
        if prev is not None and _wkey(prev) != key:
            switch_filters(conn, user_id, _wkey(prev), key)       # settings of a known account changed
        elif not conn.execute("SELECT 1 FROM user_coverage WHERE user_id=? AND filters=?", (user_id, key)).fetchone():
            start = snowflake_at(_utcnow())
            _add_coverage(conn, user_id, start, start, key=key)
    log.info(kv("watch.add", user_id=user_id, mode=mode, value=value, retweets=retweets,
                replies=replies, quotes=quotes))


def _batch_origin(conn, w, read: int) -> int | None:
    """Newest end (exclusive) of the account's current backfill batch, from the request log.
    The batch made the last requests and read exactly `read` posts since it began (re-adding an
    account or widening its filters starts a new batch at 0), so walking the backfill requests
    back from the newest until they add up to `read` reaches its first request, whose until_id
    is where it began. None when the log does not go back that far."""
    total = 0
    for r in conn.execute(
            """SELECT items_returned, json_extract(params_json, '$.until_id') AS until FROM api_calls
               WHERE job_key=? AND endpoint LIKE '%:backfill-%' AND http_status=200 ORDER BY id DESC""",
            (f"user:{w['user_id']}",)):
        total += int(r["items_returned"] or 0)
        if total >= read:
            return int(r["until"]) if r["until"] else None
    return None


def legacy_kept(conn, w) -> int | None:
    """Versions before backfill_kept counted every post read in backfill_progress, filtered
    quotes too. Recover how many of them the current backfill batch kept; None if that cannot
    be told (the caller then asks the user instead of guessing).

    * quotes kept: nothing was dropped locally (retweets / replies are excluded on X's side), so
      every post read was kept -- except stashed ones deleted since (replay skips them).
    * quotes skipped: count the posts stored or stashed between the bottom of the coverage and
      the batch's start (from the request log) that the current settings keep, deleted ones
      excluded, never more than was read."""
    import json
    read = int(w["backfill_progress"] or 0)
    if not read:
        return 0
    uid = w["user_id"]
    stashed, deleted = [], 0
    for r in conn.execute("SELECT payload FROM pending_payloads WHERE source='user' AND source_ref=?", (uid,)):
        data = json.loads(r["payload"]).get("data") or []
        for t in (data if isinstance(data, list) else [data]):
            if not t.get("id") or t.get("author_id") not in (uid, None):
                continue
            if conn.execute("SELECT 1 FROM ignored_tweets WHERE tweet_id=?", (t["id"],)).fetchone():
                deleted += 1
            elif _keep(t, w):
                stashed.append(t)
    if w["keep_quotes"]:
        return max(0, read - deleted)
    origin = _batch_origin(conn, w, read)
    if origin is None:
        return None
    bottom = conn.execute("SELECT MIN(CAST(from_id AS INTEGER)) FROM user_coverage WHERE user_id=? AND filters=?",
                          (uid, _wkey(w))).fetchone()[0]
    bottom = int(bottom) if bottom is not None else 0
    kept = (" AND t.quoted_id IS NULL"
            + ("" if w["include_retweets"] else " AND t.retweeted_id IS NULL")
            + ("" if w["include_replies"] else " AND t.reply_to_id IS NULL"))
    ids = {r[0] for r in conn.execute(
        """SELECT t.tweet_id FROM tweets t JOIN tweet_sources s ON s.tweet_id=t.tweet_id AND s.source='user'
           WHERE t.author_id=? AND CAST(t.tweet_id AS INTEGER) < ? AND CAST(t.tweet_id AS INTEGER) >= ?""" + kept,
        (uid, origin, bottom))}
    ids |= {t["id"] for t in stashed if bottom <= int(t["id"]) < origin}
    return min(len(ids), read)


def backfill_kept(conn, w, save: bool = False) -> int:
    """Posts the backfill has kept so far (connect() fills older rows in; this covers a row
    written by an older version while this one was running)."""
    if w["backfill_kept"] is not None:
        return int(w["backfill_kept"])
    n = legacy_kept(conn, w) or 0
    if save:                                   # outside a transaction (sync_user)
        with tx(conn):
            conn.execute("UPDATE watch_users SET backfill_kept=? WHERE user_id=?", (n, w["user_id"]))
    return n


def backfill_change(cfg, conn, uid: str, mode: str, value: int | None) -> dict:
    """What switching an archived account to another backfill mode would still read. Coverage
    already stored stays valid: the next run only continues below the oldest post fetched so
    far, so nothing already paid for is read again. Returns an upper bound."""
    w = conn.execute("SELECT * FROM watch_users WHERE user_id=?", (uid,)).fetchone()
    u = conn.execute("SELECT * FROM users WHERE user_id=?", (uid,)).fetchone()
    if not w or not u:
        raise ValueError("not an archived account")
    progress = int(w["backfill_progress"] or 0)
    kept = backfill_kept(conn, w)
    reached = conn.execute("SELECT MAX(complete_to_start) FROM user_coverage WHERE user_id=? AND filters=?",
                           (uid, _wkey(w))).fetchone()[0] or 0
    base = {"progress": progress, "max_posts": 0, "max_usd": 0.0, "covered": False}
    if mode == "now":
        return base
    if mode in COMPLETE_LEVEL and reached >= COMPLETE_LEVEL[mode]:
        return {**base, "covered": True}         # an earlier pass already reached that far back
    if mode in COMPLETE_LEVEL and reaches_account_start(conn, uid):
        return {**base, "covered": True}         # history already goes back to the account's start
    if mode == "count":
        left = max(0, int(value or 0) - kept)
        if not left:
            return {**base, "covered": True}
        est = estimate(cfg, dict(u), "count", left, conn, quotes=bool(w["keep_quotes"]))
        return {**base, "max_posts": est["max_posts"], "max_usd": est["max_usd"],
                **({"note": est["note"]} if est.get("note") else {})}
    est = estimate(cfg, dict(u), mode, value, conn, quotes=bool(w["keep_quotes"]))
    n = max(0, est["max_posts"] - progress) if est["max_posts"] else 0
    per = est["max_usd"] / est["max_posts"] if est["max_posts"] else 0.0
    return {**base, "max_posts": n, "max_usd": round(n * per, 3)}


def reaches_account_start(conn, uid: str) -> bool | None:
    """Does the stored history (current settings) go back to within two months of the account's
    creation? Then nothing older exists and a deeper backfill has nothing left to read.
    None when unknown (no coverage yet or no creation date)."""
    w = conn.execute("SELECT * FROM watch_users WHERE user_id=?", (uid,)).fetchone()
    u = conn.execute("SELECT account_created_at FROM users WHERE user_id=?", (uid,)).fetchone()
    if not w or not u or not u["account_created_at"]:
        return None
    rs = _ranges(conn, uid, _wkey(w))
    if not rs:
        return None
    bottom = datetime.fromtimestamp(((rs[-1][0] >> 22) + TWEPOCH_MS) / 1000, timezone.utc)
    created = datetime.fromisoformat(u["account_created_at"].replace("Z", "+00:00"))
    return bottom - created <= timedelta(days=60)


def set_backfill(conn, uid: str, mode: str, value: int | None) -> None:
    """Change an archived account's backfill mode. Progress and coverage are kept; the next run
    continues below the oldest stored post (e.g. 'all' -> 'all-max' only reads what is older)."""
    with tx(conn):
        cur = conn.execute(
            "UPDATE watch_users SET backfill_mode=?, backfill_value=?, backfill_done=?, backfill_check=0 WHERE user_id=?",
            (mode, value if mode in ("count", "months") else None, 1 if mode == "now" else 0, uid))
        if not cur.rowcount:
            raise ValueError("not an archived account")
    log.info(kv("watch.backfill_mode", user_id=uid, mode=mode, value=value))


# ------------------------------------------------------------------ coverage
# How far back a finished backfill is known to reach. 'all' (timeline, X filters) = 1. Level 2
# was 'all-max' while it read the timeline with exclude=retweets: probed 2026-11-27, X then ends
# the paging early (no next page at 2025-08 although the account goes back to 2023). 'all-max' now
# reads full-archive search (level 4), so accounts that only reached level 2 can continue below
# what they have (only when the user re-applies the mode: nothing resumes, and spends, by itself).
COMPLETE_LEVEL = {"all": 1, "all-max": 4}


def _add_coverage(conn, uid: str, lo: str, hi: str, complete: int = 0, *, key: str) -> None:
    """Record that every post of uid with lo <= id <= hi that the `key` settings keep has
    been fetched, merging overlapping ranges of the same settings."""
    lo_i, hi_i = int(lo), int(hi)
    rows = conn.execute("SELECT * FROM user_coverage WHERE user_id=? AND filters=?", (uid, key)).fetchall()
    for r in rows:
        a, b = int(r["from_id"]), int(r["to_id"])
        if a <= hi_i + 1 and lo_i <= b + 1:     # overlap or adjacent
            lo_i, hi_i = min(lo_i, a), max(hi_i, b)
            complete = max(int(complete), int(r["complete_to_start"]))
            conn.execute("DELETE FROM user_coverage WHERE user_id=? AND filters=? AND from_id=?",
                         (uid, key, r["from_id"]))
    conn.execute("INSERT INTO user_coverage(user_id,filters,from_id,to_id,complete_to_start) VALUES(?,?,?,?,?)",
                 (uid, key, str(lo_i), str(hi_i), int(complete)))


def _keep(t: dict, w) -> bool:
    types = {r["type"] for r in t.get("referenced_tweets") or []}
    if "replied_to" in types and not w["include_replies"]:
        return False
    if "retweeted" in types and not w["include_retweets"]:
        return False
    if "quoted" in types and not w["keep_quotes"]:
        return False
    return True


def _page_loop(cli, conn, w, params: dict, upper: str, label: str, *, since: str | None = None,
               max_posts: int | None = None, backfill: bool = False, level: int = 0,
               search: str | None = None) -> dict:
    """Fetch pages of /2/users/:id/tweets in the window (since, upper), newest first. With
    `search` (a full-archive search query) the same window is read from /2/tweets/search/all.

    Every page is committed together with the coverage it proves ([page's oldest id, upper]:
    nothing in between can be missing because pages are contiguous) and, for a backfill, the
    progress count. An interrupted run therefore leaves a gap that the next run fills without
    re-reading (and re-paying for) what was already saved.

    max_posts ("last N"): N counts posts the account's settings keep, not posts read; pages
    are read until N are kept or X has no more."""
    uid = w["user_id"]
    token, returned, kept, dropped, pages = None, 0, 0, 0, 0
    reached_end = False
    while True:
        p = dict(params)
        if since:
            p["since_id"] = since
        p["until_id"] = upper
        if token:
            p["next_token" if search else "pagination_token"] = token
        p["max_results"] = max(5, min(100, max_posts - kept)) if max_posts else 100
        if search:
            p["query"] = search
            if pages:
                time.sleep(SEARCH_PAUSE_S)            # full-archive search: about 1 request a second
            j = cli.get(SEARCH_PATH, p, kind="post", endpoint=f"search/all:{label}")
        else:
            j = cli.get(f"/2/users/{uid}/tweets", p, kind="post", endpoint=f"users/tweets:{label}")
        pages += 1
        data = j.get("data") or []
        meta = j.get("meta") or {}
        token = meta.get("next_token")
        if max_posts:
            # stop at the post that completes "last N" (counting kept posts only); what follows
            # it on the page is older and treated as not covered, so a later, larger N reads it
            left, cut = max_posts - kept, None
            for i, t in enumerate(data):
                if _keep(t, w):
                    left -= 1
                    if left <= 0:
                        cut = i + 1
                        break
            if cut is not None and cut < len(data):
                data = data[:cut]
                meta = {**meta, "oldest_id": data[-1]["id"]}
                token = token or "truncated"
                j = {**j, "data": data}
        keep = {**j, "data": [t for t in data if _keep(t, w)]}
        end = not token
        key = _wkey(w)

        def progress(c, data=data, meta=meta, end=end, keep=keep):
            # the coverage this page proves (and the backfill count) is committed together with
            # the stored page, before any follow-up lookup can fail
            if data:
                oldest = meta.get("oldest_id") or data[-1]["id"]
                _add_coverage(c, uid, since if (end and since) else oldest, upper, key=key,
                              complete=level if (end and backfill and not max_posts and "start_time" not in params) else 0)
            elif end and since:
                _add_coverage(c, uid, since, upper, key=key)
            elif end and backfill and "start_time" not in params and not max_posts:
                _add_coverage(c, uid, upper, upper, complete=level, key=key)
            if backfill:
                # progress = posts read (billed); kept = posts the settings keep ("last N")
                c.execute("""UPDATE watch_users SET backfill_progress=COALESCE(backfill_progress,0)+?,
                             backfill_kept=COALESCE(backfill_kept,0)+? WHERE user_id=?""",
                          (len(data), len(keep["data"]), uid))
        pid = stash(conn, keep, "user", uid, also=progress)
        from .sync import finish_payload
        finish_payload(cli, conn, pid)
        kept += len(keep["data"])
        dropped += len(data) - len(keep["data"])
        returned += len(data)
        if end:
            reached_end = True
            break
        if max_posts and kept >= max_posts:
            break
    return {"pages": pages, "returned": returned, "kept": kept, "dropped_local": dropped, "reached_end": reached_end}


SEARCH_PATH = "/2/tweets/search/all"
SEARCH_PAUSE_S = 1.1


def _refresh_username(cli, conn, uid: str) -> None:
    """Search matches `from:<username>`: a renamed account would match nothing and its backfill
    would look finished. One profile read (about $0.01) before each search backfill avoids that."""
    try:
        j = cli.get(f"/2/users/{uid}", {"user.fields": USER_FIELDS}, kind="user", endpoint="users/lookup:search-name")
    except XApiError as e:
        log.warning(kv("watch.search_name_check_failed", user_id=uid, status=e.status))
        return
    if (j.get("data") or {}).get("id") == uid:
        with tx(conn):
            upsert_user(conn, j["data"])


def search_query(conn, w) -> str:
    """Full-archive search query for an account's own posts, filtered on X's side by the
    account's settings, so retweets / replies / quotes it does not keep are never billed."""
    u = conn.execute("SELECT username FROM users WHERE user_id=?", (w["user_id"],)).fetchone()
    q = [f"from:{u['username'] if u and u['username'] else w['user_id']}"]
    if not w["include_retweets"]:
        q.append("-is:retweet")
    if not w["include_replies"]:
        q.append("-is:reply")
    if not w["keep_quotes"]:
        q.append("-is:quote")
    return " ".join(q)


def _exclude(w, backfill_mode: str | None = None) -> str | None:
    ex = []
    if not w["include_retweets"]:
        ex.append("retweets")
    if not w["include_replies"]:
        ex.append("replies")
    return ",".join(ex) or None


def _ranges(conn, uid: str, key: str) -> list[tuple[int, int]]:
    """Coverage ranges for one filter set, newest first."""
    return sorted(((int(r["from_id"]), int(r["to_id"])) for r in
                   conn.execute("SELECT from_id, to_id FROM user_coverage WHERE user_id=? AND filters=?", (uid, key))),
                  key=lambda x: -x[1])


def sync_user(cli: XClient, conn, cfg, uid: str) -> dict:
    w = conn.execute("SELECT * FROM watch_users WHERE user_id=?", (uid,)).fetchone()
    if not w or not w["enabled"]:
        return {"skipped": "not watched"}
    job = f"user:{uid}"
    cli.job_key = job
    report: dict = {}
    base = {**TWEET_PARAMS}
    ex = _exclude(w)
    if ex:
        base["exclude"] = ex

    key = _wkey(w)
    if not _ranges(conn, uid, key):
        # first sync with these settings (changed without going through the page, or an account
        # added before start points were stored): same rules as a settings change
        with tx(conn):
            switch_filters(conn, uid, None, key)
        w = conn.execute("SELECT * FROM watch_users WHERE user_id=?", (uid,)).fetchone()

    # 1) gaps left by interrupted runs, newest first
    ranges = _ranges(conn, uid, key)
    gaps = [(lower[1], upper[0]) for upper, lower in zip(ranges, ranges[1:]) if lower[1] + 1 < upper[0]]
    for since, upper in gaps:
        report.setdefault("gaps", []).append(
            _page_loop(cli, conn, w, base, str(upper), "gap", since=str(since)))

    # 2) everything newer than the newest covered post, up to a few minutes ago
    top = _ranges(conn, uid, key)[0][1]
    upper = snowflake_at(_utcnow() - SYNC_MARGIN)
    if int(upper) > top + 1:
        report["incremental"] = _page_loop(cli, conn, w, base, upper, "inc", since=str(top))
    else:
        report["incremental"] = {"skipped": "nothing older than the safety margin yet"}

    # 3) one-off backfill below the oldest covered post (resumable: progress is stored per page)
    mode = w["backfill_mode"]
    if mode and mode != "now" and not w["backfill_done"] and w["backfill_check"]:
        # upgraded: how much this backfill had kept could not be told; waits for the user
        report["backfill"] = {"paused": "needs confirmation"}
    elif mode and mode != "now" and not w["backfill_done"]:
        p = dict(base)
        bex = _exclude(w, mode)
        p.pop("exclude", None)
        if bex:
            p["exclude"] = bex
        max_posts = None
        if mode == "count":
            max_posts = max(0, int(w["backfill_value"] or 0) - backfill_kept(conn, w, save=True))
        elif mode == "months":
            start = datetime.fromisoformat(w["added_at"].replace("Z", "+00:00")) - timedelta(days=30 * int(w["backfill_value"] or 1))
            p["start_time"] = start.strftime("%Y-%m-%dT%H:%M:%SZ")
        bottom = _ranges(conn, uid, key)[-1][0]
        reached = conn.execute("SELECT MAX(complete_to_start) FROM user_coverage WHERE user_id=? AND filters=?",
                               (uid, key)).fetchone()[0] or 0
        # 'all' finished does not mean 'all-max' finished: all-max goes further back (no exclude)
        needed = COMPLETE_LEVEL.get(mode, 1)
        if (max_posts is None or max_posts > 0) and reached < needed:
            if mode == "all-max":
                # full-archive search below the oldest covered post: nothing already covered is
                # read again, and X filters by the account's settings before billing
                sp = {k: v for k, v in base.items() if k != "exclude"}
                _refresh_username(cli, conn, uid)
                r = _page_loop(cli, conn, w, sp, str(bottom), "backfill-search", backfill=True,
                               level=COMPLETE_LEVEL[mode], search=search_query(conn, w))
            else:
                r = _page_loop(cli, conn, w, p, str(bottom), f"backfill-{mode}", max_posts=max_posts,
                               backfill=True, level=COMPLETE_LEVEL.get(mode, 0))
            report["backfill"] = r
            done = r["reached_end"] or (max_posts is not None and r["kept"] >= max_posts)
        else:
            done = True
        if done:
            with tx(conn):
                conn.execute("UPDATE watch_users SET backfill_done=1 WHERE user_id=?", (uid,))

    newest = str(_ranges(conn, uid, key)[0][1])
    with tx(conn):
        conn.execute(
            """INSERT INTO sync_state(job_key,newest_id,last_run_at,last_status) VALUES(?,?,?,'ok')
               ON CONFLICT(job_key) DO UPDATE SET newest_id=excluded.newest_id,
               last_run_at=excluded.last_run_at,last_status='ok',last_error=NULL""",
            (job, newest, now()),
        )
    log.info(kv("watch.sync", user_id=uid, report=report))
    return report


def sync_all_users(cli: XClient, conn, cfg) -> dict:
    out = {}
    for w in conn.execute("SELECT user_id FROM watch_users WHERE enabled=1 ORDER BY added_at").fetchall():
        try:
            out[w["user_id"]] = sync_user(cli, conn, cfg, w["user_id"])
        except Exception as e:  # one account failing must not stop the rest
            log.error(kv("watch.sync_failed", user_id=w["user_id"], error=str(e)[:300]))
            out[w["user_id"]] = {"error": str(e)[:200]}
            if "Budget" in type(e).__name__:
                raise
        time.sleep(0.5)
    return out
