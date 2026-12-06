"""Save individual posts by link ("单独保存")."""
from __future__ import annotations

import json
import re

from .db import now, tx
from .ingest import ingest_payload, resolve, stash, unstash
from .log import kv, log
from .xapi import TWEET_PARAMS, XClient

ID_RE = re.compile(r"(?:(?:x|twitter)\.com/[^/\s]+/status(?:es)?/|^)(\d{5,20})\b")


def parse_ids(text: str) -> list[str]:
    """Post ids from pasted links / ids, one per line or separated by spaces."""
    ids = []
    for tok in re.split(r"[\s,]+", text.strip()):
        m = ID_RE.search(tok)
        if m and m.group(1) not in ids:
            ids.append(m.group(1))
    return ids


def save_posts(cli: XClient, conn, ids: list[str], before_paid=None) -> dict:
    """Already-stored posts are just tagged as saved (free); the rest are looked up in one
    request per 100. Locally deleted posts are restored because the user asked explicitly."""
    ts = now()
    # a previous attempt may have paid for some of these and stashed them (e.g. its author
    # lookup failed): finish those first instead of asking X again
    from .sync import finish_payload
    wanted = set(ids)
    stashed, in_stash = [], set()
    for r in conn.execute("SELECT id, payload FROM pending_payloads").fetchall():
        hit = wanted & {str(t.get("id")) for t in (json.loads(r["payload"]).get("data") or [])
                        if isinstance(t, dict)}
        if hit:
            stashed.append(r["id"])
            in_stash |= hit
    if stashed:
        if before_paid:
            before_paid()        # finishing may need paid author / quoted-post lookups
        for pid in stashed:
            finish_payload(cli, conn, pid)
        log.info(kv("manual.finished_stashed", payloads=len(stashed)))
    have, missing = [], []
    for i in ids:
        (have if conn.execute("SELECT 1 FROM tweets WHERE tweet_id=?", (i,)).fetchone() else missing).append(i)
    with tx(conn):
        for i in have:
            conn.execute("INSERT OR IGNORE INTO tweet_sources(tweet_id,source,first_seen_at) VALUES(?,?,?)",
                         (i, "manual", ts))
        for i in missing:
            conn.execute("DELETE FROM ignored_tweets WHERE tweet_id=?", (i,))
    fetched, unavailable = [], []
    if missing and before_paid:
        before_paid()          # balance / budget check, only when X must be asked
    k = 0
    while k < len(missing):
        batch = missing[k:k + cli.batch_size("post")]
        k += len(batch)
        j = cli.get("/2/tweets", {**TWEET_PARAMS, "ids": ",".join(batch)}, kind="post", endpoint="tweets/manual")
        pid = stash(conn, j, "manual")
        resolve(cli, conn, j)
        with tx(conn):
            unstash(conn, pid)
            fetched += [t["id"] for t in ingest_payload(conn, j, "manual")]
        unavailable += [{"id": e.get("resource_id") or e.get("value"), "reason": e.get("title") or e.get("detail")}
                        for e in j.get("errors") or [] if (e.get("resource_id") or e.get("value")) in batch]
    recovered = [i for i in have if i in in_stash]     # stored just now from an earlier paid response
    log.info(kv("manual.save", requested=len(ids), already=len(have), recovered=len(recovered),
                fetched=len(fetched), unavailable=len(unavailable)))
    return {"already": have, "recovered": recovered, "fetched": fetched, "unavailable": unavailable}
