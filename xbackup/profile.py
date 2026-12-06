"""Manual profile refresh with snapshot / undo / restore."""
from __future__ import annotations

import json

from .db import now, tx
from .ingest import suspicious_change, upsert_user, user_row
from .log import kv, log
from .media import fetch_avatar, make_http
from .xapi import USER_FIELDS, XClient

SHOWN = ("username", "display_name", "bio", "url", "location", "profile_image_url", "status")
RESTORABLE = ("username", "display_name", "bio", "url", "location", "profile_image_url", "avatar_path",
              "followers_count", "following_count", "tweet_count", "protected", "status")
PENDING: dict[str, dict] = {}    # user_id -> API object awaiting confirmation


def _snapshot(conn, uid: str, reason: str) -> int:
    row = conn.execute("SELECT * FROM users WHERE user_id=?", (uid,)).fetchone()
    snap = {k: row[k] for k in row.keys() if k != "raw_json"}
    return conn.execute(
        "INSERT INTO user_profile_history(user_id,snapshot,reason,captured_at) VALUES(?,?,?,?)",
        (uid, json.dumps(snap, ensure_ascii=False), reason, now())).lastrowid


def _diff(old: dict, new: dict) -> list[str]:
    return [k for k in SHOWN if (old.get(k) or "") != (new.get(k) or "")]


def refresh(cfg, conn, cli: XClient, uid: str) -> dict:
    old = dict(conn.execute("SELECT * FROM users WHERE user_id=?", (uid,)).fetchone())
    j = cli.get(f"/2/users/{uid}", {"user.fields": USER_FIELDS}, kind="user", endpoint="users/refresh")
    if not j.get("data"):
        err = (j.get("errors") or [{}])[0]
        detail = (err.get("detail") or "").lower()
        status = "suspended" if "suspend" in detail else "not_found"
        with tx(conn):
            hid = _snapshot(conn, uid, "before_refresh")
            conn.execute("UPDATE users SET status=?, profile_fetched_at=?, updated_at=? WHERE user_id=?",
                         (status, now(), now(), uid))
        log.info(kv("profile.refresh", user_id=uid, result=status))
        return {"result": status, "changed": ["status"] if old["status"] != status else [], "undo_id": hid}
    new = user_row(j["data"])
    new["status"] = "active"
    changed = _diff(old, new)
    warn = suspicious_change(old, new)
    if warn:
        PENDING[uid] = j["data"]
        log.info(kv("profile.refresh", user_id=uid, result="needs_confirm", reasons=warn))
        return {"result": "needs_confirm", "reasons": warn, "changed": changed,
                "preview": {k: new.get(k) for k in SHOWN}}
    return _apply(cfg, conn, uid, j["data"], changed)


def confirm(cfg, conn, uid: str) -> dict:
    data = PENDING.pop(uid, None)
    if not data:
        return {"result": "nothing_pending"}
    old = dict(conn.execute("SELECT * FROM users WHERE user_id=?", (uid,)).fetchone())
    new = user_row(data)
    new["status"] = "active"
    return _apply(cfg, conn, uid, data, _diff(old, new))


def _apply(cfg, conn, uid: str, data: dict, changed: list[str]) -> dict:
    with tx(conn):
        hid = _snapshot(conn, uid, "before_refresh")
        upsert_user(conn, data, record_history=False)   # also sets status back to active
    row = conn.execute("SELECT user_id, profile_image_url, avatar_path FROM users WHERE user_id=?",
                       (uid,)).fetchone()
    if row["profile_image_url"]:
        with make_http(cfg) as http:
            fetch_avatar(http, cfg.media_dir, conn, row)
    log.info(kv("profile.refresh", user_id=uid, result="updated", changed=changed))
    return {"result": "updated", "changed": changed, "undo_id": hid}


def restore(conn, uid: str, history_id: int) -> dict:
    h = conn.execute("SELECT * FROM user_profile_history WHERE id=? AND user_id=?",
                     (history_id, uid)).fetchone()
    if not h:
        return {"result": "not_found"}
    snap = json.loads(h["snapshot"])
    with tx(conn):
        _snapshot(conn, uid, "before_restore")
        sets = ", ".join(f"{k}=?" for k in RESTORABLE if k in snap)
        vals = [snap[k] for k in RESTORABLE if k in snap]
        conn.execute(f"UPDATE users SET {sets}, updated_at=? WHERE user_id=?", (*vals, now(), uid))
    log.info(kv("profile.restore", user_id=uid, history_id=history_id))
    return {"result": "restored"}


def history(conn, uid: str) -> list[dict]:
    out = []
    for h in conn.execute("SELECT * FROM user_profile_history WHERE user_id=? ORDER BY id DESC", (uid,)):
        s = json.loads(h["snapshot"])
        out.append({"id": h["id"], "reason": h["reason"], "captured_at": h["captured_at"],
                    **{k: s.get(k) for k in ("username", "display_name", "bio", "status", "avatar_path")}})
    return out
