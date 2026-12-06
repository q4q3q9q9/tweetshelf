"""Turn X API v2 payloads (data + includes) into rows."""
from __future__ import annotations

import json
import re

from .db import now

PROFILE_FIELDS = ("username", "display_name", "bio", "url", "location", "profile_image_url")
_X_ENTITY = re.compile(r"&(amp|lt|gt);")
_X_CHARS = {"amp": "&", "lt": "<", "gt": ">"}


def unescape_x(text: str) -> str:
    """X sends post text with & < > as &amp; &lt; &gt;. Decode exactly those three in one pass
    (html.unescape would also turn e.g. '&para' inside an expanded URL into a symbol)."""
    return _X_ENTITY.sub(lambda m: _X_CHARS[m.group(1)], text)


def suspicious_change(old: dict, new: dict) -> list[str]:
    """Signs a fetched profile is wiped/garbage: keep the stored one unless the user confirms."""
    why = []
    if (old.get("bio") or "").strip() and not (new.get("bio") or "").strip():
        why.append("简介被清空")
    if (old.get("display_name") or "").strip() and not (new.get("display_name") or "").strip():
        why.append("昵称被清空")
    if old.get("profile_image_url") and "default_profile" in (new.get("profile_image_url") or ""):
        why.append("头像变成默认头像")
    return why


def _expand_text(t: dict) -> str:
    # decode first: expanded URLs below come from entities and are not HTML-escaped
    text = unescape_x((t.get("note_tweet") or {}).get("text") or t.get("text") or "")
    ents = (t.get("note_tweet") or {}).get("entities") or t.get("entities") or {}
    for u in ents.get("urls", []) or []:
        short = u.get("url")
        if not short:
            continue
        if u.get("media_key"):           # trailing pic.x.com link for attached media
            text = text.replace(short, "")
        elif u.get("expanded_url"):
            text = text.replace(short, u["expanded_url"])
    return text.strip()


def user_row(u: dict) -> dict:
    pm = u.get("public_metrics") or {}
    url = u.get("url")
    for e in ((u.get("entities") or {}).get("url") or {}).get("urls", []) or []:
        if e.get("url") == url and e.get("expanded_url"):
            url = e["expanded_url"]
    bio = u.get("description") or ""
    for e in ((u.get("entities") or {}).get("description") or {}).get("urls", []) or []:
        if e.get("url") and e.get("expanded_url"):
            bio = bio.replace(e["url"], e["expanded_url"])
    img = u.get("profile_image_url")
    if img:
        img = img.replace("_normal.", "_400x400.")
    return {
        "user_id": u["id"],
        "username": u.get("username", ""),
        "display_name": u.get("name"),
        "bio": bio,
        "url": url,
        "location": u.get("location"),
        "profile_image_url": img,
        "followers_count": pm.get("followers_count"),
        "following_count": pm.get("following_count"),
        "tweet_count": pm.get("tweet_count"),
        "account_created_at": u.get("created_at"),
        "protected": int(bool(u.get("protected"))),
        "raw_json": json.dumps(u, ensure_ascii=False),
    }


def upsert_user(conn, u: dict, *, record_history: bool = True) -> None:
    """Insert or update a user from an API object. Records a history snapshot when the
    visible profile changed (so passive updates are reversible too)."""
    row = user_row(u)
    ts = now()
    old = conn.execute("SELECT * FROM users WHERE user_id=?", (row["user_id"],)).fetchone()
    if old is None:
        conn.execute(
            """INSERT INTO users(user_id,username,display_name,bio,url,location,profile_image_url,
               followers_count,following_count,tweet_count,account_created_at,protected,status,
               raw_json,profile_fetched_at,first_seen_at,updated_at)
               VALUES(:user_id,:username,:display_name,:bio,:url,:location,:profile_image_url,
               :followers_count,:following_count,:tweet_count,:account_created_at,:protected,'active',
               :raw_json,:ts,:ts,:ts)""",
            {**row, "ts": ts},
        )
        return
    changed = any((old[k] or "") != (row[k] or "") for k in PROFILE_FIELDS)
    if changed and record_history:
        conn.execute(
            "INSERT INTO user_profile_history(user_id,snapshot,reason,captured_at) VALUES(?,?,?,?)",
            (row["user_id"], json.dumps(dict(old), ensure_ascii=False), "observed_change", ts),
        )
    conn.execute(
        """UPDATE users SET username=:username,display_name=:display_name,bio=:bio,url=:url,
           location=:location,profile_image_url=:profile_image_url,followers_count=:followers_count,
           following_count=:following_count,tweet_count=:tweet_count,
           account_created_at=COALESCE(:account_created_at,account_created_at),protected=:protected,
           status='active',raw_json=:raw_json,profile_fetched_at=:ts,updated_at=:ts
           WHERE user_id=:user_id""",
        {**row, "ts": ts},
    )


def _best_video(m: dict) -> str | None:
    mp4 = [v for v in m.get("variants") or [] if v.get("content_type") == "video/mp4"]
    if not mp4:
        return None
    return max(mp4, key=lambda v: v.get("bit_rate") or 0)["url"]


def upsert_media(conn, m: dict) -> None:
    typ = m.get("type")
    if typ == "photo":
        url = m.get("url")
        remote = f"{url}?name=orig" if url else None
        status = "pending" if url else "unsupported"
    else:
        remote = _best_video(m)
        status = "pending" if remote else "unsupported"
    conn.execute(
        """INSERT INTO media(media_key,type,remote_url,preview_url,width,height,duration_ms,alt_text,
           download_status) VALUES(?,?,?,?,?,?,?,?,?)
           ON CONFLICT(media_key) DO UPDATE SET
             remote_url=COALESCE(excluded.remote_url,media.remote_url),
             preview_url=COALESCE(excluded.preview_url,media.preview_url),
             width=excluded.width,height=excluded.height,duration_ms=excluded.duration_ms,
             alt_text=excluded.alt_text""",
        (m["media_key"], typ, remote, m.get("preview_image_url"), m.get("width"), m.get("height"),
         m.get("duration_ms"), m.get("alt_text"), status),
    )


def upsert_tweet(conn, t: dict, source: str, source_ref: str | None = None) -> bool:
    """Returns True if the tweet was new."""
    tid = t["id"]
    if conn.execute("SELECT 1 FROM ignored_tweets WHERE tweet_id=?", (tid,)).fetchone():
        return False
    refs = {r["type"]: r["id"] for r in t.get("referenced_tweets") or []}
    ts = now()
    row = conn.execute("SELECT partial FROM tweets WHERE tweet_id=?", (tid,)).fetchone()
    existed = row is not None
    if existed and row["partial"]:
        # placeholder from the X archive (text only): replace it with the full post
        conn.execute(
            """UPDATE tweets SET author_id=?, text=?, lang=?, created_at=?, conversation_id=?, reply_to_id=?,
               quoted_id=?, retweeted_id=?, possibly_sensitive=?, metrics_json=?, raw_json=?, partial=0
               WHERE tweet_id=?""",
            (t["author_id"], _expand_text(t), t.get("lang"), t["created_at"], t.get("conversation_id"),
             refs.get("replied_to"), refs.get("quoted"), refs.get("retweeted"), int(bool(t.get("possibly_sensitive"))),
             json.dumps(t.get("public_metrics")), json.dumps(t, ensure_ascii=False), tid))
    elif existed:
        conn.execute(
            "UPDATE tweets SET metrics_json=?, raw_json=? WHERE tweet_id=?",
            (json.dumps(t.get("public_metrics")), json.dumps(t, ensure_ascii=False), tid),
        )
    else:
        conn.execute(
            """INSERT INTO tweets(tweet_id,author_id,text,lang,created_at,conversation_id,reply_to_id,
               quoted_id,retweeted_id,possibly_sensitive,metrics_json,raw_json,first_seen_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (tid, t["author_id"], _expand_text(t), t.get("lang"), t["created_at"],
             t.get("conversation_id"), refs.get("replied_to"), refs.get("quoted"),
             refs.get("retweeted"), int(bool(t.get("possibly_sensitive"))),
             json.dumps(t.get("public_metrics")), json.dumps(t, ensure_ascii=False), ts),
        )
    for pos, mk in enumerate((t.get("attachments") or {}).get("media_keys") or []):
        if conn.execute("SELECT 1 FROM media WHERE media_key=?", (mk,)).fetchone():
            conn.execute(
                "INSERT OR IGNORE INTO tweet_media(tweet_id,media_key,position) VALUES(?,?,?)",
                (tid, mk, pos),
            )
    conn.execute(
        "INSERT OR IGNORE INTO tweet_sources(tweet_id,source,source_ref,first_seen_at) VALUES(?,?,?,?)",
        (tid, source, source_ref, ts),
    )
    return not existed


def _placeholder_user(conn, uid: str, status: str, raw: dict) -> None:
    ts = now()
    conn.execute(
        """INSERT INTO users(user_id,username,status,raw_json,first_seen_at,updated_at)
           VALUES(?,?,?,?,?,?) ON CONFLICT(user_id) DO UPDATE SET status=excluded.status""",
        (uid, uid, status, json.dumps(raw, ensure_ascii=False), ts, ts),
    )


def fetch_users(cli, conn, ids) -> int:
    """Look up only users we don't have yet (100 per request). Returns number requested."""
    from .db import tx
    from .xapi import USER_FIELDS
    missing = [i for i in dict.fromkeys(ids) if i and not conn.execute(
        "SELECT 1 FROM users WHERE user_id=?", (i,)).fetchone()]
    k = 0
    while k < len(missing):
        batch = missing[k:k + (cli.batch_size("user") if hasattr(cli, "batch_size") else 100)]
        k += len(batch)
        j = cli.get("/2/users", {"ids": ",".join(batch), "user.fields": USER_FIELDS},
                    kind="user", endpoint="users/lookup")
        with tx(conn):
            for u in j.get("data") or []:
                upsert_user(conn, u)
            for e in j.get("errors") or []:
                uid = e.get("resource_id") or e.get("value")
                if uid:
                    detail = (e.get("detail") or "").lower()
                    _placeholder_user(conn, uid, "suspended" if "suspend" in detail else "not_found", e)
    return len(missing)


def stash(conn, j: dict, source: str, source_ref: str | None = None, bookmark_origin: str | None = None,
          progress: dict | None = None, also=None) -> int:
    """Store a paid response before anything else can fail (own transaction). `also(conn)`
    runs in the same transaction: callers save their paging progress there, so progress and
    the page it describes are always committed together."""
    from .db import tx
    with tx(conn):
        pid = conn.execute(
            "INSERT INTO pending_payloads(source,source_ref,bookmark_origin,payload,progress,created_at) VALUES(?,?,?,?,?,?)",
            (source, source_ref, bookmark_origin, json.dumps(j, ensure_ascii=False),
             json.dumps(progress) if progress is not None else None, now())).lastrowid
        if also:
            also(conn)
        return pid


def unstash(conn, pid: int) -> None:
    """Call inside the transaction that ingested the payload."""
    conn.execute("DELETE FROM pending_payloads WHERE id=?", (pid,))


def resolve(cli, conn, j: dict, depth: int = 1) -> None:
    """Before ingesting a payload: fetch missing authors, and (depth>0) missing quoted /
    retweeted posts. Already-stored objects cost nothing. Must run outside a transaction."""
    from .db import tx
    from .xapi import TWEET_PARAMS
    data = j.get("data") or []
    data = data if isinstance(data, list) else [data]
    # posts deleted locally are never stored again: do not pay for their authors / quotes
    data = [t for t in data if not conn.execute("SELECT 1 FROM ignored_tweets WHERE tweet_id=?",
                                                (t.get("id"),)).fetchone()]
    fetch_users(cli, conn, [t.get("author_id") for t in data])
    if depth <= 0:
        return
    refs = [r["id"] for t in data for r in t.get("referenced_tweets") or []
            if r.get("type") in ("quoted", "retweeted")]
    missing = [i for i in dict.fromkeys(refs) if not conn.execute(
        "SELECT 1 FROM tweets WHERE tweet_id=? UNION SELECT 1 FROM ignored_tweets WHERE tweet_id=?",
        (i, i)).fetchone()]
    # a lookup paid for in an interrupted run (stashed, not stored yet): finish that one
    # instead of asking X again
    for r in (conn.execute("SELECT id, payload FROM pending_payloads WHERE source='referenced' ORDER BY id").fetchall()
              if missing else []):
        sub = json.loads(r["payload"])
        sd = sub.get("data") or []
        got = {t.get("id") for t in (sd if isinstance(sd, list) else [sd])}
        got |= {e.get("resource_id") or e.get("value") for e in sub.get("errors") or []}
        if not got & set(missing):
            continue
        resolve(cli, conn, sub, depth - 1)
        with tx(conn):
            if conn.execute("SELECT 1 FROM pending_payloads WHERE id=?", (r["id"],)).fetchone():
                ingest_payload(conn, sub, "referenced")
                unstash(conn, r["id"])
        missing = [i for i in missing if i not in got]
    k = 0
    while k < len(missing):
        chunk = missing[k:k + (cli.batch_size("post") if hasattr(cli, "batch_size") else 100)]
        k += len(chunk)
        sub = cli.get("/2/tweets", {**TWEET_PARAMS, "ids": ",".join(chunk)},
                      kind="post", endpoint="tweets/lookup_referenced")
        pid = stash(conn, sub, "referenced")
        resolve(cli, conn, sub, depth - 1)
        with tx(conn):
            ingest_payload(conn, sub, "referenced")
            unstash(conn, pid)


def ingest_payload(conn, j: dict, source: str, source_ref: str | None = None) -> list[dict]:
    """Ingest users, media, referenced tweets and primary tweets. Returns primary tweet dicts
    with an added '_new' flag."""
    inc = j.get("includes") or {}
    for u in inc.get("users", []):
        upsert_user(conn, u)
    for m in inc.get("media", []):
        upsert_media(conn, m)
    for rt in inc.get("tweets", []):
        if conn.execute("SELECT 1 FROM users WHERE user_id=?", (rt.get("author_id"),)).fetchone():
            upsert_tweet(conn, rt, "referenced")
    out = []
    data = j.get("data") or []
    for t in data if isinstance(data, list) else [data]:
        t = dict(t)
        if not conn.execute("SELECT 1 FROM users WHERE user_id=?", (t.get("author_id"),)).fetchone():
            continue  # author lookup failed; skip rather than violate FK

        t["_new"] = upsert_tweet(conn, t, source, source_ref)
        out.append(t)
    return out
