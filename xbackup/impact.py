"""Estimate what a settings change will cost before it is applied.

Everything here is read-only and uses local data (no API calls). Estimates use the
configured unit prices and averages observed in this archive."""
from __future__ import annotations

import json
import math
from datetime import datetime, timezone

from . import settings as S
from .db import get_meta


def _avg_media(conn, where: str = "1=1") -> float:
    r = conn.execute(f"""SELECT COUNT(DISTINCT t.tweet_id), COUNT(tm.media_key) FROM tweets t
                         LEFT JOIN tweet_media tm USING(tweet_id) WHERE {where}""").fetchone()
    return (r[1] / r[0]) if r and r[0] else 1.0


def _unit(cfg, conn):
    p = cfg["prices"]
    am_b = _avg_media(conn, "t.tweet_id IN (SELECT tweet_id FROM bookmarks)")
    am_u = _avg_media(conn, "t.tweet_id IN (SELECT tweet_id FROM tweet_sources WHERE source='user')")
    return {
        "bookmark": p["owned_read"] + am_b * p.get("media_read", 0),
        "post": p["post_read"] + am_u * p.get("media_read", 0),
        "avg_media_bookmark": am_b, "avg_media_post": am_u,
    }


DEFAULT_NEW_PER_DAY = 20.0           # the user's own estimate, used until there is history
MIN_HISTORY_DAYS = 3


def _new_bookmarks_per_day(conn) -> float:
    """Daily rate of bookmarks found by *daily* syncs only. The first import (hundreds of
    old bookmarks seen on one day) and folder look-ups are not new bookmarks."""
    first = conn.execute("SELECT MIN(bookmarked_at) FROM bookmarks WHERE origin='incremental'").fetchone()[0]
    if not first:
        return DEFAULT_NEW_PER_DAY
    since = (datetime.now(timezone.utc) - datetime.fromisoformat(first.replace("Z", "+00:00"))).total_seconds() / 86400
    if since < MIN_HISTORY_DAYS:
        return DEFAULT_NEW_PER_DAY
    window = min(14.0, since)
    n = conn.execute("""SELECT COUNT(*) FROM bookmarks WHERE origin='incremental'
                        AND bookmarked_at >= strftime('%Y-%m-%dT%H:%M:%S', 'now', ?)""",
                     (f"-{window} days",)).fetchone()[0]
    return n / window


def _bookmark_items_per_run(new: float, page: int, stop_after: int) -> int:
    """Pages grow 1x,2x,4x... until we've seen all new ones plus `stop_after` known ones."""
    need, got, size = new + stop_after, 0, page
    while got < need:
        got += min(100, size)
        size *= 2
    return got


def _user_posts_per_day(conn, uid: str) -> float:
    u = conn.execute("SELECT tweet_count, account_created_at FROM users WHERE user_id=?", (uid,)).fetchone()
    if not u or not u["tweet_count"] or not u["account_created_at"]:
        return 3.0
    age = (datetime.now(timezone.utc) - datetime.fromisoformat(u["account_created_at"].replace("Z", "+00:00"))).days
    return u["tweet_count"] / max(age, 30)


def _mode_label(mode, val) -> str:
    return {"now": "从现在开始", "count": f"最近 {val} 条", "months": f"最近 {val} 个月",
            "all": "全部 · 省钱", "all-max": "全部 · 完整（搜索）"}.get(mode, mode)


def folder_import_counts(conn, fid: str, ids: list[str]) -> dict:
    """How many of the pasted posts are stored already, deleted locally, or must be looked up."""
    stored = ignored = 0
    for i in ids:
        if conn.execute("SELECT 1 FROM tweets WHERE tweet_id=?", (i,)).fetchone():
            stored += 1
        elif conn.execute("SELECT 1 FROM ignored_tweets WHERE tweet_id=?", (i,)).fetchone():
            ignored += 1
    return {"total": len(ids), "stored": stored, "ignored": ignored, "fetch": len(ids) - stored - ignored}


def preview(cfg, conn, changes: dict) -> dict:
    """changes: settings keys -> new value, plus
         'folder:<id>' -> new media policy, 'watch:<uid>:<flag>' -> bool"""
    items = []
    cur = S.current(cfg)
    unit = _unit(cfg, conn)
    p = cfg["prices"]

    def add(label, once=0.0, daily=0.0, detail="", disk_mb=0.0):
        items.append({"label": label, "once_usd": round(once, 3), "daily_usd": round(daily, 3),
                      "detail": detail, "disk_mb": round(disk_mb, 1)})

    for key, new in changes.items():
        if key == "action:following":
            n = conn.execute("SELECT COUNT(*) FROM following").fetchone()[0]
            per = p.get("following_read", p["user_read"])
            add("同步关注列表", once=(n or 0) * per,
                detail=(f"上次同步有 {n} 人；每人约 ${per:.3f}（这个单价还没实测，同步后可在「费用与日志」对账）" if n else
                        f"还不知道你关注了多少人；每人约 ${per:.3f}（未实测）。比如关注 500 人约 ${500 * per:.2f}"))
            continue
        if key.startswith("watch_add:"):
            from .watch import estimate
            uid = key.split(":", 1)[1]
            u = conn.execute("SELECT * FROM users WHERE user_id=?", (uid,)).fetchone()
            if not u:
                continue
            mode, value = new.get("mode", "now"), new.get("value")
            est = estimate(cfg, dict(u), mode, value, conn, quotes=bool(new.get("quotes", True)))
            ppd = _user_posts_per_day(conn, uid)
            add(f"开始抓取 @{u['username']}", once=est["max_usd"], daily=ppd * unit["post"],
                detail=f"回溯最多 {est['max_posts']} 条；之后按 TA 平均约 {ppd:.1f} 条/天估算（不含转推和回复）"
                       + (f"。{est['note']}" if est.get("note") else ""))
            continue
        if key == "action:likes-fill":
            n = conn.execute("""SELECT COUNT(*) FROM owned_items o JOIN tweets t USING(tweet_id)
                                WHERE o.kind='like' AND t.partial=1""").fetchone()[0]
            from .archive import AVG_MEDIA_PER_LIKE, UNKNOWN_AUTHOR_SHARE
            per = p["post_read"] + AVG_MEDIA_PER_LIKE * p.get("media_read", 0) + UNKNOWN_AUTHOR_SHARE * p["user_read"]
            add("补全从压缩包导入的喜欢", once=n * per,
                detail=(f"{n} 条只有文字的喜欢，向 X 查全文、作者和图片信息，每条约 ${per:.3f}"
                        f"（推文 ${p['post_read']}，图片视频按每条 {AVG_MEDIA_PER_LIKE:g} 个估，没存过的作者按 {UNKNOWN_AUTHOR_SHARE:.0%} 估）。"
                        "已删除或设为私密的推文 X 不返回，不收费；喜欢里的图片是否下载看「喜欢里的图片和视频」设置") if n else
                       "没有需要补全的喜欢")
            continue
        if key in ("action:likes", "action:mine"):
            key, new = ("likes.enabled" if key == "action:likes" else "mine.enabled"), True
            cur = {**cur, key: False}
        if key == "action:bookmarks":
            from .sync import _backfill_done
            if _backfill_done(conn):
                per_run = _bookmark_items_per_run(_new_bookmarks_per_day(conn), cur["bookmarks.first_page_size"]
                                                  or math.ceil(_new_bookmarks_per_day(conn) * 1.15) + cur["bookmarks.stop_after_known"],
                                                  cur["bookmarks.stop_after_known"])
                add("同步全部书签（一次）", once=per_run * unit["bookmark"],
                    detail=(f"之前已经导入过全部书签，这次只读最新的，约 {per_run} 条，遇到已存的就停。"
                            "不看文件夹设置：不在下载文件夹里的新书签也会存下来"))
            else:
                add("导入全部书签（一次）", once=800 * unit["bookmark"],
                    detail=(f"会读取你的全部书签（X 最多给 800 条），每条约 ${unit['bookmark']:.3f}（含媒体），按上限估算。"
                            "不看文件夹设置，也不看「每天同步全部书签」开关：跳过的文件夹里的书签也会存下来；"
                            "图片是否下载仍按各文件夹的设置。只想要某几个文件夹的话，请用「只检查文件夹」"))
            continue
        if key.startswith("folder_import:"):
            from .manual import parse_ids
            fid = key.split(":", 1)[1]
            f = conn.execute("SELECT * FROM x_folders WHERE folder_id=?", (fid,)).fetchone()
            if not f:
                continue
            ids = parse_ids(str(new or ""))
            st = folder_import_counts(conn, fid, ids)
            per = p["post_read"] + unit["avg_media_bookmark"] * p.get("media_read", 0)
            bits = [f"识别到 {len(ids)} 条"]
            if st["stored"]:
                bits.append(f"{st['stored']} 条本地已有（不花钱，只记为这个文件夹的成员）")
            if st["ignored"]:
                bits.append(f"{st['ignored']} 条你在本地删除过，跳过")
            if st["fetch"]:
                bits.append(f"{st['fetch']} 条要向 X 查询，每条约 ${per:.3f}（含平均 {unit['avg_media_bookmark']:.1f} 个媒体）；"
                            "没存过的作者和被引用推文另算")
            add(f"导入到文件夹「{f['name']}」", once=st["fetch"] * per, detail="；".join(bits) +
                ("。媒体按这个文件夹的设置：" + {"download": "下载图片和视频", "text_only": "只存文字"}.get(f["media_policy"], "")))
            continue
        if key.startswith("watch_mode:"):
            from .watch import backfill_change
            uid = key.split(":", 1)[1]
            w = conn.execute("SELECT w.*, u.username FROM watch_users w JOIN users u USING(user_id) WHERE user_id=?",
                             (uid,)).fetchone()
            mode, val = (new or {}).get("mode"), (new or {}).get("value")
            if not w or mode not in S.BACKFILL:
                continue
            val = int(val) if mode in ("count", "months") and val else None
            ch = backfill_change(cfg, conn, uid, mode, val)
            same = w["backfill_mode"] == mode and (w["backfill_value"] or None) == val
            if same and not w["backfill_check"] and (ch["covered"] or not w["backfill_done"] or mode == "now"):
                continue        # nothing would change (an unfinished one simply continues)
            label = _mode_label(mode, val)
            if mode == "now":
                detail = "不再往前回溯；已经存的保留"
            elif ch["covered"]:
                detail = "之前抓到的已经覆盖这个范围，不会再读"
            else:
                detail = (f"从已存最旧的那条继续往前，最多再读 {ch['max_posts']} 条（按上限估算）；"
                          f"之前回溯读过的 {ch['progress']} 条不会重复付费")
                if ch.get("note"):
                    detail += "。" + ch["note"]
                if mode == "all-max":
                    detail += ("。用全量搜索往前找，X 按这个推主的转推 / 回复 / 引用设置先过滤，只为留下的付费；"
                               "上限按 TA 的总条数（含转推和回复）估算，转推、回复多的人实际会少很多。"
                               "另外会先读一次 TA 的资料（约 $0.01）确认用户名")
            add(f"@{w['username']} 回溯改为「{label}」", once=ch["max_usd"], detail=detail)
            continue
        if key.startswith("folder:"):
            fid = key.split(":", 1)[1]
            f = conn.execute("SELECT * FROM x_folders WHERE folder_id=?", (fid,)).fetchone()
            if not f or f["media_policy"] == new:
                continue
            missing = conn.execute("""SELECT COUNT(*) FROM tweet_x_folders tf WHERE tf.folder_id=? AND
                                      tf.tweet_id NOT IN (SELECT tweet_id FROM tweets)""", (fid,)).fetchone()[0]
            media = conn.execute("""SELECT COUNT(*), COALESCE(SUM(m.bytes),0) FROM tweet_x_folders tf
                                    JOIN tweet_media tm USING(tweet_id) JOIN media m USING(media_key)
                                    WHERE tf.folder_id=? AND m.download_status='skipped'""", (fid,)).fetchone()
            if new != "skip" and f["media_policy"] == "skip" and missing:
                add(f"文件夹「{f['name']}」开始补拉内容", once=missing * unit["post"],
                    detail=f"有 {missing} 条已知但还没存的推文，下次检查文件夹时按 ID 补拉（每条约 ${unit['post']:.3f}，含媒体）")
            if new == "download" and media[0]:
                add(f"文件夹「{f['name']}」下载媒体", detail=f"{media[0]} 个之前没下载的图片/视频会补下（从图片服务器下载，不花 API 钱）")
            if new != "download":
                add(f"文件夹「{f['name']}」不再下载媒体", detail="已经下载的文件保留；以后新收藏的不下载。花费不变（推文内容本来就要读）")
            continue
        if key.startswith("watch:"):
            _, uid, flag = key.split(":", 2)
            if flag not in ("enabled", "include_retweets", "include_replies", "keep_quotes"):
                continue
            w = conn.execute("SELECT w.*, u.username FROM watch_users w JOIN users u USING(user_id) WHERE user_id=?",
                             (uid,)).fetchone()
            if not w or bool(w[flag]) == bool(new):
                continue
            ppd = _user_posts_per_day(conn, uid)
            name = f"@{w['username']}"
            if flag == "enabled" and new:
                st = conn.execute("SELECT last_run_at FROM sync_state WHERE job_key=?", (f"user:{uid}",)).fetchone()
                gap = 0.0
                if st and st["last_run_at"]:
                    gap = (datetime.now(timezone.utc) - datetime.fromisoformat(st["last_run_at"].replace("Z", "+00:00"))).total_seconds() / 86400
                add(f"恢复抓取 {name}", once=gap * ppd * unit["post"], daily=ppd * unit["post"],
                    detail=f"会补上停用期间（约 {gap:.0f} 天）的推文；按 TA 的平均发帖量约 {ppd:.1f} 条/天估算，转推和回复另算")
            elif flag == "enabled":
                add(f"暂停抓取 {name}", daily=-ppd * unit["post"], detail="已存的推文保留")
            else:
                from .watch import estimate, filters_key, history_refetch_needed
                vals = {k: w[k] for k in ("include_retweets", "include_replies", "keep_quotes")}
                vals[flag] = int(bool(new))
                new_key = filters_key(vals["include_retweets"], vals["include_replies"], vals["keep_quotes"])
                what = {"include_retweets": "转推", "include_replies": "回复", "keep_quotes": "引用转推"}[flag]
                once, history = 0.0, ("；已经抓到的历史仍然有效，不会重新抓" if not new else
                                      "；从上次同步的位置开始按新设置抓")
                mode, val = w["backfill_mode"], w["backfill_value"]
                if new and mode and mode != "now" and history_refetch_needed(conn, uid, new_key):
                    u = conn.execute("SELECT * FROM users WHERE user_id=?", (uid,)).fetchone()
                    est = estimate(cfg, dict(u), mode, val, conn, quotes=bool(vals["keep_quotes"]))
                    once = est["max_usd"]
                    label = _mode_label(mode, val)
                    history = (f"；之前抓的历史里没有{what}，会按「{label}」重新回溯最多 {est['max_posts']} 条"
                               "（已存的推文也要重新读，X 照样收费）") + (f"。{est['note']}" if est.get("note") else "")
                if flag == "keep_quotes":
                    add(f"{name} {'保留' if new else '丢弃'}引用转推", once=once,
                        detail="引用转推无法在 X 那边排除，读取照样收费；这个开关决定存不存" + history)
                else:
                    add(f"{name} {'开始' if new else '不再'}抓{what}", once=once,
                        daily=(1 if new else -1) * ppd * 0.5 * unit["post"],
                        detail=f"X 不提供{what}数量，按 TA 平均发帖量的一半粗估" + history)
            continue
        if key not in S.EDITABLE or cur.get(key) == new:
            continue
        if key == "bookmarks.enabled":
            from .sync import _backfill_done
            per_run = _bookmark_items_per_run(_new_bookmarks_per_day(conn), cur["bookmarks.first_page_size"]
                                              or math.ceil(_new_bookmarks_per_day(conn) * 1.15) + cur["bookmarks.stop_after_known"],
                                              cur["bookmarks.stop_after_known"])
            if new:
                first = 0 if _backfill_done(conn) else 800
                add("同步全部书签", once=first * unit["bookmark"], daily=per_run * unit["bookmark"],
                    detail=(f"第一次会读最近的书签（X 最多给 800 条），每条约 ${unit['bookmark']:.3f}（含媒体）；"
                            f"之后每天约读 {per_run} 条。图片是否下载看各文件夹和「不在文件夹的书签」的设置" if first else
                            f"之前已经导入过；之后每天约读 {per_run} 条"))
            else:
                add("停止同步全部书签", daily=-per_run * unit["bookmark"],
                    detail="只抓你选了「下载 / 只存文字」的文件夹；已存的保留")
            continue
        if key in ("likes.enabled", "mine.enabled"):
            kind = "like" if key == "likes.enabled" else "mine"
            what = "喜欢" if kind == "like" else "你发的推文"
            per = p["owned_read"] if kind == "like" else p.get("mine_read", p["post_read"])
            media = _avg_media(conn, "t.tweet_id IN (SELECT tweet_id FROM bookmarks)") * p.get("media_read", 0)
            per += media
            daily = 5 * per          # a few new items plus the stop-after-known overlap
            if not new:
                add(f"停止同步{what}", daily=-daily, detail="已存的保留")
                continue
            me = get_meta(conn, "my_user_id")
            mrow = conn.execute("SELECT raw_json FROM users WHERE user_id=?", (me,)).fetchone() if me else None
            metric = "like_count" if kind == "like" else "tweet_count"
            total = None
            if mrow:
                try:
                    total = (json.loads(mrow["raw_json"] or "{}").get("public_metrics") or {}).get(metric)
                except ValueError:
                    total = None
            done = get_meta(conn, f"{'likes' if kind == 'like' else 'mine'}_backfill_done") == "1"
            cap = 800 if kind == "like" else 3200          # what X hands out at most (timeline limits)
            first = 0 if done else min(total or cap, cap)
            add(f"同步{what}", once=first * per, daily=daily,
                detail=((f"之前已经导入过（或从 X 数据导出导入过），以后每天只读新的。" if done else
                         f"第一次读你的全部{what}（X 最多给约 {cap} 条" + (f"，你目前约 {total} 条" if total else "") +
                         f"），每条约 ${per:.3f}（含媒体）。想要更早的，用「导入 X 数据导出」免费导入。") +
                        ("只能读你自己账号的喜欢：X 从 2024 年 6 月起不再公开任何人的喜欢列表。" if kind == "like" else
                         "不含转推；图片和视频会下载。")))
            continue
        if key in ("bookmarks.first_page_size", "bookmarks.stop_after_known"):
            new_per_day = _new_bookmarks_per_day(conn)
            page_old, stop_old = cur["bookmarks.first_page_size"], cur["bookmarks.stop_after_known"]
            page_new = int(changes.get("bookmarks.first_page_size", page_old))
            stop_new = int(changes.get("bookmarks.stop_after_known", stop_old))
            auto = lambda stop: math.ceil(new_per_day * 1.15) + stop
            old = _bookmark_items_per_run(new_per_day, page_old or auto(stop_old), stop_old)
            nw = _bookmark_items_per_run(new_per_day, page_new or auto(stop_new), stop_new)
            if any(i["label"] == "书签同步" for i in items):
                continue
            add("书签同步", daily=(nw - old) * unit["bookmark"],
                detail=f"按每天约 {new_per_day:.0f} 条新书签：每次同步读取约 {old} → {nw} 条（每条约 ${unit['bookmark']:.3f}，含平均 {unit['avg_media_bookmark']:.1f} 个媒体）")
        elif key == "media.max_video_mb":
            lim = int(new) * 1048576
            r = conn.execute("""SELECT COUNT(*), COALESCE(SUM(bytes),0) FROM media WHERE download_status='skipped'
                                AND skip_reason='too_large' AND (?=0 OR bytes<=?)""", (lim, lim)).fetchone()
            add("视频大小上限", disk_mb=r[1] / 1048576,
                detail=(f"之前跳过的视频里有 {r[0]} 个会在下次同步时补下，约占 {r[1] / 1048576:.0f} MB 硬盘；不花 API 钱" if r[0]
                        else "只影响以后的视频，不花 API 钱"))
        elif key == "folders.check_every_days":
            add("文件夹检查间隔", detail="实测文件夹接口不扣费；间隔太长会漏掉归类（每个文件夹只能看到最新 20 条）")
        elif key == "folders.unfiled_policy":
            add("未分类书签的媒体", detail="只影响要不要从图片服务器下载，不花 API 钱")
        elif key == "schedule.enabled" and not new:
            add("关闭每日自动同步", detail="不再自动花钱；书签超过 800 条后，更早的就再也拿不到了")
        elif key.startswith("prices."):
            add("单价", detail="只影响本地估算，不影响实际扣费")
        elif key.startswith("budget."):
            add("费用闸门", detail="只决定什么时候停下，不会增加花费")
        elif key == "auth.redirect_uri":
            add("授权回调地址", detail="只用于重新授权 X，不花钱；必须和开发者后台登记的一致")
        else:
            labels = {"schedule.daily_time": "每日同步时间", "schedule.enabled": "每日自动同步",
                      "watch.default_backfill": "添加推主时默认回溯", "watch.default_value": "默认 N",
                      "watch.default_retweets": "默认抓转推", "watch.default_replies": "默认抓回复",
                      "folders.default_policy": "新文件夹默认下载方式"}
            add(labels.get(key, key), detail="不影响花费")
    total_once = round(sum(i["once_usd"] for i in items), 3)
    total_daily = round(sum(i["daily_usd"] for i in items), 3)
    return {"items": items, "once_usd": total_once, "daily_usd": total_daily,
            "monthly_usd": round(total_daily * 30, 2),
            "costs_money": total_once > 0.0005 or total_daily > 0.0005}
