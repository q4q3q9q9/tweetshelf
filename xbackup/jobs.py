"""Job runner shared by the CLI, the web UI and the daily scheduler."""
from __future__ import annotations

import fcntl
import json
import os
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta

from . import settings
from .db import connect, get_meta, now, set_meta
from .log import kv, log
from .media import run_media
from .sync import fetch_held, import_folder, replay_pending, sync_bookmarks, sync_folders
from .watch import sync_all_users, sync_user
from .xapi import BudgetHalt, XClient

# paid jobs whose stored posts get their media downloaded right after (CDN: no API cost)
MEDIA_AFTER = ("daily", "bookmarks", "folders", "users", "user", "folder-import", "folder-fetch",
               "likes", "mine", "likes-fill")

class JobBusy(RuntimeError):
    """Another job holds the lock; nothing was started."""


LOCK = threading.Lock()          # one job at a time in this process...
CURRENT: dict = {}               # what this process's job is, for the UI


# ...and across processes: the web server (page buttons + scheduler) and CLI commands share
# data/run/job.lock, so two syncs never page through the same bookmarks and pay twice.
def _slot_path(cfg):
    return cfg.data_dir / "run" / "job.lock"


def _holder(fd) -> dict:
    try:
        return json.loads(os.pread(fd, 4096, 0) or b"{}")
    except (OSError, ValueError):
        return {}


def acquire(cfg, name: str) -> int:
    """Take the job slot or raise JobBusy. Returns the handle to pass to release()."""
    if not LOCK.acquire(blocking=False):
        raise JobBusy(f"another job is running: {CURRENT.get('name')}")
    try:
        path = _slot_path(cfg)
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            other = _holder(fd)
            os.close(fd)
            raise JobBusy(f"another process is running a job: {other.get('name', '?')} (pid {other.get('pid', '?')})")
        os.ftruncate(fd, 0)
        os.pwrite(fd, json.dumps({"name": name, "pid": os.getpid(), "started_at": now()}).encode(), 0)
    except BaseException:
        LOCK.release()
        raise
    CURRENT.clear()
    CURRENT.update(name=name, started_at=now(), step=None)
    return fd


def release(fd: int) -> None:
    CURRENT.clear()
    try:
        os.ftruncate(fd, 0)
        fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)
        LOCK.release()


@contextmanager
def exclusive(cfg, name: str):
    """with exclusive(cfg, 'bookmarks'): ...   (CLI commands that sync outside run())"""
    fd = acquire(cfg, name)
    try:
        yield
    finally:
        release(fd)


def elsewhere(cfg) -> dict | None:
    """The job another process is running right now, if any."""
    if LOCK.locked():
        return None
    path = _slot_path(cfg)
    if not path.exists() or path.stat().st_size == 0:     # released slots are emptied
        return None
    fd = os.open(path, os.O_RDWR)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return _holder(fd) or {"name": "?"}
        fcntl.flock(fd, fcntl.LOCK_UN)                      # left behind by a process that died
        return None
    finally:
        os.close(fd)


def running(cfg) -> dict | None:
    """What is running, in this process or another one (for the UI)."""
    return dict(CURRENT) if CURRENT else elsewhere(cfg)


@contextmanager
def job(cfg, conn, key: str):
    """Preflight gates, job_runs row, balance before/after, cost reconciliation."""
    settings.apply(cfg, conn)
    cli = XClient(cfg, conn, job_key=key)
    first_call = conn.execute("SELECT COALESCE(MAX(id),0)+1 FROM api_calls").fetchone()[0]
    run_id = conn.execute("INSERT INTO job_runs(job_key,started_at,status,first_call_id) VALUES(?,?,?,?)",
                          (key, now(), "running", first_call)).lastrowid
    log.info(kv("job.start", job=key, run=run_id))
    status, err, summary = "ok", None, {}
    try:
        bal = cli.preflight()
        conn.execute("UPDATE job_runs SET balance_before=? WHERE id=?", (bal, run_id))
        recovered = replay_pending(cli, conn)      # paid pages left over from an interrupted run
        if recovered:
            summary["recovered_payloads"] = recovered
        yield cli, summary
    except Exception as e:
        status = "halted" if type(e).__name__ == "BudgetHalt" else "error"
        err = f"{type(e).__name__}: {e}"[:1000]
        raise
    finally:
        est = conn.execute("SELECT COALESCE(SUM(est_cost_usd),0) FROM api_calls WHERE id>=?",
                           (first_call,)).fetchone()[0]
        try:
            after = cli.balance()
        except Exception:
            after = None
        conn.execute(
            """UPDATE job_runs SET finished_at=?, status=?, balance_after=?, est_cost_usd=?,
               summary_json=?, error=? WHERE id=?""",
            (now(), status, after, est, json.dumps(summary, ensure_ascii=False, default=str), err, run_id))
        log.info(kv("job.end", job=key, run=run_id, status=status, est_usd=round(est, 4),
                    balance_after=after, error=err))
        cli.close()


BACKUP_KEEP = 7


def backup_db(cfg) -> str:
    """Consistent SQLite snapshot (online backup API, safe while the app runs) to
    data/backup/xb-YYYYMMDD.db; keeps the newest BACKUP_KEEP daily files."""
    import sqlite3
    d = cfg.backup_dir
    d.mkdir(parents=True, exist_ok=True)
    dest = d / f"xb-{datetime.now().strftime('%Y%m%d')}.db"
    tmp = dest.with_suffix(".tmp")
    src = sqlite3.connect(cfg.db_path)
    out = sqlite3.connect(tmp)
    try:
        src.backup(out)
    finally:
        out.close()
        src.close()
    tmp.replace(dest)
    daily = sorted(d.glob("xb-[0-9]*.db"))
    for old in daily[:-BACKUP_KEEP]:
        old.unlink()
    log.info(kv("backup.done", file=dest.name, kept=min(len(daily), BACKUP_KEEP)))
    return str(dest)


# Parts of the daily run, in order. Each has its own switch (<part>.enabled) and interval in
# whole days; the schedule's switch and time start the run itself.
PARTS = ("bookmarks", "folders", "watch", "likes", "mine")
EVERY_KEY = {"bookmarks": "every_days", "folders": "check_every_days", "watch": "every_days",
             "likes": "every_days", "mine": "every_days"}
PART_ON_BY_DEFAULT = {"folders", "watch"}     # what older versions always ran


def part_on(cfg, part: str) -> bool:
    return bool((cfg.raw.get(part) or {}).get("enabled", part in PART_ON_BY_DEFAULT))


def part_every(cfg, part: str) -> int:
    # the daily run checks it, so never more often than daily (older versions allowed 0.5)
    try:
        return max(1, round(float((cfg.raw.get(part) or {}).get(EVERY_KEY[part]) or 1)))
    except (TypeError, ValueError):
        return 1


def part_last_run(conn, part: str) -> str | None:
    row = conn.execute("SELECT last_run_at FROM sync_state WHERE job_key=?", (f"part:{part}",)).fetchone()
    if not row and part == "folders":        # recorded under this name before parts existed
        row = conn.execute("SELECT last_run_at FROM sync_state WHERE job_key='folders'").fetchone()
    return row["last_run_at"] if row else None


def _cycle_day(cfg, dt: datetime):
    """The scheduling day a local time belongs to: days start at schedule.daily_time, so a run
    at 05:00 with a 06:00 schedule still counts for the day before."""
    try:
        h, m = map(int, str((cfg.raw.get("schedule") or {}).get("daily_time", "06:00")).split(":"))
    except ValueError:
        h, m = 6, 0
    return (dt - timedelta(hours=h, minutes=m)).date()


def part_due(cfg, conn, part: str, now_dt: datetime | None = None) -> bool:
    """Due when at least `every` scheduling days have passed since its last run. Counted in
    days, not hours: a run that finished late yesterday does not push today's run back."""
    last = part_last_run(conn, part)
    if not last:
        return True
    last_dt = datetime.fromisoformat(last.replace("Z", "+00:00")).astimezone().replace(tzinfo=None)
    now_dt = now_dt or datetime.now()
    return (_cycle_day(cfg, now_dt) - _cycle_day(cfg, last_dt)).days >= part_every(cfg, part)


def mark_part(conn, part: str) -> None:
    conn.execute("""INSERT INTO sync_state(job_key,last_run_at,last_status) VALUES(?,?,'ok')
                    ON CONFLICT(job_key) DO UPDATE SET last_run_at=excluded.last_run_at, last_status='ok'""",
                 (f"part:{part}", now()))


def daily_parts(cfg, conn, now_dt: datetime | None = None) -> list[str]:
    """The parts today's run does: switched on and due."""
    return [p for p in PARTS if part_on(cfg, p) and part_due(cfg, conn, p, now_dt)]


def folders_due(cfg, conn) -> bool:
    return part_due(cfg, conn, "folders")


def run(cfg, name: str, conn=None, *, _slot: int | None = None, **kw) -> dict:
    """name: daily | bookmarks | folders | users | user | folder-import | folder-fetch | following | media |
    likes | mine | likes-fill | import (file=, likes=, mine=, fill=, fill_limit=).
    Raises JobBusy if busy.
    _slot: a slot already taken with acquire() (run_in_background); released at the end."""
    fd = _slot if _slot is not None else acquire(cfg, name)
    own = conn is None
    try:
        conn = conn or connect(cfg.db_path)
    except BaseException:
        release(fd)
        raise
    try:
        settings.apply(cfg, conn)
        out: dict = {}
        if name == "media":
            CURRENT["step"] = "media"
            started = now()
            out["media"] = run_media(conn, cfg)
            _record_free(conn, "media", started, out)
            return out
        if name == "import":
            # reading the zip costs nothing; only the optional fill-in below calls the API
            from .archive import import_archive, import_dir
            CURRENT["step"] = "import"
            out["import"] = import_archive(cfg, conn, import_dir(cfg) / kw["file"],
                                           likes=kw.get("likes", True), mine=kw.get("mine", True),
                                           echo=lambda *_: None)
            if not kw.get("fill"):
                CURRENT["step"] = "media"
                started = now()
                out["media"] = run_media(conn, cfg)
                _record_free(conn, "import", started, out)
                return out
            name = "likes-fill"
        if name == "daily" and not (kw["parts"] if kw.get("parts") is not None else daily_parts(cfg, conn)):
            # nothing switched on is due today: no paid request at all (not even finishing a
            # response left from an interrupted run; the next paid run does that, and its
            # preview lists it). Media and the backup still run.
            CURRENT["step"] = "media"
            started = now()
            out["parts"] = []
            out["media"] = run_media(conn, cfg)
            _record_free(conn, "daily", started, out)
            return out
        halt = None
        try:
            _paid(cfg, conn, name, out, kw)
        except BudgetHalt as e:
            if name not in MEDIA_AFTER:
                raise
            # the paid part stopped at a budget gate (recorded as 'halted'); posts it already
            # stored still get their media, which costs no API request
            halt = e
        if name in MEDIA_AFTER:
            CURRENT["step"] = "media"
            try:
                out["media"] = run_media(conn, cfg)
            except Exception as e:
                if halt is None:
                    raise
                out["media"] = {"error": f"{type(e).__name__}: {e}"[:500]}
                log.error(kv("media.failed_after_halt", job=name, error=out["media"]["error"]))
            _note_media(conn, name, out["media"])      # what was downloaded, in the run's record
            if halt is not None:
                raise halt
        return out
    finally:
        if name == "daily":
            # back up every day, also when the sync stopped at a budget gate or an API error
            CURRENT["step"] = "backup"
            try:
                backup_db(cfg)
            except Exception as e:      # a failed backup must not hide the sync's own error
                log.error(kv("backup.failed", error=str(e)[:300]))
        try:
            if own:
                conn.close()
        finally:
            release(fd)


def _record_free(conn, key: str, started: str, out: dict) -> None:
    """A run that calls no paid API (media only, reading an archive) in the run history too."""
    conn.execute("""INSERT INTO job_runs(job_key,started_at,finished_at,status,est_cost_usd,summary_json)
                    VALUES(?,?,?,?,0,?)""",
                 (key, started, now(), "ok", json.dumps(out, ensure_ascii=False, default=str)))


def _note_media(conn, name: str, media: dict) -> None:
    """Add the media step's result to the run's record (shown in the run history)."""
    row = conn.execute("SELECT id, summary_json FROM job_runs WHERE job_key=? ORDER BY id DESC LIMIT 1",
                       (name,)).fetchone()
    if row:
        s = json.loads(row["summary_json"] or "{}")
        s["media"] = media
        conn.execute("UPDATE job_runs SET summary_json=? WHERE id=?",
                     (json.dumps(s, ensure_ascii=False, default=str), row["id"]))


def _paid(cfg, conn, name: str, out: dict, kw: dict) -> None:
    """The part of a job that calls the X API (one job_runs row)."""
    # a daily run does the parts that are switched on and due; the buttons run one part anyway
    parts = (list(kw["parts"]) if kw.get("parts") is not None else daily_parts(cfg, conn)) if name == "daily" else []
    with job(cfg, conn, name) as (cli, s):
        if name == "daily":
            s["parts"] = parts
        if name == "bookmarks" or "bookmarks" in parts:
            CURRENT["step"] = "bookmarks"
            s["bookmarks"] = sync_bookmarks(cli, conn, cfg)
            mark_part(conn, "bookmarks")
        if (name == "folders" and not kw.get("only")) or "folders" in parts:
            CURRENT["step"] = "folders"
            cli.job_key = name
            s["folders"] = sync_folders(cli, conn, cfg)
            mark_part(conn, "folders")
        elif name == "folders":
            CURRENT["step"] = "folders"
            s["folders"] = sync_folders(cli, conn, cfg, only=kw.get("only"))
        if name == "users" or "watch" in parts:
            CURRENT["step"] = "accounts"
            s["users"] = sync_all_users(cli, conn, cfg)
            mark_part(conn, "watch")
        if name == "user":
            CURRENT["step"] = "account"
            s["user"] = sync_user(cli, conn, cfg, kw["user_id"])
        if name == "folder-import":
            CURRENT["step"] = "folders"
            s["folder_import"] = import_folder(cli, conn, kw["folder_id"], kw["ids"])
        if name == "folder-fetch":
            CURRENT["step"] = "folders"
            s["folder_fetch"] = fetch_held(cli, conn, kw["folder_id"], kw["ids"])
        if name == "likes" or "likes" in parts:
            from .owned import sync_owned
            CURRENT["step"] = "likes"
            s["likes"] = sync_owned(cli, conn, cfg, "like")
            mark_part(conn, "likes")
        if name == "mine" or "mine" in parts:
            from .owned import sync_owned
            CURRENT["step"] = "mine"
            s["mine"] = sync_owned(cli, conn, cfg, "mine")
            mark_part(conn, "mine")
        if name == "likes-fill":
            from .owned import fill_partial
            CURRENT["step"] = "likes-fill"
            s["likes_fill"] = fill_partial(cli, conn, kw.get("fill_limit"))
        if name == "following":
            from .following import sync_following
            CURRENT["step"] = "following"
            s["following"] = sync_following(cli, conn)
        out.update(s)


def run_in_background(cfg, name: str, **kw) -> None:
    """Takes the job slot here (JobBusy is raised to the caller right away), then runs."""
    fd = acquire(cfg, name)

    def target():
        try:
            run(cfg, name, _slot=fd, **kw)
        except Exception as e:
            log.error(kv("job.failed", job=name, error=f"{type(e).__name__}: {e}"[:500]))

    try:
        threading.Thread(target=target, name=f"job-{name}", daemon=True).start()
    except BaseException:
        release(fd)
        raise


# Longest sleep between scheduler checks: a time or on/off change made on the settings page is
# picked up within this. Before the scheduled time the loop wakes right at it instead.
SCHEDULER_IDLE_S = 300
SCHEDULER_BUSY_S = 60            # another job held the slot at the scheduled time: try again soon


def scheduler_tick(cfg, now_dt: datetime | None = None, conn=None) -> str:
    """One scheduler check. Returns what happened: off | waiting | not-connected | done-today |
    ran | busy | failed. `conn`: a connection the caller keeps open (the loop reuses one)."""
    own = conn is None
    conn = conn or connect(cfg.db_path)
    try:
        settings.apply(cfg, conn)
        sch = cfg.raw.get("schedule") or {}
        if not sch.get("enabled", True):
            return "off"
        now_dt = now_dt or datetime.now()
        today, hhmm = now_dt.strftime("%Y-%m-%d"), now_dt.strftime("%H:%M")
        if hhmm < sch.get("daily_time", "06:00"):
            return "waiting"
        from .setup import connected
        if not connected(cfg):
            return "not-connected"
        if get_meta(conn, "scheduler_last_day") == today:
            return "done-today"
        set_meta(conn, "scheduler_last_day", today)
        log.info(kv("scheduler.fire", day=today))
        try:
            run(cfg, "daily")
            return "ran"
        except JobBusy:
            # another job (e.g. one started from the web page) is running: today's run has not
            # happened yet, so the next tick tries again
            set_meta(conn, "scheduler_last_day", None)
            log.info(kv("scheduler.busy_retry", day=today))
            return "busy"
        except Exception as e:
            log.error(kv("scheduler.job_failed", error=f"{type(e).__name__}: {e}"[:500]))
            return "failed"
    finally:
        if own:
            conn.close()


def scheduler_wait(cfg, result: str, now_dt: datetime | None = None) -> float:
    """Seconds until the next check, after a tick that returned `result`."""
    if result == "busy":
        return SCHEDULER_BUSY_S
    if result == "waiting":
        now_dt = now_dt or datetime.now()
        try:
            h, m = map(int, str((cfg.raw.get("schedule") or {}).get("daily_time", "06:00")).split(":"))
            due = now_dt.replace(hour=h, minute=m, second=0, microsecond=0)
        except ValueError:
            return SCHEDULER_IDLE_S
        # +1 s: land inside the scheduled minute, not a hair before it
        return min(SCHEDULER_IDLE_S, max(1.0, (due - now_dt).total_seconds() + 1))
    return SCHEDULER_IDLE_S


def scheduler_loop(cfg, stop: threading.Event) -> None:
    """Runs `daily` once per day at schedule.daily_time (local time of the container/host).
    Keeps one database connection; reopens it only after an error."""
    log.info(kv("scheduler.start"))
    conn = None
    wait = 1.0                     # first check right after start (a run missed while stopped)
    try:
        while not stop.wait(wait):
            try:
                conn = conn or connect(cfg.db_path)
                res = scheduler_tick(cfg, conn=conn)
                wait = scheduler_wait(cfg, res)
            except Exception as e:
                log.error(kv("scheduler.error", error=str(e)[:300]))
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass
                conn = None
                wait = SCHEDULER_BUSY_S
    finally:
        if conn is not None:
            conn.close()
