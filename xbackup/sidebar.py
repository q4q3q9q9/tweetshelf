"""Sidebar layout: which entries show, in what order, with which icon. Stored in the database
(not the browser), so every device shows the same sidebar."""
from __future__ import annotations

import json

from .db import get_meta, set_meta

# id -> (group, default icon, label). Groups keep their own order; sections are whole blocks.
ITEMS = {
    "all": ("main", "◫", "全部"), "bookmarks": ("main", "★", "书签"), "users": ("main", "☺", "推主"),
    "manual": ("main", "⊕", "单独保存"), "likes": ("main", "♥", "喜欢"), "mine": ("main", "✎", "我的推文"),
    "folders": ("section", "", "X 书签文件夹"), "tags": ("section", "", "本地标签"),
    "setup": ("manage", "⚙", "连接 X"), "tasks": ("manage", "⟳", "抓取任务"),
    "follow": ("manage", "☷", "关注列表"), "costs": ("manage", "$", "费用与日志"),
}
REQUIRED = {"setup", "tasks"}         # without these the app cannot be set up or repaired
MAX_ICON = 2                          # characters (an emoji counts as one)


def default() -> list[dict]:
    return [{"id": k, "hidden": False, "icon": None} for k in ITEMS]


def normalize(items) -> list[dict]:
    """Keep known ids once, in the given order; add missing ones (new features) at the end of
    their group; never hide the required entries; icons: at most MAX_ICON characters."""
    out, seen = [], set()
    for it in items if isinstance(items, list) else []:
        if not isinstance(it, dict) or it.get("id") not in ITEMS or it["id"] in seen:
            continue
        seen.add(it["id"])
        icon = it.get("icon")
        icon = "".join(list(str(icon).strip())[:MAX_ICON]) or None if icon else None
        if ITEMS[it["id"]][0] == "section":
            icon = None
        out.append({"id": it["id"], "hidden": bool(it.get("hidden")) and it["id"] not in REQUIRED, "icon": icon})
    for k in ITEMS:
        if k not in seen:
            out.append({"id": k, "hidden": False, "icon": None})
    order = {"main": 0, "section": 1, "manage": 2}
    return sorted(out, key=lambda it: order[ITEMS[it["id"]][0]])    # stable: keeps order inside a group


def load(conn) -> list[dict]:
    raw = get_meta(conn, "sidebar_layout")
    try:
        return normalize(json.loads(raw)) if raw else default()
    except ValueError:
        return default()


def save(conn, items) -> list[dict]:
    clean = normalize(items)
    set_meta(conn, "sidebar_layout", json.dumps(clean, ensure_ascii=False))
    return clean
