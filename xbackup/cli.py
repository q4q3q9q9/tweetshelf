"""Command line entry point:  uv run xb <command>"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timedelta, timezone

from .config import load_config
from . import settings
from .db import connect, get_meta, set_meta
from .jobs import JobBusy, exclusive, job, run as run_job
from .log import kv, log, setup as setup_logging
from .media import run_media
from .sync import held_posts, set_folder_policy, sync_bookmarks, sync_folders
from .watch import add_watch, estimate, resolve_target, sync_all_users, sync_user
from .xapi import BudgetHalt, XApiError, XClient


def cmd_status(cfg, conn, args):
    with XClient(cfg, conn) as cli:
        bal = cli.balance()
    q = lambda s: conn.execute(s).fetchone()[0]
    print(json.dumps({
        "balance_usd": bal,
        "spent_total_usd": round(cli.spent_total(), 4),
        "spent_today_usd": round(cli.spent_today(), 4),
        "halted": get_meta(conn, "halted"),
        "tweets": q("SELECT COUNT(*) FROM tweets"),
        "bookmarks": q("SELECT COUNT(*) FROM bookmarks"),
        "users": q("SELECT COUNT(*) FROM users"),
        "watched": q("SELECT COUNT(*) FROM watch_users WHERE enabled=1"),
        "media": dict(conn.execute("SELECT download_status, COUNT(*) FROM media GROUP BY 1").fetchall()),
        "api_calls": q("SELECT COUNT(*) FROM api_calls"),
    }, ensure_ascii=False, indent=2))


def cmd_costs(cfg, conn, args):
    """Reconcile: actual balance drop between consecutive snapshots vs. local estimate."""
    snaps = conn.execute("SELECT taken_at,total_usd FROM balance_snapshots ORDER BY id").fetchall()
    print(f"{'from':<20} {'to':<20} {'actual':>8} {'estimate':>9}  by endpoint (est)")
    for a, b in zip(snaps, snaps[1:]):
        actual = round(a["total_usd"] - b["total_usd"], 4)
        rows = conn.execute(
            """SELECT endpoint, SUM(items_returned) n, SUM(est_cost_usd) c FROM api_calls
               WHERE called_at > ? AND called_at <= ? GROUP BY endpoint""",
            (a["taken_at"], b["taken_at"])).fetchall()
        est = round(sum(r["c"] for r in rows), 4)
        if actual == 0 and not rows:
            continue
        detail = ", ".join(f"{r['endpoint']}×{r['n']}=${r['c']:.3f}" for r in rows)
        flag = "" if abs(actual - est) < 0.01 else "  <-- mismatch"
        print(f"{a['taken_at'][:19]:<20} {b['taken_at'][:19]:<20} {actual:>8.3f} {est:>9.3f}  {detail}{flag}")


def cmd_folders(cfg, conn, args):
    for r in conn.execute("SELECT * FROM x_folders ORDER BY name"):
        flag = " (removed)" if r["removed_at"] else ""
        print(f"{r['name']:<16} {r['media_policy']:<10} known={r['item_count']} "
              f"waiting={len(held_posts(conn, r['folder_id']))} id={r['folder_id']}{flag}")


def cmd_folder_policy(cfg, conn, args):
    rows = conn.execute("SELECT folder_id FROM x_folders WHERE name=?", (args.name,)).fetchall()
    for r in rows:
        set_folder_policy(conn, r["folder_id"], args.policy)
    print("updated" if rows else f"no folder named {args.name!r}; run `xb sync folders` first")


def cmd_folder_fetch(cfg, conn, args):
    """Posts a folder check held back because there were many: show the cost, then fetch them."""
    from .impact import held_summary
    held = held_summary(cfg, conn)["folders"]
    rows = [r for r in conn.execute("SELECT * FROM x_folders WHERE removed_at IS NULL ORDER BY name")
            if r["folder_id"] in held and (not args.name or r["name"] == args.name)]
    if not rows:
        print("nothing is waiting for confirmation")
        return
    for r in rows:
        h, ids = held[r["folder_id"]], held_posts(conn, r["folder_id"])     # fixed before asking
        print(f"{r['name']}: {len(ids)} posts, about ${h['usd']}")
        if not args.yes and input("Fetch them? [y/N] ").strip().lower() != "y":
            continue
        print(json.dumps(run_job(cfg, "folder-fetch", conn, folder_id=r["folder_id"], ids=ids),
                         ensure_ascii=False, indent=2, default=str))


def cmd_sync(cfg, conn, args):
    with exclusive(cfg, args.what):        # never alongside a web / scheduled job
        _sync(cfg, conn, args)


def _sync(cfg, conn, args):
    if args.what == "bookmarks":
        with job(cfg, conn, "bookmarks") as (cli, s):
            s.update(sync_bookmarks(cli, conn, cfg))
    elif args.what == "folders":
        with job(cfg, conn, "folders") as (cli, s):
            s.update(sync_folders(cli, conn, cfg, only=args.only, do_hydrate=not args.no_hydrate))
    elif args.what == "users":
        with job(cfg, conn, "users") as (cli, s):
            if args.user:
                u = resolve_target(cli, conn, args.user)
                s[u["user_id"]] = sync_user(cli, conn, cfg, u["user_id"])
            else:
                s.update(sync_all_users(cli, conn, cfg))
    elif args.what in ("likes", "mine"):
        from .owned import sync_owned
        with job(cfg, conn, args.what) as (cli, s):
            s.update(sync_owned(cli, conn, cfg, "like" if args.what == "likes" else "mine"))
    elif args.what == "likes-fill":
        from .owned import fill_partial
        with job(cfg, conn, "likes-fill") as (cli, s):
            s.update(fill_partial(cli, conn, args.limit or None))
    print(json.dumps(s, ensure_ascii=False, indent=2, default=str))


def cmd_watch(cfg, conn, args):
    if args.action == "list":
        for r in conn.execute(
                """SELECT w.*, u.username, s.last_run_at FROM watch_users w JOIN users u USING(user_id)
                   LEFT JOIN sync_state s ON s.job_key='user:'||w.user_id ORDER BY w.added_at"""):
            print(f"@{r['username']:<16} id={r['user_id']} enabled={r['enabled']} "
                  f"backfill={r['backfill_mode']}:{r['backfill_value']} done={r['backfill_done']} "
                  f"rt={r['include_retweets']} replies={r['include_replies']} last={r['last_run_at']}")
        return
    if args.action == "remove":
        with job(cfg, conn, "watch-remove") as (cli, s):
            u = resolve_target(cli, conn, args.target)
        conn.execute("UPDATE watch_users SET enabled=0 WHERE user_id=?", (u["user_id"],))
        print("disabled")
        return
    mode, value = args.backfill, None
    if ":" in mode:
        mode, v = mode.split(":", 1)
        value = int(v)
    with job(cfg, conn, "watch-add") as (cli, s):
        u = resolve_target(cli, conn, args.target)
        est = estimate(cfg, u, mode, value, quotes=not args.no_quotes)
        print(json.dumps({"user_id": u["user_id"], "username": u["username"], "name": u["display_name"],
                          "tweet_count": u["tweet_count"], "status": u["status"],
                          "backfill": f"{mode}:{value}" if value else mode, "estimate": est},
                         ensure_ascii=False, indent=2))
        if not args.yes and est["max_usd"] > 0:
            if input(f"Add and spend up to ${est['max_usd']}? [y/N] ").strip().lower() != "y":
                print("cancelled")
                return
        add_watch(conn, u["user_id"], mode, value, retweets=args.retweets, replies=args.replies,
                  quotes=not args.no_quotes)
        print("added; run `xb sync users` (or wait for the schedule) to fetch")


def cmd_import_archive(cfg, conn, args):
    """Read an X archive zip ("Download your data"): your likes and your own posts. Free;
    --fill then looks the liked posts up on X (paid, behind the budget gates)."""
    from pathlib import Path
    from .archive import import_archive, scan
    path = Path(args.path).expanduser()
    info = scan(cfg, conn, path)
    print(json.dumps(info, ensure_ascii=False, indent=2))
    if args.dry_run:
        return
    with exclusive(cfg, "import"):
        r = import_archive(cfg, conn, path, likes=not args.no_likes, mine=not args.no_mine)
    print(json.dumps(r, ensure_ascii=False, indent=2, default=str))
    if args.fill:
        print(f"filling in {info['fill']['posts']} liked posts, about ${info['fill']['total_usd']}")
        print(json.dumps(run_job(cfg, "likes-fill", conn), ensure_ascii=False, indent=2, default=str))
    else:
        with exclusive(cfg, "media"):
            print(run_media(conn, cfg))


def cmd_media(cfg, conn, args):
    with exclusive(cfg, "media"):
        print(run_media(conn, cfg, limit=args.limit))


def cmd_daily(cfg, conn, args):
    print(json.dumps(run_job(cfg, "daily", conn), ensure_ascii=False, indent=2, default=str))


def cmd_web(cfg, conn, args):
    from .web import serve
    serve(cfg, host=args.host, port=args.port, scheduler=not args.no_scheduler)


def cmd_set_password(cfg, conn, args):
    import getpass
    from .web import hash_password
    pw = args.password or getpass.getpass("New web password: ")
    if len(pw) < 6:
        sys.exit("password must be at least 6 characters")
    set_meta(conn, "web_password_hash", hash_password(pw))
    conn.execute("DELETE FROM web_sessions")          # every device logs in again
    print("web password set; existing logins ended")


def cmd_vacuum(cfg, conn, args):
    """Compact the database. VACUUM may renumber rowids, so the search index is rebuilt."""
    with exclusive(cfg, "vacuum"):
        conn.execute("VACUUM")
        conn.execute("INSERT INTO tweets_fts(tweets_fts) VALUES('rebuild')")
    print("database compacted; search index rebuilt")


def cmd_resume(cfg, conn, args):
    set_meta(conn, "halted", None)
    log.info(kv("budget.resume"))
    print("resumed")


def main(argv=None):
    p = argparse.ArgumentParser(prog="xb")
    p.add_argument("--config", default=None)
    p.add_argument("-v", "--verbose", action="store_true", help="echo the debug log to stderr")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status")
    sub.add_parser("costs")
    sub.add_parser("folders")
    fp = sub.add_parser("folder-policy")
    fp.add_argument("name")
    fp.add_argument("policy", choices=["download", "text_only", "skip"])
    ff = sub.add_parser("folder-fetch", help="fetch folder posts that wait for your OK (shows the cost first)")
    ff.add_argument("name", nargs="?", help="folder name (default: every folder with waiting posts)")
    ff.add_argument("-y", "--yes", action="store_true")
    sp = sub.add_parser("sync")
    sp.add_argument("what", choices=["bookmarks", "folders", "users", "likes", "mine", "likes-fill"])
    sp.add_argument("--limit", type=int, default=0, help="at most this many posts (likes-fill only)")
    sp.add_argument("--only", nargs="+", help="folder names (folders only)")
    sp.add_argument("--no-hydrate", action="store_true")
    sp.add_argument("--user", help="only this watched account (users only)")
    wp = sub.add_parser("watch")
    wp.add_argument("action", choices=["add", "list", "remove"])
    wp.add_argument("target", nargs="?", help="@name, profile/post URL or numeric id")
    wp.add_argument("--backfill", default="now",
                    help="now | count:N | months:N | all (timeline, recent part only) | all-max (full-archive search)")
    wp.add_argument("--retweets", action="store_true")
    wp.add_argument("--replies", action="store_true")
    wp.add_argument("--no-quotes", action="store_true")
    wp.add_argument("-y", "--yes", action="store_true")
    ip = sub.add_parser("import-archive", help="import likes and your own posts from an X archive zip")
    ip.add_argument("path")
    ip.add_argument("--no-likes", action="store_true")
    ip.add_argument("--no-mine", action="store_true")
    ip.add_argument("--fill", action="store_true", help="then look the liked posts up on X (paid)")
    ip.add_argument("--dry-run", action="store_true", help="only show what is in the zip and the fill-in cost")
    mp = sub.add_parser("media")
    mp.add_argument("--limit", type=int, default=0)
    sub.add_parser("daily")
    sub.add_parser("resume")
    sub.add_parser("vacuum", help="compact the database (and rebuild the search index)")
    web = sub.add_parser("web")
    web.add_argument("--host", default=None)
    web.add_argument("--port", type=int, default=None)
    web.add_argument("--no-scheduler", action="store_true")
    pw = sub.add_parser("set-password")
    pw.add_argument("--password", default=None)
    args = p.parse_args(argv)

    cfg = load_config(args.config)
    setup_logging(cfg.data_dir, args.verbose)
    conn = connect(cfg.db_path)
    settings.apply(cfg, conn)
    handler = {"status": cmd_status, "costs": cmd_costs, "folders": cmd_folders,
               "folder-policy": cmd_folder_policy, "folder-fetch": cmd_folder_fetch, "sync": cmd_sync, "watch": cmd_watch,
               "media": cmd_media, "daily": cmd_daily, "resume": cmd_resume,
               "web": cmd_web, "set-password": cmd_set_password, "vacuum": cmd_vacuum,
               "import-archive": cmd_import_archive}[args.cmd]
    try:
        handler(cfg, conn, args)
    except BudgetHalt as e:
        print(f"STOPPED by budget gate: {e}", file=sys.stderr)
        sys.exit(2)
    except XApiError as e:
        print(f"API error: {e}", file=sys.stderr)
        sys.exit(1)
    except JobBusy as e:
        print(f"busy: {e}", file=sys.stderr)
        sys.exit(3)


if __name__ == "__main__":
    main()
