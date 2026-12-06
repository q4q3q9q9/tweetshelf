"""Your own likes and your own posts, read from your account through the API.

X keeps every account's likes private (since June 2024): only the authorized account's own
likes can be read. Both lists are read newest first. The first run reads everything X offers
(resumable); later runs stop after a few posts already stored. Posts imported from the X archive
count as stored, so after an archive import only new items are paid for."""
from __future__ import annotations

import json

from .db import get_meta, set_meta
from .ingest import stash
from .log import kv, log
from .xapi import TWEET_PARAMS, CursorRejected, XClient, paged_get

SEQ_SPAN = 100000
# kind -> (endpoint tail, pricing class, job / meta prefix)
KINDS = {"like": ("liked_tweets", "owned", "likes"), "mine": ("tweets", "mine", "mine")}


def sync_owned(cli: XClient, conn, cfg, kind: str) -> dict:
    from .setup import missing_scopes
    from .sync import finish_payload
    path, price, job = KINDS[kind]
    if kind == "like" and "like.read" in missing_scopes(cfg):
        raise RuntimeError("同步喜欢需要 like.read 权限：到「连接 X」页重新授权一次")
    uid = cli.me()
    stop_after = cfg["bookmarks"]["stop_after_known"]
    done_key, resume_key = f"{job}_backfill_done", f"{job}_resume"
    backfill = get_meta(conn, done_key) != "1"
    totals = {"pages": 0, "seen": 0, "new": 0}

    def run_pass(token, next_seq, streak, label, tail=True):
        # tail=False: a first read that starts at the newest page. Items above the first stored
        # one (e.g. from the archive) are newer: numbered above it; below it, under the stored.
        while True:
            params = {**TWEET_PARAMS, "max_results": 100}
            if kind == "mine":
                params["exclude"] = "retweets"
            if token:
                params["pagination_token"] = token
            j = paged_get(cli, f"/2/users/{uid}/{path}", params, token, kind=price, endpoint=f"{job}:{label}")
            totals["pages"] += 1
            nxt = (j.get("meta") or {}).get("next_token")
            plan, stop = [], False
            for t in j.get("data") or []:
                totals["seen"] += 1
                if conn.execute("SELECT 1 FROM ignored_tweets WHERE tweet_id=?", (t["id"],)).fetchone():
                    continue
                known = conn.execute("SELECT pending FROM owned_items WHERE kind=? AND tweet_id=?",
                                     (kind, t["id"])).fetchone()
                if known is not None:
                    if backfill and not tail:
                        tail = True
                        low = conn.execute("SELECT MIN(seq) FROM owned_items WHERE kind=? AND seq IS NOT NULL",
                                           (kind,)).fetchone()[0]
                        if low is not None:
                            next_seq = min(next_seq, low - 1)
                    if known["pending"]:          # written by an unfinished run: not a reason to stop
                        streak = 0
                    elif not backfill:
                        streak += 1
                        if streak >= stop_after:
                            stop = True
                            break
                    continue
                streak = 0
                plan.append([t["id"], next_seq, not backfill])
                next_seq -= 1
            done = stop or not nxt
            state = None if done else json.dumps({"token": nxt, "next_seq": next_seq, "streak": streak, "tail": tail})

            def progress(c, state=state, done=done):
                set_meta(c, resume_key, state)
                if done and backfill:
                    set_meta(c, done_key, 1)
            pid = stash(conn, j, kind, progress={"kind": kind, "owned": plan, "complete": done}, also=progress)
            finish_payload(cli, conn, pid)
            totals["new"] += len(plan)
            if done:
                return
            token = nxt

    saved = get_meta(conn, resume_key)
    resumed = bool(saved)
    if saved:
        s = json.loads(saved)
        try:
            run_pass(s["token"], s["next_seq"], s.get("streak", 0), "resume", tail=s.get("tail", True))
        except CursorRejected:
            # the saved cursor expired: this run reads again from the newest page (once); what
            # is stored keeps its order, pages already received are billed again
            log.warning(kv(f"{job}.resume_token_rejected", reread_from_first_page=True))
            set_meta(conn, resume_key, None)
            totals["reread"] = True
            saved = None
    if backfill and not saved:
        top = conn.execute("SELECT COALESCE(MAX(seq),0) FROM owned_items WHERE kind=?", (kind,)).fetchone()[0]
        run_pass(None, top + SEQ_SPAN, 0, "reread" if totals.get("reread") else "import", tail=False)
    elif not backfill:
        top = conn.execute("SELECT COALESCE(MAX(seq),0) FROM owned_items WHERE kind=?", (kind,)).fetchone()[0]
        run_pass(None, top + SEQ_SPAN, 0, "new")
    conn.execute("UPDATE owned_items SET pending=0 WHERE kind=? AND pending=1", (kind,))
    log.info(kv(f"{job}.sync", backfill=backfill, resumed=resumed, **totals))
    return {**totals, "backfill": backfill, "resumed": resumed}


def fill_partial(cli: XClient, conn, limit: int | None = None) -> dict:
    """Look up liked posts imported from the archive as text only (author, media, full data)."""
    from .sync import hydrate
    ids = [r[0] for r in conn.execute(
        """SELECT o.tweet_id FROM owned_items o JOIN tweets t USING(tweet_id)
           WHERE o.kind='like' AND t.partial=1 ORDER BY o.seq DESC""" + (f" LIMIT {int(limit)}" if limit else ""))]
    r = hydrate(cli, conn, ids, "like", as_bookmark=False)
    log.info(kv("likes.fill", **r))
    return r
