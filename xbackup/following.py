"""Following list: fetch who the user follows, so accounts can be picked for archiving."""
from __future__ import annotations

from .db import get_meta, now, set_meta, tx
from .ingest import suspicious_change, upsert_user, user_row
from .log import kv, log
from .xapi import USER_FIELDS, XApiError, XClient


def sync_following(cli: XClient, conn) -> dict:
    """GET /2/users/:id/following, all pages. Replaces the stored list. Profiles are updated
    like any observed change (the old version is kept in the history, so it can be restored);
    a profile that looks wiped is left as it is until the user refreshes and confirms it."""
    uid = cli.me()
    ids, pages, held = [], 0, 0
    ts = now()
    token = get_meta(conn, "following_cursor")      # an earlier attempt stopped part-way
    restarted = False
    if not token:
        conn.execute("DELETE FROM following_staging")
    while token != "ALL_RECEIVED":                  # every page already in staging: just publish
        params = {"max_results": 1000, "user.fields": USER_FIELDS}
        if token:
            params["pagination_token"] = token
        try:
            j = cli.get(f"/2/users/{uid}/following", params, kind="following", endpoint="users/following")
        except XApiError as e:
            if e.status != 400 or not token or restarted:
                raise            # not a stale saved position: retrying from page 1 would loop
            # X no longer accepts the saved page position: start the staging list over (the
            # visible list from the last complete sync stays as it is)
            log.warning(kv("following.cursor_rejected"))
            with tx(conn):
                conn.execute("DELETE FROM following_staging")
                set_meta(conn, "following_cursor", None)
            token, restarted = None, True
            continue
        pages += 1
        with tx(conn):                       # commit every page: a page is paid for once
            for u in j.get("data") or []:
                old = conn.execute("SELECT * FROM users WHERE user_id=?", (u["id"],)).fetchone()
                if old is not None and suspicious_change(dict(old), user_row(u)):
                    held += 1
                else:
                    upsert_user(conn, u)
                ids.append(u["id"])
                conn.execute("INSERT OR IGNORE INTO following_staging(user_id) VALUES(?)", (u["id"],))
            token = (j.get("meta") or {}).get("next_token") or "ALL_RECEIVED"
            set_meta(conn, "following_cursor", token)     # saved with the page it follows
    with tx(conn):     # complete list received: replace the visible list in one step
        conn.execute("DELETE FROM following")
        conn.execute("INSERT INTO following(user_id,synced_at) SELECT user_id, ? FROM following_staging", (ts,))
        conn.execute("DELETE FROM following_staging")
        set_meta(conn, "following_cursor", None)
        set_meta(conn, "following_synced_at", ts)
    n = conn.execute("SELECT COUNT(*) FROM following").fetchone()[0]
    log.info(kv("following.sync", users=n, pages=pages, profiles_held=held))
    return {"following": n, "pages": pages, "profiles_held": held}
