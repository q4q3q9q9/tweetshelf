"""Bookmark + X bookmark-folder sync jobs."""
from __future__ import annotations

import math
from datetime import datetime, timezone

from .db import get_meta, now, set_meta, tx
import json

from .ingest import ingest_payload, resolve, stash, unstash
from .log import kv, log
from .xapi import TWEET_PARAMS, CursorRejected, XClient, paged_get

# Bookmark order numbers. Each run numbers its items downward from (top + SEQ_SPAN), newest
# first, so a run can write page by page without knowing how many new items will follow,
# and every later run still sorts above every earlier one. X shows at most 800 bookmarks.
SEQ_SPAN = 100_000
SEQ_ROOM = 1_000      # how far stored items move down when a new one belongs between two of them


def free_seq(conn, table: str, seq: int, kind: str | None = None) -> None:
    """A new item goes right below a stored one, but the next stored item may already hold that
    number (consecutive numbers). Then that item and everything below it move down SEQ_ROOM,
    keeping their order and leaving room for the new ones."""
    where, args = ("kind=? AND ", (kind,)) if kind else ("", ())
    if conn.execute(f"SELECT 1 FROM {table} WHERE {where}seq=?", (*args, seq)).fetchone():
        conn.execute(f"UPDATE {table} SET seq=seq-? WHERE {where}seq<=?", (SEQ_ROOM, *args, seq))
UNAVAILABLE_RETRY_DAYS = 7


def _state(conn, job: str, status: str, error: str | None = None, newest: str | None = None,
           cursor: str | None = "keep") -> None:
    conn.execute(
        """INSERT INTO sync_state(job_key,newest_id,last_run_at,last_status,last_error) VALUES(?,?,?,?,?)
           ON CONFLICT(job_key) DO UPDATE SET newest_id=COALESCE(excluded.newest_id,newest_id),
           last_run_at=excluded.last_run_at,last_status=excluded.last_status,last_error=excluded.last_error""",
        (job, newest, now(), status, error),
    )
    if cursor != "keep":
        conn.execute("UPDATE sync_state SET cursor=? WHERE job_key=?", (cursor, job))


def _add_bookmark(conn, tid: str, seq: int | None, origin: str, pending: bool = False) -> bool:
    """origin: backfill (first import) | incremental (daily sync) | folder (found via a folder).
    pending: written by a daily run that has not finished; such rows are not 'known' yet."""
    if not conn.execute("SELECT 1 FROM tweets WHERE tweet_id=?", (tid,)).fetchone():
        return False  # ignored locally
    cur = conn.execute(
        "INSERT OR IGNORE INTO bookmarks(tweet_id,seq,bookmarked_at,is_estimated,origin,pending) VALUES(?,?,?,1,?,?)",
        (tid, seq, now(), origin, int(pending)),
    )
    if cur.rowcount == 0 and seq is not None:
        conn.execute("UPDATE bookmarks SET seq=?, pending=? WHERE tweet_id=? AND seq IS NULL", (seq, int(pending), tid))
    return cur.rowcount > 0


def finish_payload(cli: XClient, conn, pid: int) -> int:
    """Second half of handling a paid response: look up missing authors / quoted posts, then
    store the posts and the bookmark rows the page planned. Used right after a request and,
    for responses left over from an interrupted run, by replay_pending(). Returns how many
    new bookmark rows were written."""
    r = conn.execute("SELECT * FROM pending_payloads WHERE id=?", (pid,)).fetchone()
    if not r:
        return 0
    j = json.loads(r["payload"])
    prog = json.loads(r["progress"] or "{}")
    resolve(cli, conn, j)
    added = 0
    with tx(conn):
        posts = ingest_payload(conn, j, r["source"], r["source_ref"])
        if prog.get("bookmarks") is not None:
            for tid, seq, pending in prog["bookmarks"]:
                added += _add_bookmark(conn, tid, seq, prog.get("origin", "incremental"),
                                       pending=pending and not prog.get("complete"))
            if prog.get("complete"):
                # this page ended a pass (known bookmark reached / no more pages): everything the
                # unfinished runs wrote is now covered, so it counts as known from here on
                conn.execute("UPDATE bookmarks SET pending=0 WHERE pending=1")
        elif prog.get("owned") is not None:
            kind = prog["kind"]
            for tid, seq, pending in prog["owned"]:
                conn.execute(
                    """INSERT INTO owned_items(kind,tweet_id,seq,origin,pending,seen_at) VALUES(?,?,?,'api',?,?)
                       ON CONFLICT(kind,tweet_id) DO NOTHING""",
                    (kind, tid, seq, int(bool(pending) and not prog.get("complete")), now()))
            if prog.get("complete"):
                conn.execute("UPDATE owned_items SET pending=0 WHERE kind=? AND pending=1", (kind,))
        elif r["bookmark_origin"]:
            for t in posts:
                added += _add_bookmark(conn, t["id"], None, r["bookmark_origin"])
        unstash(conn, pid)
    return added


def replay_pending(cli: XClient, conn) -> int:
    """Finish responses that were paid for but not stored last time (no new request for the
    posts themselves; their page progress was already saved with them)."""
    rows = conn.execute("SELECT id FROM pending_payloads ORDER BY id").fetchall()
    for r in rows:
        finish_payload(cli, conn, r["id"])
    if rows:
        log.info(kv("pending.replayed", payloads=len(rows)))
    return len(rows)


def bookmark_gap_days(conn) -> float:
    """Days since the last bookmark sync (1 before the first): how much a sync now has to read."""
    st = conn.execute("SELECT last_run_at FROM sync_state WHERE job_key='bookmarks'").fetchone()
    if st and st["last_run_at"]:
        last = datetime.fromisoformat(st["last_run_at"].replace("Z", "+00:00"))
        return max(0.1, (datetime.now(timezone.utc) - last).total_seconds() / 86400)
    return 1.0


def auto_page_size(conn, stop_after: int, days: float | None = None) -> int:
    """Expected new bookmarks since the last run (recent daily rate x days elapsed) plus the
    known ones we need to see before stopping. Every returned bookmark is billed with its
    media, so reading one right-sized page beats reading 20 + 40. `days`: for a run that is
    not now (the cost preview of an interval)."""
    from .impact import _new_bookmarks_per_day
    days = bookmark_gap_days(conn) if days is None else days
    expected = _new_bookmarks_per_day(conn) * days
    return max(5, min(100, math.ceil(expected * 1.15) + stop_after))


def pending_lookups(conn) -> dict:
    """Responses paid for in an interrupted run and not stored yet: the next paid run finishes
    them first (replay_pending), looking up the quoted posts and authors they still miss."""
    rows = conn.execute("SELECT payload FROM pending_payloads WHERE source<>'referenced'").fetchall()
    posts, users = set(), set()
    for r in rows:
        j = json.loads(r["payload"])
        data = j.get("data") or []
        for t in data if isinstance(data, list) else [data]:
            if conn.execute("SELECT 1 FROM ignored_tweets WHERE tweet_id=?", (t.get("id"),)).fetchone():
                continue
            if t.get("author_id"):
                users.add(t["author_id"])
            posts.update(x["id"] for x in t.get("referenced_tweets") or [] if x.get("type") in ("quoted", "retweeted"))
    users = {u for u in users if not conn.execute("SELECT 1 FROM users WHERE user_id=?", (u,)).fetchone()}
    posts = {i for i in posts if not conn.execute(
        "SELECT 1 FROM tweets WHERE tweet_id=? UNION SELECT 1 FROM ignored_tweets WHERE tweet_id=?", (i, i)).fetchone()}
    return {"payloads": len(rows), "posts": len(posts), "users": len(users)}


def _backfill_done(conn) -> bool:
    v = get_meta(conn, "bookmarks_backfill_done")
    if v is None:
        # databases from before this flag: a finished import has numbered bookmarks and no cursor
        st = conn.execute("SELECT cursor FROM sync_state WHERE job_key='bookmarks'").fetchone()
        has_seq = conn.execute("SELECT 1 FROM bookmarks WHERE seq IS NOT NULL LIMIT 1").fetchone()
        if has_seq and not (st and st["cursor"]):
            set_meta(conn, "bookmarks_backfill_done", 1)
            return True
        # remember it: clearing an expired cursor later must not make the import look finished
        set_meta(conn, "bookmarks_backfill_done", 0)
        return False
    return v == "1"


def _backfill_cursor(conn, raw: str | None) -> dict | None:
    """Saved first-import position. Older databases stored the bare cursor: those passes
    numbered every new bookmark below the stored ones."""
    if not raw:
        return None
    if raw.startswith("{"):
        s = json.loads(raw)
        return {"token": s["token"], "next_seq": s["next_seq"]}
    low = conn.execute("SELECT MIN(seq) FROM bookmarks WHERE origin='backfill'").fetchone()[0]
    return {"token": raw, "next_seq": (low - 1) if low is not None else SEQ_SPAN}


def sync_bookmarks(cli: XClient, conn, cfg) -> dict:
    """Newest-first paging. For every page, the response and the progress it makes (resume
    cursor, bookmark numbering, stop state) are saved in one transaction *before* the
    follow-up lookups, so nothing paid for is requested twice:

    * first import: resumes from its saved cursor;
    * daily sync: if a run was cut short (e.g. the daily budget ran out), the next run first
      continues that run from its saved cursor, then checks the newest page for new bookmarks.
      Bookmarks written by an unfinished run are 'pending' and never count as already known."""
    job = "bookmarks"
    bcfg = cfg["bookmarks"]
    uid = cli.me()
    backfill = not _backfill_done(conn)
    stop_after = bcfg["stop_after_known"]
    origin = "backfill" if backfill else "incremental"
    totals = {"pages": 0, "seen": 0, "new": 0}
    newest = None

    def run_pass(token, next_seq, streak, size, label):
        # First import: a bookmark not stored yet is numbered just below the stored one right
        # above it in X's list (or above everything at the top), so a pass that starts again at
        # the newest page -- even after an earlier re-read stopped part-way -- keeps X's order.
        nonlocal newest
        while True:
            params = {**TWEET_PARAMS, "max_results": size}
            if token:
                params["pagination_token"] = token
            j = paged_get(cli, f"/2/users/{uid}/bookmarks", params, token, kind="owned",
                          endpoint=f"bookmarks:{label}")
            totals["pages"] += 1
            nxt = (j.get("meta") or {}).get("next_token")
            plan, stop = [], False
            for t in j.get("data") or []:
                totals["seen"] += 1
                if conn.execute("SELECT 1 FROM ignored_tweets WHERE tweet_id=?", (t["id"],)).fetchone():
                    continue
                known = conn.execute("SELECT seq, pending FROM bookmarks WHERE tweet_id=?", (t["id"],)).fetchone()
                if not backfill and known is not None and known["pending"]:
                    # saved by an unfinished daily run: not a reason to stop; number below it
                    streak = 0
                    next_seq = min(next_seq, known["seq"] - 1)
                    continue
                if known is not None and known["seq"] is not None:
                    if backfill:
                        next_seq = known["seq"] - 1
                    streak += 1
                    if not backfill and streak >= stop_after:
                        stop = True
                        break
                else:
                    streak = 0
                    newest = newest or t["id"]
                    free_seq(conn, "bookmarks", next_seq)
                    plan.append([t["id"], next_seq, not backfill])
                    next_seq -= 1
            done = stop or not nxt
            saved_state = None if done else json.dumps({"token": nxt, "next_seq": next_seq, "streak": streak})

            def progress(c):
                if backfill:
                    _state(c, job, "running", cursor=saved_state)
                    if done:     # every page of the first import has been received (and stored)
                        set_meta(c, "bookmarks_backfill_done", 1)
                else:
                    set_meta(c, "bookmarks_inc_resume", saved_state)
            pid = stash(conn, j, "bookmark", progress={"origin": origin, "bookmarks": plan, "complete": done},
                        also=progress)
            totals["new"] += finish_payload(cli, conn, pid)
            if done:
                return
            token = nxt
            if not backfill:
                size = min(100, size * 2)

    try:
        if backfill:
            st = conn.execute("SELECT cursor FROM sync_state WHERE job_key=?", (job,)).fetchone()
            saved = _backfill_cursor(conn, st["cursor"] if st else None)
            resumed = bool(saved)
            first = bcfg["backfill_page_size"]
            if saved:
                try:
                    run_pass(saved["token"], saved["next_seq"], 0, first, "import")
                except CursorRejected:
                    # the saved cursor expired: read again from the newest page, once. Pages
                    # already received are billed again; stored bookmarks keep their order.
                    log.warning(kv("bookmarks.cursor_rejected", reread_from_first_page=True))
                    with tx(conn):
                        _state(conn, job, "running", cursor=None)
                    totals["reread"] = True
                    saved = None
            if not saved:
                top = conn.execute("SELECT COALESCE(MAX(seq),0) FROM bookmarks").fetchone()[0]
                run_pass(None, top + SEQ_SPAN, 0, first, "reread" if totals.get("reread") else "import")
        else:
            first = bcfg["first_page_size"] or auto_page_size(conn, stop_after)
            saved = get_meta(conn, "bookmarks_inc_resume")
            resumed = bool(saved)
            if saved:
                s = json.loads(saved)
                try:
                    run_pass(s["token"], s["next_seq"], s["streak"], 100, "resume")
                except CursorRejected:
                    log.warning(kv("bookmarks.resume_token_rejected"))
                    set_meta(conn, "bookmarks_inc_resume", None)
                    totals["reread"] = True
            top = conn.execute("SELECT COALESCE(MAX(seq),0) FROM bookmarks").fetchone()[0]
            run_pass(None, top + SEQ_SPAN, 0, first, "new")
        with tx(conn):
            if backfill:
                set_meta(conn, "bookmarks_backfill_done", 1)
            conn.execute("UPDATE bookmarks SET pending=0 WHERE pending=1")    # every pass completed
            set_meta(conn, "bookmarks_inc_resume", None)
            _state(conn, job, "ok", newest=newest, cursor=None)
        log.info(kv("bookmarks.sync", backfill=backfill, resumed=resumed, first_page=first, **totals))
        return {**totals, "backfill": backfill, "resumed": resumed, "first_page": first}
    except Exception as e:
        _state(conn, job, "error", str(e)[:500])
        raise


def _folder_ids(cli: XClient, uid: str, fid: str, known: set[str] | None = None) -> tuple[list[str], bool]:
    """Post ids of a folder, newest first, and whether the end of the list was reached. X gives
    20 per page whatever max_results says. With `known`, stop after a page that holds nothing
    new: everything below it was read by an earlier check (see sync_folders)."""
    ids, token, used = [], None, set()
    while True:
        params = {"max_results": 100}
        if token:
            params["pagination_token"] = token
        j = cli.get(f"/2/users/{uid}/bookmarks/folders/{fid}", params, kind="folder",
                    endpoint="bookmarks/folder_posts")
        page = [x["id"] for x in j.get("data") or []]
        ids += page
        token = (j.get("meta") or {}).get("next_token")
        if not token:
            return list(dict.fromkeys(ids)), True
        if known and page and known.issuperset(page):
            return list(dict.fromkeys(ids)), False
        if token in used:            # X repeats a page position: do not loop forever
            log.warning(kv("folders.repeated_token", folder_id=fid, pages=len(used)))
            return list(dict.fromkeys(ids)), False
        used.add(token)


def folder_missing(conn, fid: str) -> list[dict]:
    """Members of a folder whose content is not stored and would be asked from X (not deleted
    locally, not found unavailable within the last week). `retry`: X did not return it before."""
    return [dict(r) for r in conn.execute(
        """SELECT tf.tweet_id, tf.fetch_state, (u.tweet_id IS NOT NULL) AS retry
           FROM tweet_x_folders tf LEFT JOIN unavailable_tweets u USING(tweet_id)
           WHERE tf.folder_id=? AND (u.tweet_id IS NULL OR u.checked_at <= datetime('now', ?))
             AND NOT EXISTS (SELECT 1 FROM tweets t WHERE t.tweet_id=tf.tweet_id AND t.partial=0)
             AND NOT EXISTS (SELECT 1 FROM ignored_tweets i WHERE i.tweet_id=tf.tweet_id)
           ORDER BY tf.seen_at DESC, tf.position""", (fid, f"-{UNAVAILABLE_RETRY_DAYS} days"))]


def held_posts(conn, fid: str) -> list[str]:
    """Posts of a folder waiting for the user to accept what fetching them costs."""
    return [m["tweet_id"] for m in folder_missing(conn, fid) if m["fetch_state"] == "held"]


def set_fetch_state(conn, fid: str, ids: list[str], state: str) -> None:
    conn.executemany("UPDATE tweet_x_folders SET fetch_state=? WHERE folder_id=? AND tweet_id=?",
                     [(state, fid, i) for i in ids])


def set_folder_policy(conn, fid: str, policy: str, *, accept: bool = False) -> None:
    """accept: the user saw what the known posts of a skipped folder cost and agreed, so the next
    check fetches them without asking again."""
    with tx(conn):
        f = conn.execute("SELECT media_policy FROM x_folders WHERE folder_id=?", (fid,)).fetchone()
        if f and accept and f["media_policy"] == "skip" and policy != "skip":
            set_fetch_state(conn, fid, [m["tweet_id"] for m in folder_missing(conn, fid)], "approved")
        conn.execute("UPDATE x_folders SET media_policy=? WHERE folder_id=?", (policy, fid))


def fetch_held(cli: XClient, conn, fid: str, ids: list[str]) -> dict:
    """The user accepted the cost of these held posts (not of any held since). Marked first, so a run
    stopped by a budget gate is continued by the next folder check."""
    f = conn.execute("SELECT * FROM x_folders WHERE folder_id=?", (fid,)).fetchone()
    if not f or f["media_policy"] == "skip":
        raise ValueError("unknown or skipped folder")
    with tx(conn):
        accepted = set(ids)
        ids = [i for i in held_posts(conn, fid) if i in accepted]
        set_fetch_state(conn, fid, ids, "approved")
    return {"folder": f["name"], **hydrate(cli, conn, ids, "bookmark", as_bookmark=True)}


def hydrate(cli: XClient, conn, ids: list[str], source: str, *, as_bookmark: bool) -> dict:
    """Look up posts by id (100 per request), skipping ones already stored, ignored, or found
    unavailable (deleted/protected) within the last week."""
    missing = [
        i for i in dict.fromkeys(ids)
        if not conn.execute(
            """SELECT 1 FROM tweets WHERE tweet_id=? AND partial=0 UNION SELECT 1 FROM ignored_tweets WHERE tweet_id=?
               UNION SELECT 1 FROM unavailable_tweets WHERE tweet_id=? AND checked_at > datetime('now', ?)""",
            (i, i, i, f"-{UNAVAILABLE_RETRY_DAYS} days"),
        ).fetchone()
    ]
    got, errors, k = 0, 0, 0
    while k < len(missing):
        batch = missing[k:k + cli.batch_size("post")]
        k += len(batch)
        j = cli.get("/2/tweets", {**TWEET_PARAMS, "ids": ",".join(batch)}, kind="post",
                    endpoint="tweets/lookup")
        errs = [e for e in j.get("errors") or [] if (e.get("resource_id") or e.get("value")) in batch]
        errors += len(errs)
        pid = stash(conn, j, source, bookmark_origin="folder" if as_bookmark else None)
        resolve(cli, conn, j)
        with tx(conn):
            unstash(conn, pid)
            for e in errs:
                conn.execute(
                    """INSERT INTO unavailable_tweets(tweet_id,reason,checked_at) VALUES(?,?,datetime('now'))
                       ON CONFLICT(tweet_id) DO UPDATE SET reason=excluded.reason, checked_at=excluded.checked_at""",
                    (e.get("resource_id") or e.get("value"), (e.get("title") or e.get("detail") or "")[:200]))
            for t in ingest_payload(conn, j, source):
                got += 1
                conn.execute("DELETE FROM unavailable_tweets WHERE tweet_id=?", (t["id"],))
                if as_bookmark:
                    _add_bookmark(conn, t["id"], None, "folder")
    # already-stored posts that are bookmarked via a folder still need a bookmarks row
    if as_bookmark:
        with tx(conn):
            for i in ids:
                _add_bookmark(conn, i, None, "folder")
    return {"requested": len(missing), "fetched": got, "unavailable": errors}


def fetch_folder_list(cli: XClient, conn, cfg) -> list[dict]:
    """Read the account's bookmark folders from X (names and ids only) and mirror them locally.
    New folders get the default policy ("skip" unless changed), so nothing is downloaded."""
    uid = cli.me()
    folders, token = [], None
    while True:
        params = {"max_results": 100}
        if token:
            params["pagination_token"] = token
        j = cli.get(f"/2/users/{uid}/bookmarks/folders", params, kind="folder", endpoint="bookmarks/folders")
        folders += j.get("data") or []
        token = (j.get("meta") or {}).get("next_token")
        if not token:
            break
    default = cfg["folders"]["default_policy"]
    ts = now()
    with tx(conn):
        for f in folders:
            conn.execute(
                """INSERT INTO x_folders(folder_id,name,media_policy) VALUES(?,?,?)
                   ON CONFLICT(folder_id) DO UPDATE SET name=excluded.name, removed_at=NULL""",
                (f["id"], f["name"], default),
            )
        live = {f["id"] for f in folders}
        for row in conn.execute("SELECT folder_id FROM x_folders WHERE removed_at IS NULL").fetchall():
            if row["folder_id"] not in live:
                conn.execute("UPDATE x_folders SET removed_at=? WHERE folder_id=?", (ts, row["folder_id"]))
        _state(conn, "folders_list", "ok")
    log.info(kv("folders.list", count=len(folders)))
    return folders


def sync_folders(cli: XClient, conn, cfg, only: list[str] | None = None, do_hydrate: bool = True) -> dict:
    """Mirror X bookmark folders. Membership (ids only) is fetched for every selected folder
    so media policy can be decided; content is hydrated only for non-skip folders.

    Reading the lists is free, the posts are not. When a check finds more new posts than
    folders.confirm_above (all folders together), the folders that go over it are held until the
    user accepts the estimated cost. Folders that still fit are fetched, so a few new bookmarks
    never wait for a big one; one check pays for at most confirm_above new posts unasked."""
    job = "folders"
    allowance = int(cfg["folders"].get("confirm_above") or 100)
    uid = cli.me()
    fetch_folder_list(cli, conn, cfg)
    ts = now()
    report = {}
    rows = conn.execute("SELECT * FROM x_folders WHERE removed_at IS NULL ORDER BY name").fetchall()
    for f in rows:
        if only and f["name"] not in only:
            continue
        # The list is newest first. Once it has been read to its end, a page without anything new
        # means the rest is known too. Pasted members (position NULL) prove nothing about the
        # list around them. Members are never removed, also when they leave the folder on X.
        known, listed = set(), set()
        for m in conn.execute("SELECT tweet_id, position FROM tweet_x_folders WHERE folder_id=?", (f["folder_id"],)):
            known.add(m["tweet_id"])
            if m["position"] is not None:
                listed.add(m["tweet_id"])
        ids, at_end = _folder_ids(cli, uid, f["folder_id"], listed if f["listed_to_end"] else None)
        fresh = [i for i in ids if i not in known]
        with tx(conn):
            conn.executemany(
                """INSERT INTO tweet_x_folders(tweet_id,folder_id,position,seen_at) VALUES(?,?,?,?)
                   ON CONFLICT(tweet_id,folder_id) DO UPDATE SET position=excluded.position
                   WHERE tweet_x_folders.position IS NULL""",
                [(tid, f["folder_id"], pos, ts) for pos, tid in enumerate(ids)],
            )
            total = conn.execute("SELECT COUNT(*) FROM tweet_x_folders WHERE folder_id=?",
                                 (f["folder_id"],)).fetchone()[0]
            conn.execute("UPDATE x_folders SET item_count=?, last_synced_at=?, listed_to_end=MAX(listed_to_end,?) "
                         "WHERE folder_id=?", (total, ts, int(at_end), f["folder_id"]))
        r = {"policy": f["media_policy"], "returned": len(ids), "new": len(fresh),
             "known_total": total}
        if do_hydrate and f["media_policy"] != "skip":
            # every member we know of but have no content for: new ids, plus ids recorded while
            # this folder was set to "skip" (hydrate() skips stored/ignored/recently-unavailable)
            missing = folder_missing(conn, f["folder_id"])
            # Posts X refused before do not count: asking again is free unless one came back,
            # which is rare, and hundreds of dead posts would trip the limit every week
            undecided = [m["tweet_id"] for m in missing if m["fetch_state"] is None and not m["retry"]]
            if len(undecided) > allowance:
                with tx(conn):
                    set_fetch_state(conn, f["folder_id"], undecided, "held")
                log.warning(kv("folders.held", folder_id=f["folder_id"], posts=len(undecided), allowance=allowance))
            else:
                allowance -= len(undecided)
            waiting = {m["tweet_id"] for m in folder_missing(conn, f["folder_id"])
                       if m["fetch_state"] in ("held", "declined")}
            members = [r_[0] for r_ in conn.execute(
                "SELECT tweet_id FROM tweet_x_folders WHERE folder_id=? ORDER BY seen_at DESC, position",
                (f["folder_id"],)) if r_[0] not in waiting]
            r["held"] = len(held_posts(conn, f["folder_id"]))
            r.update(hydrate(cli, conn, members, "bookmark", as_bookmark=True))
        report[f["name"]] = r
    _state(conn, job, "ok")
    return report


def import_folder(cli: XClient, conn, fid: str, ids: list[str]) -> dict:
    """Add pasted posts to an X folder's known members, then fetch the ones not stored yet
    (for posts that are no longer in X's folder list). Members are written first, so
    if a budget gate stops the look-ups halfway, the next folder check fetches the rest."""
    f = conn.execute("SELECT * FROM x_folders WHERE folder_id=?", (fid,)).fetchone()
    if not f:
        raise ValueError("unknown folder")
    if f["media_policy"] == "skip":
        raise ValueError("这个文件夹设为「跳过」，先改成「下载」或「只存文字」再导入")
    ts = now()
    with tx(conn):
        before = conn.execute("SELECT COUNT(*) FROM tweet_x_folders WHERE folder_id=?", (fid,)).fetchone()[0]
        # position NULL: not seen in the folder listing itself 
        conn.executemany("""INSERT INTO tweet_x_folders(tweet_id,folder_id,position,seen_at,fetch_state)
                            VALUES(?,?,NULL,?,'approved')
                            ON CONFLICT(tweet_id,folder_id) DO UPDATE SET fetch_state='approved'""",
                         [(i, fid, ts) for i in ids])
        total = conn.execute("SELECT COUNT(*) FROM tweet_x_folders WHERE folder_id=?", (fid,)).fetchone()[0]
        conn.execute("UPDATE x_folders SET item_count=? WHERE folder_id=?", (total, fid))
    r = hydrate(cli, conn, ids, "bookmark", as_bookmark=True)
    out = {"folder": f["name"], "pasted": len(ids), "new_members": total - before, **r}
    log.info(kv("folders.import", folder_id=fid, **{k: v for k, v in out.items() if k != "folder"}))
    return out
