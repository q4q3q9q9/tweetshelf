"""Web-editable settings. Stored in the `settings` table and overlaid on config.yaml, so
everyday knobs never require editing files. config.yaml stays the place for paths/secrets."""
from __future__ import annotations

import json
import re

from .config import _merge

POLICY = ("download", "text_only", "skip")
BACKFILL = ("now", "count", "months", "all", "all-max")


def _num(lo=None, hi=None, cast=float):
    def v(x):
        x = cast(x)
        if lo is not None and x < lo or hi is not None and x > hi:
            raise ValueError(f"must be between {lo} and {hi}")
        return x
    return v


def _bool(x):
    if isinstance(x, bool):
        return x
    return str(x).lower() in ("1", "true", "yes", "on")


def _choice(options):
    def v(x):
        if x not in options:
            raise ValueError(f"must be one of {options}")
        return x
    return v


def _url(x):
    x = str(x).strip()
    if not re.fullmatch(r"https?://[^\s]+", x):
        raise ValueError("must start with http:// or https://")
    return x


def _hhmm(x):
    if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", str(x)):
        raise ValueError("use HH:MM")
    return str(x)


EDITABLE = {
    "schedule.enabled": _bool,
    "schedule.daily_time": _hhmm,
    "budget.total_usd": _num(0, 10000),
    "budget.min_balance_usd": _num(0, 10000),
    "budget.daily_usd": _num(0, 1000),
    "folders.check_every_days": _num(1, 60, int),   # whole days: folders are checked by the daily run
    "folders.enabled": _bool,
    "bookmarks.every_days": _num(1, 60, int),
    "watch.enabled": _bool,
    "watch.every_days": _num(1, 60, int),
    "likes.every_days": _num(1, 60, int),
    "mine.every_days": _num(1, 60, int),
    "folders.confirm_above": _num(1, 100000, int),
    "folders.unfiled_policy": _choice(POLICY),
    "folders.default_policy": _choice(POLICY),
    "bookmarks.enabled": _bool,
    "likes.enabled": _bool,
    "likes.media_policy": _choice(POLICY),
    "mine.enabled": _bool,
    "prices.mine_read": _num(0, 1),
    "bookmarks.first_page_size": _num(0, 100, int),   # 0 = auto
    "bookmarks.stop_after_known": _num(1, 50, int),
    "media.max_video_mb": _num(0, 10000, int),
    "watch.default_backfill": _choice(BACKFILL),
    "watch.default_value": _num(1, 3200, int),
    "watch.default_retweets": _bool,
    "watch.default_replies": _bool,
    "auth.redirect_uri": _url,
    "prices.owned_read": _num(0, 1),
    "prices.post_read": _num(0, 1),
    "prices.user_read": _num(0, 1),
    "prices.media_read": _num(0, 1),
    "prices.following_read": _num(0, 1),
    "prices.folder_read": _num(0, 1),
}


def _nest(flat: dict) -> dict:
    out: dict = {}
    for k, v in flat.items():
        cur = out
        *head, last = k.split(".")
        for h in head:
            cur = cur.setdefault(h, {})
        cur[last] = v
    return out


def overrides(conn) -> dict:
    return {r["key"]: json.loads(r["value"]) for r in conn.execute("SELECT key, value FROM settings")}


def apply(cfg, conn) -> None:
    """Rebuild cfg.raw = config.yaml values + web overrides."""
    cfg.raw = _merge(cfg.base, _nest(overrides(conn)))


def save(conn, updates: dict) -> dict:
    errors = {}
    clean = {}
    for k, v in updates.items():
        if k not in EDITABLE:
            errors[k] = "not editable"
            continue
        try:
            clean[k] = EDITABLE[k](v)
        except (ValueError, TypeError) as e:
            errors[k] = str(e)
    if errors:
        return {"errors": errors}
    for k, v in clean.items():
        conn.execute("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                     (k, json.dumps(v)))
    return {"saved": clean}


def current(cfg) -> dict:
    """Flat view of every editable key with its effective value."""
    out = {}
    for k in EDITABLE:
        cur = cfg.raw
        for part in k.split("."):
            cur = (cur or {}).get(part) if isinstance(cur, dict) else None
        out[k] = cur
    return out
