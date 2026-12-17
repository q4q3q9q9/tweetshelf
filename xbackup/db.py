from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = Path(__file__).with_name("schema.sql")


def now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _utc_of_local(dt: datetime) -> str:
    """A naive local wall-clock time as a UTC string comparable with stored timestamps."""
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")


def local_day_start_utc(at: datetime | None = None) -> str:
    """Start of the local calendar day (TZ of the host / container), in UTC. Daily limits and
    'today' figures use the local day, like the schedule does."""
    d = (at or datetime.now()).date()
    return _utc_of_local(datetime(d.year, d.month, d.day))


def local_month_start_utc(at: datetime | None = None) -> str:
    d = (at or datetime.now()).date()
    return _utc_of_local(datetime(d.year, d.month, 1))


def connect(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path, timeout=30, isolation_level=None)  # autocommit; use tx()
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 30000")
    conn.executescript(SCHEMA.read_text(encoding="utf-8"))
    _migrate(conn)
    return conn


# columns added after the first schema version: (table, column, type)
_ADDED = [
    ("tweets", "partial", "INTEGER NOT NULL DEFAULT 0"),   # 1 = text only, from the archive's like.js
    ("api_calls", "duration_ms", "INTEGER"), ("api_calls", "params_json", "TEXT"),
    ("api_calls", "summary_json", "TEXT"), ("api_calls", "rate_remaining", "TEXT"),
    ("api_calls", "error_body", "TEXT"),
    ("watch_users", "backfill_mode", "TEXT"), ("watch_users", "backfill_value", "INTEGER"),
    ("watch_users", "backfill_done", "INTEGER NOT NULL DEFAULT 0"),
    ("media", "skip_reason", "TEXT"),
    ("x_folders", "listed_to_end", "INTEGER NOT NULL DEFAULT 0"),
    ("tweet_x_folders", "fetch_state", "TEXT"),
    ("bookmarks", "origin", "TEXT"),
    ("bookmarks", "pending", "INTEGER NOT NULL DEFAULT 0"),
    ("pending_payloads", "progress", "TEXT"),
    ("api_calls", "owner", "TEXT"), ("api_calls", "stage", "TEXT"),
    ("watch_users", "backfill_progress", "INTEGER NOT NULL DEFAULT 0"),
    # posts the backfill kept (the account's settings); NULL = counted by an older version
    ("watch_users", "backfill_kept", "INTEGER"),
    # 1 = an older version ended this "last N" short (it counted skipped quotes): shown in the
    # account list so the user can re-apply it after seeing the cost
    ("watch_users", "backfill_check", "INTEGER NOT NULL DEFAULT 0"),
]


def _migrate(conn) -> None:
    # user_coverage gained a `filters` column that is part of its primary key: rebuild it
    cols = {r[1] for r in conn.execute("PRAGMA table_info(user_coverage)")}
    if cols and "filters" not in cols:
        conn.executescript("""
            BEGIN;
            ALTER TABLE user_coverage RENAME TO user_coverage_old;
            CREATE TABLE user_coverage (
              user_id TEXT NOT NULL REFERENCES users(user_id), filters TEXT NOT NULL DEFAULT '',
              from_id TEXT NOT NULL, to_id TEXT NOT NULL, complete_to_start INTEGER NOT NULL DEFAULT 0,
              PRIMARY KEY (user_id, filters, from_id));
            INSERT INTO user_coverage(user_id,filters,from_id,to_id,complete_to_start)
              SELECT c.user_id,
                     'rt' || COALESCE(w.include_retweets,0) || 're' || COALESCE(w.include_replies,0) || 'q' || COALESCE(w.keep_quotes,1),
                     c.from_id, c.to_id, c.complete_to_start
              FROM user_coverage_old c LEFT JOIN watch_users w USING(user_id);
            DROP TABLE user_coverage_old;
            COMMIT;""")
    # tweet_sources gained the 'like' / 'mine' sources (a CHECK constraint): rebuild it
    sql = (conn.execute("SELECT sql FROM sqlite_master WHERE name='tweet_sources'").fetchone() or [""])[0] or ""
    if sql and "'like'" not in sql:
        conn.executescript("""
            BEGIN;
            ALTER TABLE tweet_sources RENAME TO tweet_sources_old;
            CREATE TABLE tweet_sources (
              tweet_id TEXT NOT NULL REFERENCES tweets(tweet_id) ON DELETE CASCADE,
              source TEXT NOT NULL CHECK (source IN ('bookmark','user','manual','import','referenced','like','mine')),
              source_ref TEXT, first_seen_at TEXT NOT NULL, PRIMARY KEY (tweet_id, source));
            INSERT INTO tweet_sources SELECT tweet_id, source, source_ref, first_seen_at FROM tweet_sources_old;
            DROP TABLE tweet_sources_old;
            COMMIT;""")
    # backfill_check exists only in databases a review-branch build (82eaa79..15b5f6e) opened
    review_build = "backfill_check" in {r[1] for r in conn.execute("PRAGMA table_info(watch_users)")}
    for table, col, typ in _ADDED:
        cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
        if col not in cols:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {typ}")
    _init_backfill_kept(conn, review_build)
    _unescape_stored_text(conn)


def _short(w, kept: int | None) -> bool:
    """backfill_check for an upgraded account (the user confirms before anything is read):
    * a finished "last N" an older version stopped once it had *read* N (skipped quotes
      included) with fewer kept -- reading fewer than N means X had no more posts: complete;
    * an unfinished "last N" whose kept count could not be recovered (kept is None; other modes
      do not use the count)."""
    if kept is None:
        if not w["backfill_done"]:
            return w["backfill_mode"] == "count"
        kept = -1                       # finished, count unknown: short if the old quota was read
    want = int(w["backfill_value"] or 0)
    return bool(w["backfill_mode"] == "count" and w["backfill_done"] and not w["keep_quotes"]
                and kept < want and int(w["backfill_progress"] or 0) >= want)


def _init_backfill_kept(conn, review_build: bool = False) -> None:
    """Accounts archived by a version without backfill_kept: count what their backfill kept
    before any run adds to it, and flag a "last N" that an older version ended short."""
    from .watch import legacy_kept
    for w in conn.execute("SELECT * FROM watch_users WHERE backfill_kept IS NULL").fetchall():
        n = legacy_kept(conn, w)
        conn.execute("UPDATE watch_users SET backfill_kept=?, backfill_check=? WHERE user_id=?",
                     (n or 0, int(_short(w, n)), w["user_id"]))
    if get_meta(conn, "backfill_kept_fix") != "2":
        # once, and only for databases a review-branch build opened (never released): earlier
        # versions of this migration left wrong counts -- stashed pages skipped (stored later or
        # not), deleted posts counted, runs that simply reached the end flagged. Count those
        # accounts again from what their backfill holds now (stored + stashed below the start
        # point that the current settings keep, deleted posts excluded, never more than read)
        # and keep a flag only where the run is still short by that count. Databases coming
        # from a release were counted once just above and are not touched again.
        for w in (conn.execute("SELECT * FROM watch_users").fetchall() if review_build else []):
            n = legacy_kept(conn, w)
            conn.execute("UPDATE watch_users SET backfill_kept=?, backfill_check=? WHERE user_id=?",
                         (n or 0, int(_short(w, n) and (bool(w["backfill_check"]) or n is None)), w["user_id"]))
        set_meta(conn, "backfill_kept_fix", 2)


def _unescape_stored_text(conn) -> None:
    """One-off: post text stored before ingest decoded X's &amp; / &lt; / &gt;."""
    if get_meta(conn, "text_unescaped") == "1":
        return
    from .ingest import unescape_x
    with tx(conn):
        if get_meta(conn, "text_unescaped") == "1":      # another connection did it meanwhile
            return
        rows = conn.execute("""SELECT rowid, text FROM tweets
                               WHERE text LIKE '%&amp;%' OR text LIKE '%&lt;%' OR text LIKE '%&gt;%'""").fetchall()
        for r in rows:
            conn.execute("UPDATE tweets SET text=? WHERE rowid=?", (unescape_x(r["text"]), r["rowid"]))  # FTS follows via trigger
        set_meta(conn, "text_unescaped", 1)


class tx:
    """with tx(conn): ...  -> BEGIN IMMEDIATE / COMMIT / ROLLBACK"""

    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn

    def __enter__(self):
        self.conn.execute("BEGIN IMMEDIATE")
        return self.conn

    def __exit__(self, exc_type, *_):
        self.conn.execute("ROLLBACK" if exc_type else "COMMIT")
        return False


def get_meta(conn, key: str, default=None):
    row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def set_meta(conn, key: str, value) -> None:
    conn.execute(
        "INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, None if value is None else str(value)),
    )
