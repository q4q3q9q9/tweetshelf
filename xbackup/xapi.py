"""X API v2 client: OAuth2 user-token refresh, cost logging, budget gates, rate limits."""
from __future__ import annotations

import fcntl
import json
import os
import socket
import threading
import uuid
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx

from .config import Config
from .db import get_meta, local_day_start_utc, local_month_start_utc, now, set_meta, tx
from .log import kv, log, payload_summary, safe_params

API = "https://api.x.com"
TOKEN_URL = f"{API}/2/oauth2/token"

TWEET_FIELDS = ("id,text,author_id,created_at,lang,conversation_id,referenced_tweets,"
                "attachments,entities,note_tweet,possibly_sensitive,public_metrics,"
                "in_reply_to_user_id")
# Only media is expanded. Authors and referenced posts are NOT expanded because X bills every
# expanded user ($0.010) / post ($0.005) even when we already have it; ingest.resolve() looks up
# only the ones missing locally.
EXPANSIONS = "attachments.media_keys"
MEDIA_FIELDS = "media_key,type,url,preview_image_url,variants,width,height,duration_ms,alt_text"
USER_FIELDS = ("id,name,username,description,profile_image_url,created_at,public_metrics,"
               "location,url,protected,entities")

TWEET_PARAMS = {
    "tweet.fields": TWEET_FIELDS,
    "expansions": EXPANSIONS,
    "media.fields": MEDIA_FIELDS,
    "user.fields": USER_FIELDS,
}


# identifies this process in api_calls bookings, so bookings left by a process that died can be
# told apart from requests that are genuinely still running
PROCESS_TAG = f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"


_HELD_LOCKS: dict[str, int] = {}
_HELD_LOCKS_GUARD = threading.Lock()


def _lock_path(run_dir, tag: str):
    return run_dir / (tag.replace(":", "_").replace("/", "_") + ".lock")


def hold_process_lock(run_dir) -> None:
    """Every process that books requests holds data/run/<its tag>.lock for its whole life.
    The kernel drops the lock when the process ends (crash, kill, container recreated), so
    others can tell a dead owner from a live one even if the hostname changed in between."""
    key = str(run_dir)
    with _HELD_LOCKS_GUARD:          # threads of this process share one lock file
        if key in _HELD_LOCKS:
            return
        run_dir.mkdir(parents=True, exist_ok=True)
        fd = os.open(_lock_path(run_dir, PROCESS_TAG), os.O_RDWR | os.O_CREAT, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        _HELD_LOCKS[key] = fd


def _process_alive(tag: str | None, run_dir) -> bool:
    if tag == PROCESS_TAG:
        return True
    if not tag or run_dir is None:
        return False                 # bookings from before tags existed: owner is gone
    path = _lock_path(run_dir, tag)
    try:
        fd = os.open(path, os.O_RDWR)
    except FileNotFoundError:
        return False                 # owner never took (or already cleaned up) its lock
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return True                  # still held: the owner is running
    finally:
        os.close(fd)
    try:
        path.unlink()                # owner is gone: tidy its lock file
    except FileNotFoundError:
        pass
    return False


def release_orphans(conn, run_dir=None) -> int:
    """Bookings whose process died: never sent -> released; sent with unknown outcome -> kept
    at their worst-case cost and marked unknown (status -1) for reconciliation."""
    n = 0
    alive: dict[str, bool] = {}
    for r in conn.execute("SELECT id, owner, stage FROM api_calls WHERE http_status IS NULL").fetchall():
        if r["owner"] not in alive:
            alive[r["owner"]] = _process_alive(r["owner"], run_dir)
        if alive[r["owner"]]:
            continue
        if r["stage"] == "sent":
            conn.execute("UPDATE api_calls SET http_status=-1, error_body=? WHERE id=? AND http_status IS NULL",
                         ("process stopped after sending; outcome unknown (worst case kept)", r["id"]))
        else:
            conn.execute("UPDATE api_calls SET http_status=0, est_cost_usd=0 WHERE id=? AND http_status IS NULL",
                         (r["id"],))
        n += 1
    if n:
        log.warning(kv("budget.orphans_released", count=n))
    return n


def spending(conn) -> dict:
    """Estimated spend: total, this local day, this local month (bookings in flight included)."""
    r = conn.execute(
        """SELECT COALESCE(SUM(est_cost_usd),0),
                  COALESCE(SUM(CASE WHEN called_at >= ? THEN est_cost_usd END),0),
                  COALESCE(SUM(CASE WHEN called_at >= ? THEN est_cost_usd END),0) FROM api_calls""",
        (local_day_start_utc(), local_month_start_utc())).fetchone()
    return {"total": r[0], "today": r[1], "month": r[2]}


class XApiError(RuntimeError):
    def __init__(self, status: int, body: str, where: str = "api"):
        from .setup import explain
        self.hint = explain(status, body, where)
        super().__init__(f"X API HTTP {status}: {body[:500]}" + (f" —— {self.hint}" if self.hint else ""))
        self.status = status
        self.body = body


class CursorRejected(RuntimeError):
    """X refused a saved paging cursor (pagination_token / next_token): expired or invalid.
    Raised only for the paged request that carried the cursor, never for follow-up lookups."""


def cursor_rejected(e: Exception, token: str | None) -> bool:
    """True when a 400 answers a request that carried `token` and X names the cursor as the
    bad parameter. Other 400s (bad fields, bad ids, ...) are real errors."""
    if not token or not isinstance(e, XApiError) or e.status != 400:
        return False
    body = e.body or ""
    return "pagination_token" in body or "next_token" in body


def paged_get(cli, path: str, params: dict, token: str | None, **kw) -> dict:
    """cli.get for a paged list; a rejected cursor becomes CursorRejected."""
    try:
        return cli.get(path, params, **kw)
    except XApiError as e:
        if cursor_rejected(e, token):
            raise CursorRejected(str(e)) from e
        raise


class BudgetHalt(RuntimeError):
    """persist=True: a lasting stop (total budget / balance floor) that needs `xb resume`;
    the caller records it after any open transaction is rolled back."""

    def __init__(self, msg: str, persist: bool = False):
        super().__init__(msg)
        self.persist = persist


class TokenStore:
    """Persists rotating OAuth2 tokens in data/secrets/tokens.json (chmod 600)."""

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.path = cfg.secrets_dir / "tokens.json"
        cfg.secrets_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(cfg.secrets_dir, 0o700)
        if self.path.exists():
            self.data = json.loads(self.path.read_text())
        else:  # seed from KEYS
            self.data = {
                "access_token": cfg.keys.get("access_token"),
                "refresh_token": cfg.keys.get("refresh_token"),
                "expires_at": None,
                "source": "KEYS",
            }
            self.save()

    def reload(self) -> None:
        if self.path.exists():
            self.data = json.loads(self.path.read_text())

    @contextmanager
    def lock(self):
        """Exclusive lock shared by every thread and process using this data dir, so only one
        of them rotates the refresh token at a time."""
        with open(self.path.with_suffix(".lock"), "a") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fh, fcntl.LOCK_UN)

    def replace_tokens(self, j: dict, source: str) -> None:
        """Store a token endpoint response (caller holds the lock)."""
        self.data.update(
            access_token=j["access_token"],
            refresh_token=j.get("refresh_token", self.data.get("refresh_token")),
            expires_at=(datetime.now(timezone.utc) + timedelta(seconds=int(j.get("expires_in", 7200)))).isoformat(),
            scope=j.get("scope"),
            source=source,
            refreshed_at=now(),
        )
        self.save()

    def save(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=2))
        os.chmod(tmp, 0o600)
        tmp.replace(self.path)

    @property
    def access_token(self) -> str | None:
        return self.data.get("access_token")

    def expiring(self) -> bool:
        exp = self.data.get("expires_at")
        if not exp:
            return False
        return datetime.fromisoformat(exp) - datetime.now(timezone.utc) < timedelta(minutes=5)


class XClient:
    def __init__(self, cfg: Config, conn, job_key: str | None = None):
        self.cfg = cfg
        self.conn = conn
        self.job_key = job_key
        self.tokens = TokenStore(cfg)
        self.http = httpx.Client(proxy=cfg.proxy, timeout=30, headers={"User-Agent": "xbackup/0.1"})
        self.run_dir = cfg.data_dir / "run"
        hold_process_lock(self.run_dir)
        self.prices = cfg["prices"]
        self._me: str | None = None
        self._bal: float | None = None          # last live balance seen by this client
        self._bal_call_id = 0                   # api_calls id at that moment
        self._bal_inflight: list[int] = []       # requests still unanswered at that moment
        # longest wait on a 429 before giving up; requests made from a web page lower it so the
        # page gets an answer instead of hanging for up to 16 minutes
        self.max_wait_s = 16 * 60

    def close(self) -> None:
        self.http.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()
        return False

    # ------------------------------------------------------------- auth
    def refresh(self, used_token: str | None = None) -> None:
        """Refresh the access token. `used_token` is the token that just failed / is expiring:
        if another thread or process already replaced it, adopt theirs instead of spending
        our (now rotated-out) refresh token."""
        with self.tokens.lock():
            self.tokens.reload()
            if used_token and self.tokens.access_token != used_token and not self.tokens.expiring():
                log.info(kv("token.adopted", reason="refreshed elsewhere"))
                return
            rt = self.tokens.data.get("refresh_token")
            cid, secret = self.cfg.keys.get("client_id"), self.cfg.keys.get("client_secret")
            if not rt or not cid:
                why = "还没连接 X：先到「连接 X」页填开发者凭据并授权"
                self._token_failed(why)
                raise XApiError(401, why, "setup")
            auth = (cid, secret) if secret else None
            data = {"grant_type": "refresh_token", "refresh_token": rt}
            if not secret:
                data["client_id"] = cid
            r = self.http.post(TOKEN_URL, data=data, auth=auth)
            if r.status_code != 200:
                log.error(kv("token.refresh_failed", status=r.status_code, body=r.text[:500]))
                err = XApiError(r.status_code, "token refresh failed: " + r.text, "refresh")
                self._token_failed(f"HTTP {r.status_code}: {r.text[:200]}" + (f" —— {err.hint}" if err.hint else ""))
                raise err
            self.tokens.replace_tokens(r.json(), "refresh")
        set_meta(self.conn, "token_error", None)
        log.info(kv("token.refreshed", expires_at=self.tokens.data["expires_at"],
                    scope=self.tokens.data.get("scope")))

    def _token_failed(self, why: str) -> None:
        try:
            set_meta(self.conn, "token_error", why)
        except Exception:
            pass

    # ------------------------------------------------------------- budget
    def spent_total(self) -> float:
        return self.conn.execute("SELECT COALESCE(SUM(est_cost_usd),0) FROM api_calls").fetchone()[0]

    def spent_today(self) -> float:
        """Since local midnight (the daily limit follows the local day, like the schedule)."""
        return spending(self.conn)["today"]

    def halt(self, reason: str) -> None:
        self._record_halt(reason)
        raise BudgetHalt(reason)

    def _record_halt(self, reason: str) -> None:
        log.error(kv("budget.halt", reason=reason))
        set_meta(self.conn, "halted", reason)
        set_meta(self.conn, "halted_at", now())

    # worst-case resources a request can bill, per returned item, by pricing class
    MEDIA_PER_POST_MAX = 4

    def _item_worst(self, kind: str) -> float:
        p = self.prices
        media = p.get("media_read", 0) * self.MEDIA_PER_POST_MAX
        return {"owned": p["owned_read"] + media, "post": p["post_read"] + media,
                "mine": p.get("mine_read", p["post_read"]) + media,
                "user": p["user_read"], "folder": p.get("folder_read", 0),
                "following": p.get("following_read", p["user_read"]), "free": 0.0}[kind]

    def batch_size(self, kind: str, want: int = 100) -> int:
        """How many items a by-id lookup may request so its worst case still fits the gates."""
        unit = self._item_worst(kind)
        if unit <= 0:
            return want
        room, _ = self.headroom()
        return max(1, min(want, int(max(room, 0) // unit)))

    def _totals(self) -> tuple[float, float, float]:
        """(all spending incl. bookings, bookings still in flight, today's spending) from one
        statement, i.e. one consistent snapshot. 'Today' is the local calendar day."""
        day = local_day_start_utc()
        r = self.conn.execute(
            """SELECT COALESCE(SUM(est_cost_usd),0),
                      COALESCE(SUM(CASE WHEN http_status IS NULL THEN est_cost_usd END),0),
                      COALESCE(SUM(CASE WHEN called_at >= ? THEN est_cost_usd END),0)
               FROM api_calls""", (day,)).fetchone()
        return r[0], r[1], r[2]

    def _inflight(self) -> float:
        """Worst-case bookings of requests that have not been answered yet."""
        return self._totals()[1]

    def headroom(self, include_inflight: bool = True) -> tuple[float, str]:
        """(dollars that may still be spent, which gate binds): total | daily | balance | none.
        include_inflight=False answers "would we be over even without the bookings of requests
        still in flight?" - used to tell a lasting stop from a momentary one."""
        b = self.cfg["budget"]
        total, inflight, today = self._totals()
        pending = 0.0 if include_inflight else inflight
        rooms = []
        if b.get("total_usd"):
            rooms.append((b["total_usd"] - total + pending, "total"))
        if b.get("daily_usd"):
            rooms.append((b["daily_usd"] - today + pending, "daily"))
        if self._bal is not None:
            # Spending the balance snapshot may not show yet: everything booked after it, plus
            # requests that were still in flight when it was taken.
            since = self.conn.execute(
                f"""SELECT COALESCE(SUM(est_cost_usd),0) FROM api_calls
                    WHERE id>? OR id IN ({",".join("?" * len(self._bal_inflight)) or "NULL"})""",
                (self._bal_call_id, *self._bal_inflight)).fetchone()[0]
            if not include_inflight:
                since -= self.conn.execute(
                    "SELECT COALESCE(SUM(est_cost_usd),0) FROM api_calls WHERE http_status IS NULL").fetchone()[0]
            rooms.append((self._bal - since - (b.get("min_balance_usd") or 0), "balance"))
        return min(rooms) if rooms else (float("inf"), "none")

    def check_budget(self, params: dict | None = None, kind: str = "free") -> float:
        """Refuse a request whose worst case would cross a gate. When the request has a page
        size, shrink it to what still fits instead (mutates params['max_results'])."""
        reason = get_meta(self.conn, "halted")
        if reason:
            raise BudgetHalt(f"halted earlier: {reason} (run `xb resume`)")
        b = self.cfg["budget"]
        release_orphans(self.conn, self.run_dir)
        total, inflight, today = self._totals()
        if b.get("total_usd") and total - inflight >= b["total_usd"]:
            raise BudgetHalt(f"total budget ${b['total_usd']} reached", persist=True)
        if b.get("total_usd") and total >= b["total_usd"]:
            raise BudgetHalt("累计上限暂时被进行中的请求占满，稍后重试")
        if b.get("daily_usd") and today >= b["daily_usd"]:
            raise BudgetHalt(f"daily budget ${b['daily_usd']} reached; will retry tomorrow")
        unit = self._item_worst(kind)
        if unit <= 0:
            return 0.0
        if (b.get("min_balance_usd") or 0) > 0 and self._bal is None:
            # a floor is set but the balance could not be read: do not spend blind
            raise BudgetHalt("余额查不到（余额接口出错或缺少 Bearer Token），设了余额下限时暂停付费请求，稍后会重试")
        room, gate = self.headroom()
        params = params if params is not None else {}
        n = int(params.get("max_results") or len(str(params.get("ids") or "x").split(",")))
        if unit * n <= room:
            return unit * n
        fits = int(max(room, 0) // unit)
        path_ = str(params.get("_path", ""))
        lowest = (10 if path_.endswith("/search/all") else
                  5 if path_.endswith("/tweets") and "/users/" in path_ else 1)    # X's page minimums
        if "max_results" in params and fits >= lowest:
            log.info(kv("budget.shrink_page", requested=n, allowed=fits, room=round(room, 4), gate=gate))
            params["max_results"] = fits
            return unit * fits
        names = {"total": "累计花费上限", "daily": "今天的花费上限", "balance": "余额下限"}
        msg = (f"{names.get(gate, gate)}只剩 ${max(room, 0):.3f}，不够下一次请求（最多 ${unit * lowest:.3f}）")
        if gate == "daily":
            raise BudgetHalt(msg + "；明天会继续")
        # lasting stop only when settled spending alone leaves no room; if other requests'
        # bookings are what fills it, wait for them to settle instead
        room_settled, _ = self.headroom(include_inflight=False)
        if room_settled >= unit * lowest:
            raise BudgetHalt(msg + "（有请求正在进行，稍后重试）")
        raise BudgetHalt(msg, persist=True)

    def balance(self, record: bool = True) -> float | None:
        bt = self.cfg.keys.get("bearer_token")
        if not bt:
            return None
        # Boundary taken *before* the request: anything settling while X computes the balance
        # is counted as not yet reflected in it (conservative: may count a cost twice, never zero times).
        boundary = self.conn.execute("SELECT COALESCE(MAX(id),0) FROM api_calls").fetchone()[0]
        inflight = [r_[0] for r_ in self.conn.execute("SELECT id FROM api_calls WHERE http_status IS NULL")]
        r = self.http.get(f"{API}/2/usage/credits", headers={"Authorization": f"Bearer {bt}"})
        if r.status_code != 200:
            return None
        d = r.json().get("data", {})
        total = float(d.get("total_balance", 0))
        log.info(kv("balance", usd=total, job=self.job_key))
        if record:
            self.conn.execute(
                "INSERT INTO balance_snapshots(taken_at,total_usd,raw_json) VALUES(?,?,?)",
                (now(), total, json.dumps(d)),
            )
        self._bal = total
        self._bal_call_id = boundary
        self._bal_inflight = inflight
        return total

    def preflight(self) -> float | None:
        """Call at job start: budget gates + live balance gate."""
        try:
            self.check_budget()
        except BudgetHalt as e:
            if e.persist:
                self._record_halt(str(e))
            raise
        bal = self.balance()
        floor = self.cfg["budget"].get("min_balance_usd") or 0
        if bal is None and floor > 0:
            raise BudgetHalt("余额查不到（余额接口出错或缺少 Bearer Token），设了余额下限时暂停付费请求，稍后会重试")
        if bal is not None and bal < floor:
            self.halt(f"balance ${bal:.2f} below floor ${floor}")
        return bal

    # ------------------------------------------------------------- requests
    def _estimate(self, kind: str, j: dict) -> tuple[int, int, int, float]:
        data = j.get("data")
        n = len(data) if isinstance(data, list) else (1 if data else 0)
        inc = j.get("includes") or {}
        nu, np_ = len(inc.get("users", [])), len(inc.get("tweets", []))
        nm = len(inc.get("media", []))
        p = self.prices
        unit = {"owned": p["owned_read"], "post": p["post_read"], "user": p["user_read"],
                "mine": p.get("mine_read", p["post_read"]),
                "folder": p.get("folder_read", p["post_read"]),
                "following": p.get("following_read", p["user_read"]), "free": 0.0}[kind]
        cost = n * unit
        if p.get("bill_includes") and kind != "free":
            cost += nu * p["user_read"] + np_ * p["post_read"] + nm * p.get("media_read", 0)
        return n, nu, np_, cost

    def get(self, path: str, params: dict | None = None, *, kind: str, endpoint: str | None = None) -> dict:
        """kind: owned | post | user | folder | free  (pricing class of the primary `data`)."""
        ep = endpoint or path
        # Check the gates and book the request's worst case in one BEGIN IMMEDIATE transaction.
        # SQLite serializes writers across threads and processes, so concurrent requests (web
        # page, CLI, background job) each see the others' bookings and cannot jointly overshoot.
        try:
            with tx(self.conn):
                if params is not None:
                    params["_path"] = path
                try:
                    worst = self.check_budget(params, kind)
                finally:
                    if params is not None:
                        params.pop("_path", None)
                call_id = self.conn.execute(
                    "INSERT INTO api_calls(called_at,job_key,endpoint,est_cost_usd,summary_json,owner,stage) "
                    "VALUES(?,?,?,?,?,?,'reserved')",
                    (now(), self.job_key, ep, worst, '{"reserved": true}', PROCESS_TAG)).lastrowid
        except BudgetHalt as e:
            if e.persist:
                self._record_halt(str(e))
            raise
        try:
            return self._send(path, params, kind, ep, call_id)
        finally:
            row = self.conn.execute("SELECT stage FROM api_calls WHERE id=? AND http_status IS NULL",
                                    (call_id,)).fetchone()
            if row and row["stage"] == "sent":
                # sent, but the answer was lost (timeout, dropped connection): X may have billed
                # it, so keep the worst case and mark it unknown, like a crash after sending
                self.conn.execute("UPDATE api_calls SET http_status=-1, error_body=? WHERE id=?",
                                  ("no response after sending; outcome unknown (worst case kept)", call_id))
                log.warning(kv("api.outcome_unknown", endpoint=ep))
            elif row:
                # never reached X, or every answer was an unbilled error: release the booking
                self.conn.execute("UPDATE api_calls SET est_cost_usd=0, http_status=0 WHERE id=?", (call_id,))

    def _send(self, path: str, params: dict | None, kind: str, ep: str, call_id: int) -> dict:
        if self.tokens.expiring():
            log.info(kv("token.refresh", reason="expiring"))
            self.refresh(self.tokens.access_token)
        t0 = time.monotonic()
        for attempt in range(4):
            used = self.tokens.access_token
            # 'sent': from here on the request may reach X, so its booking is never silently
            # released; 'answered': X replied (401 / 429 / 5xx are retried and not billed)
            self.conn.execute("UPDATE api_calls SET stage='sent' WHERE id=?", (call_id,))
            try:
                r = self.http.get(f"{API}{path}", params=params, headers={"Authorization": f"Bearer {used}"})
            except (httpx.ConnectError, httpx.ConnectTimeout):
                self.conn.execute("UPDATE api_calls SET stage='reserved' WHERE id=?", (call_id,))
                raise                  # no connection was made: nothing reached X
            if r.status_code != 200:
                # an error answer (retried or raised) is not billed; a 200 stays 'sent' until its
                # cost is written below, so a crash in between keeps the worst case
                self.conn.execute("UPDATE api_calls SET stage='answered' WHERE id=?", (call_id,))
            if r.status_code == 401 and attempt == 0:
                log.warning(kv("token.refresh", reason="401", endpoint=ep))
                self.refresh(used)
                continue
            if r.status_code == 429:
                reset = int(r.headers.get("x-rate-limit-reset", time.time() + 60))
                wait = max(5, min(reset - int(time.time()) + 2, 16 * 60))
                if wait > self.max_wait_s:
                    log.warning(kv("api.rate_limited", endpoint=ep, wait_s=wait, gave_up=True))
                    raise XApiError(429, f"X 限流中，约 {wait // 60 + 1} 分钟后再试")
                log.warning(kv("api.rate_limited", endpoint=ep, sleep_s=wait))
                time.sleep(wait)
                continue
            if r.status_code >= 500 and attempt < 3:
                log.warning(kv("api.retry", endpoint=ep, status=r.status_code, attempt=attempt))
                time.sleep(5 * (attempt + 1))
                continue
            break
        ms = int((time.monotonic() - t0) * 1000)
        body = r.text
        try:
            j = r.json()
        except ValueError:
            j = {}
        n, nu, np_, cost = self._estimate(kind, j) if r.status_code == 200 else (0, 0, 0, 0.0)
        summ = payload_summary(j) if r.status_code == 200 else None
        rl = {k: r.headers.get(f"x-rate-limit-{k}") for k in ("limit", "remaining", "reset")}
        self.conn.execute(
            """UPDATE api_calls SET http_status=?, items_returned=?, includes_users=?, includes_posts=?,
               est_cost_usd=?, duration_ms=?, params_json=?, summary_json=?, rate_remaining=?, error_body=?
               WHERE id=?""",
            (r.status_code, n, nu, np_, cost, ms, json.dumps(safe_params(params)),
             json.dumps(summ) if summ else None, rl["remaining"],
             None if r.status_code == 200 else body[:2000], call_id),
        )
        log.info(kv("api.call", job=self.job_key, endpoint=ep, status=r.status_code, ms=ms,
                    params=safe_params(params), est_usd=round(cost, 4), rate=rl, result=summ))
        if r.status_code != 200:
            log.error(kv("api.error", endpoint=ep, status=r.status_code, body=body[:1000]))
            raise XApiError(r.status_code, body)
        return j

    def me(self) -> str:
        if self._me:
            return self._me
        uid = get_meta(self.conn, "my_user_id")
        if not uid:
            j = self.get("/2/users/me", {"user.fields": "username"}, kind="user", endpoint="users/me")
            uid = j["data"]["id"]
            set_meta(self.conn, "my_user_id", uid)
            set_meta(self.conn, "my_username", j["data"]["username"])
        self._me = uid
        return uid
