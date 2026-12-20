"""Offline regression tests. No network, no real X API, temp data dir.

Run:  uv run python tests/test_offline.py
"""
import json
import pathlib
import os
import sys
import tempfile
from pathlib import Path

TMP = Path(tempfile.mkdtemp())
os.environ["XB_DATA_DIR"] = str(TMP / "data")
# The example config, but with a KEYS file in the temp dir holding only a fake Client ID: the
# tests never read the real KEYS or X_* variables, and need no credentials to run.
_example = (Path(__file__).resolve().parent.parent / "config.example.yaml").read_text(encoding="utf-8")
assert "keys_file: ./KEYS" in _example
(TMP / "config.yaml").write_text(_example.replace("keys_file: ./KEYS", f"keys_file: {TMP / 'KEYS'}"), encoding="utf-8")
(TMP / "KEYS").write_text("CLIENT_ID=VGVzdENsaWVudElkMDAwMDE6MTpjaQ\n", encoding="utf-8")   # base64 'TestClientId00001:1:ci'
os.environ["XB_CONFIG"] = str(TMP / "config.yaml")
for _v in ("XB_PASSWORD", "X_CLIENT_ID", "X_CLIENT_SECRET", "X_BEARER_TOKEN"):
    os.environ.pop(_v, None)

import httpx  # noqa: E402

from xbackup import impact, media, oauth, settings, sync, web  # noqa: E402
from xbackup.config import load_config  # noqa: E402
from xbackup.db import connect, get_meta, set_meta, tx  # noqa: E402
from xbackup.ingest import upsert_user  # noqa: E402
from xbackup.xapi import BudgetHalt, TokenStore, XClient  # noqa: E402

cfg = load_config()
conn = connect(cfg.db_path)
settings.apply(cfg, conn)
results = []


def check(name, cond, info=""):
    results.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name + (f"  [{info}]" if info else ""))


def tweet(i, author="1"):
    return {"id": str(i), "text": f"t{i}", "author_id": author, "created_at": "2026-11-01T00:00:00.000Z"}


with tx(conn):
    upsert_user(conn, {"id": "1", "username": "a", "name": "A"})
set_meta(conn, "my_user_id", "999")


class FakeCli:
    """Bookmarks endpoint serving `pages` (lists of ids); optional failure on a page index."""
    def __init__(self, pages, fail_on=None, folders=None, lookups=None):
        self.pages, self.fail_on, self.calls = pages, fail_on, []
        self.folders = folders or {}
        self.lookups = lookups if lookups is not None else []
        self.job_key = None

    def me(self):
        return "999"

    def batch_size(self, kind, want=100):
        return want

    def get(self, path, params, kind, endpoint=None):
        self.calls.append((endpoint, dict(params)))
        if endpoint.split(":")[0] == "bookmarks":
            idx = int(params.get("pagination_token", "p0")[1:])
            if self.fail_on == idx:
                raise BudgetHalt("simulated stop")
            data = [tweet(i) for i in self.pages[idx]]
            meta = {"next_token": f"p{idx + 1}"} if idx + 1 < len(self.pages) else {}
            return {"data": data, "meta": meta}
        if endpoint == "bookmarks/folders":
            return {"data": [{"id": k, "name": k} for k in self.folders]}
        if endpoint == "bookmarks/folder_posts":
            fid = path.rsplit("/", 1)[1]
            return {"data": [{"id": i} for i in self.folders[fid]]}
        if endpoint == "tweets/lookup":
            ids = params["ids"].split(",")
            self.lookups.append(ids)
            return {"data": [tweet(i) for i in ids]}
        if endpoint == "users/lookup":
            return {"data": []}
        raise AssertionError(endpoint)


# ---- #6 interrupted first import resumes from the saved cursor --------------------------
pages = [list(range(1000, 1100)), list(range(1100, 1200)), list(range(1200, 1250))]
cli = FakeCli(pages, fail_on=2)
try:
    sync.sync_bookmarks(cli, conn, cfg)
except BudgetHalt:
    pass
n_after_fail = conn.execute("SELECT COUNT(*) FROM bookmarks").fetchone()[0]
cursor = conn.execute("SELECT cursor FROM sync_state WHERE job_key='bookmarks'").fetchone()["cursor"]
check("#6 pages before the failure are saved as bookmarks", n_after_fail == 200, n_after_fail)
check("#6 resume cursor stored", json.loads(cursor)["token"] == "p2", cursor)
cli2 = FakeCli(pages)
r = sync.sync_bookmarks(cli2, conn, cfg)
first_req = cli2.calls[0][1].get("pagination_token")
check("#6 next run resumes at the failed page (no re-billing)", first_req == "p2" and r["resumed"], first_req)
check("#6 import finished", get_meta(conn, "bookmarks_backfill_done") == "1" and
      conn.execute("SELECT COUNT(*) FROM bookmarks").fetchone()[0] == 250)
seqs = [r_[0] for r_ in conn.execute("SELECT seq FROM bookmarks ORDER BY CAST(tweet_id AS INTEGER)")]
check("#6 bookmark order is newest-first across the resume", all(a > b for a, b in zip(seqs, seqs[1:])))

# ---- #1 first import does not inflate the daily rate -------------------------------------
rate = impact._new_bookmarks_per_day(conn)
check("#1 rate ignores the 250-item first import", rate == impact.DEFAULT_NEW_PER_DAY, rate)
page = sync.auto_page_size(conn, 3)
check("#1 auto page size stays small after import", page <= 30, page)
# simulate 10 days of incremental history, 15/day
with tx(conn):
    for d in range(10):
        for k in range(15):
            tid = f"5{d:02d}{k:03d}"
            conn.execute("INSERT INTO tweets(tweet_id,author_id,text,created_at,raw_json,first_seen_at) VALUES(?,?,?,?,?,?)",
                         (tid, "1", "x", "2026-11-01T00:00:00.000Z", "{}", "2026-11-01T00:00:00Z"))
            conn.execute("INSERT INTO bookmarks(tweet_id,seq,bookmarked_at,is_estimated,origin) VALUES(?,?,strftime('%Y-%m-%dT%H:%M:%SZ','now',?),1,'incremental')",
                         (tid, 900000 + d * 100 + k, f"-{d}.5 days"))
rate = impact._new_bookmarks_per_day(conn)
check("#1 rate follows daily syncs only", 13 <= rate <= 17, round(rate, 2))

# incremental run: new items get higher seq than everything before
top_before = conn.execute("SELECT MAX(seq) FROM bookmarks").fetchone()[0]
cli3 = FakeCli([[2001, 2002, 1000, 1001, 1002]])
r = sync.sync_bookmarks(cli3, conn, cfg)
s2001 = conn.execute("SELECT seq, origin FROM bookmarks WHERE tweet_id='2001'").fetchone()
check("#6 incremental: new bookmarks sort above old ones", s2001["seq"] > top_before and s2001["origin"] == "incremental")
check("#6 incremental stops after 3 known", r["new"] == 2, r)

# ---- #2 folder switched skip -> download hydrates ids recorded while skipped -------------
folders = {"F": ["3001", "3002"]}
with tx(conn):
    conn.execute("INSERT INTO x_folders(folder_id,name,media_policy) VALUES('F','F','skip')")
lookups = []
sync.sync_folders(FakeCli([], folders=folders, lookups=lookups), conn, cfg)
check("#2 skip folder: ids recorded, nothing fetched", lookups == [] and
      conn.execute("SELECT COUNT(*) FROM tweet_x_folders WHERE folder_id='F'").fetchone()[0] == 2)
conn.execute("UPDATE x_folders SET media_policy='download' WHERE folder_id='F'")
lookups = []
sync.sync_folders(FakeCli([], folders=folders, lookups=lookups), conn, cfg)
check("#2 after switching to download the known ids are fetched", lookups and sorted(lookups[0]) == ["3001", "3002"], lookups)
lookups = []
sync.sync_folders(FakeCli([], folders=folders, lookups=lookups), conn, cfg)
check("#2 next check does not fetch them again", lookups == [], lookups)

# ---- #4 unknown size over the cap is remembered -----------------------------------------
def big_stream(request):
    return httpx.Response(200, content=iter([b"x" * 65536] * 400))   # ~25 MB, no content-length


http = httpx.Client(transport=httpx.MockTransport(big_stream))
try:
    media._fetch(http, "https://video.twimg.com/a.mp4", TMP / "v.mp4", max_bytes=1 << 20)
    check("#4 TooLarge raised without content-length", False)
except media.TooLarge as e:
    check("#4 TooLarge raised without content-length, size is a lower bound", e.size > (1 << 20) and not e.exact, e.size)
check("#4 no partial file left behind", not (TMP / "v.mp4").exists() and not (TMP / "v.mp4.part").exists())

# ---- #5 re-downloading a shared file does not delete it ---------------------------------
PNG = (b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15\xc4\x89"
       b"\x00\x00\x00\rIDATx\x9cc\xf8\x0f\x00\x00\x01\x01\x00\x05\x18\xd8N\x00\x00\x00\x00IEND\xaeB`\x82")
orig_client = media.httpx.Client
media.httpx.Client = lambda *a, **k: orig_client(transport=httpx.MockTransport(lambda r: httpx.Response(200, content=PNG)))
with tx(conn):
    for tid in ("7001", "7002"):
        conn.execute("INSERT INTO tweets(tweet_id,author_id,text,created_at,raw_json,first_seen_at) VALUES(?,?,?,?,?,?)",
                     (tid, "1", "x", "2026-11-02T00:00:00.000Z", "{}", "2026-11-02T00:00:00Z"))
        conn.execute("INSERT INTO tweet_sources(tweet_id,source,first_seen_at) VALUES(?,?,?)", (tid, "manual", "x"))
        conn.execute("INSERT INTO media(media_key,type,remote_url,download_status) VALUES(?,?,?,?)",
                     (f"k{tid}", "photo", f"https://pbs.twimg.com/media/{tid}.png?name=orig", "pending"))
        conn.execute("INSERT INTO tweet_media(tweet_id,media_key,position) VALUES(?,?,0)", (tid, f"k{tid}"))
media.run_media(conn, cfg)
rows = {r_["media_key"]: r_["local_path"] for r_ in conn.execute("SELECT media_key, local_path FROM media WHERE media_key IN ('k7001','k7002')")}
shared = rows["k7001"] == rows["k7002"]
check("dedup: identical images share one file", shared, rows)
owner = "k7002" if rows["k7002"].endswith("7002_0.png") else "k7001"
conn.execute("UPDATE media SET download_status='pending' WHERE media_key=?", (owner,))
media.run_media(conn, cfg)
path = conn.execute("SELECT local_path FROM media WHERE media_key=?", (owner,)).fetchone()[0]
check("#5 re-download of the shared file keeps it on disk", (cfg.data_dir / path).exists(), path)
media.httpx.Client = orig_client

# ---- #3 token refresh adopts a token rotated by someone else -----------------------------
ts = TokenStore(cfg)
with ts.lock():
    ts.data.update(access_token="OLD", refresh_token="R1", expires_at=None)
    ts.save()
a = XClient(cfg, conn)          # created before the other refresh (holds OLD in memory)
b = TokenStore(cfg)
with b.lock():
    b.reload()
    b.replace_tokens({"access_token": "NEW", "refresh_token": "R2", "expires_in": 7200}, "refresh")


def no_network(*args, **kw):
    raise AssertionError("refresh must not call X when a newer token exists")


a.http.post = no_network
a.refresh(used_token="OLD")
check("#3 stale client adopts the newer token without spending its old refresh token",
      a.tokens.access_token == "NEW" and a.tokens.data["refresh_token"] == "R2")

# ---- #3 re-authorization link and callback parsing --------------------------------------
url = oauth.start(cfg, conn)
q = httpx.URL(url).params
check("#3 authorize URL uses PKCE + offline.access", q.get("code_challenge_method") == "S256"
      and "offline.access" in q.get("scope", "") and q.get("redirect_uri") == cfg["auth"]["redirect_uri"])
state = json.loads(get_meta(conn, "oauth_pending"))["state"]
code, st = oauth.parse_callback(f"http://127.0.0.1:8765/callback?state={state}&code=abc")
check("#3 pasted callback address is parsed", code == "abc" and st == state)
try:
    oauth.finish(cfg, conn, "http://127.0.0.1:8765/callback?state=WRONG&code=abc")
    check("#3 wrong state rejected", False)
except ValueError:
    check("#3 wrong state rejected", True)

# ---- #7 / #8 / #9 via the web app -------------------------------------------------------
from fastapi.testclient import TestClient  # noqa: E402

web.ensure_password(cfg)
check("#7 password generated at startup when none is set", bool(get_meta(conn, "web_password_hash")))
app = web.create_app(cfg)
lan = TestClient(app, client=("192.168.1.20", 5000))
r_ = lan.post("/api/login", json={"password": "anything-long"})
check("#7 first visitor cannot set the password", r_.status_code == 401, r_.status_code)
docker_gw = TestClient(app, client=("172.17.0.1", 5000))
check("#8 docker gateway address is refused by default", docker_gw.get("/api/auth").status_code == 403)
set_meta(conn, "web_password_hash", web.hash_password("test-pass-123"))
check("#7 login with the real password works", lan.post("/api/login", json={"password": "test-pass-123"}).status_code == 200)
# #9: delete removes the thumbnail too
thumb = conn.execute("SELECT thumb_path FROM media WHERE media_key='k7001'").fetchone()[0]
conn.execute("UPDATE media SET local_path='media/x/solo.png', thumb_path='thumbs/x/solo.webp' WHERE media_key='k7001'")
(cfg.data_dir / "media/x").mkdir(parents=True, exist_ok=True)
(cfg.data_dir / "thumbs/x").mkdir(parents=True, exist_ok=True)
(cfg.data_dir / "media/x/solo.png").write_bytes(PNG)
(cfg.data_dir / "thumbs/x/solo.webp").write_bytes(b"w")
r_ = lan.delete("/api/tweets/7001")
check("#9 local delete removes original and thumbnail", r_.status_code == 200 and not (cfg.data_dir / "media/x/solo.png").exists()
      and not (cfg.data_dir / "thumbs/x/solo.webp").exists())


# =========================== Codex review regressions ======================================
from xbackup import jobs, watch  # noqa: E402

# ---- C1 deleting a post keeps media another post still uses --------------------------------
with tx(conn):
    for tid in ("8001", "8002"):
        conn.execute("INSERT INTO tweets(tweet_id,author_id,text,created_at,raw_json,first_seen_at) VALUES(?,?,?,?,?,?)",
                     (tid, "1", "x", "2026-11-03T00:00:00.000Z", "{}", "x"))
        conn.execute("INSERT INTO tweet_sources(tweet_id,source,first_seen_at) VALUES(?,?,?)", (tid, "manual", "x"))
    conn.execute("INSERT INTO media(media_key,type,remote_url,download_status,local_path,thumb_path) VALUES"
                 "('kshared','photo','u','done','media/s/shared.png','thumbs/s/shared.webp')")
    conn.execute("INSERT INTO tweet_media VALUES('8001','kshared',0)")
    conn.execute("INSERT INTO tweet_media VALUES('8002','kshared',0)")
(cfg.data_dir / "media/s").mkdir(parents=True, exist_ok=True)
(cfg.data_dir / "thumbs/s").mkdir(parents=True, exist_ok=True)
(cfg.data_dir / "media/s/shared.png").write_bytes(PNG)
(cfg.data_dir / "thumbs/s/shared.webp").write_bytes(b"w")
lan.delete("/api/tweets/8001")
check("C1 media shared with another post survives the delete",
      (cfg.data_dir / "media/s/shared.png").exists() and (cfg.data_dir / "thumbs/s/shared.webp").exists()
      and conn.execute("SELECT download_status FROM media WHERE media_key='kshared'").fetchone()[0] == "done")
lan.delete("/api/tweets/8002")
check("C1 last reference deleted -> file removed", not (cfg.data_dir / "media/s/shared.png").exists())


# ---- C2 'from now' starts when the account is added, not at its first sync -----------------
class TimelineCli:
    """Fake /2/users/:id/tweets honouring since_id/until_id over a fixed set of post ids."""
    def __init__(self, ids, fail_after_pages=None, page=2):
        self.ids = sorted((int(i) for i in ids), reverse=True)
        self.calls, self.fail_after, self.page, self.job_key = [], fail_after_pages, page, None

    def batch_size(self, kind, want=100):
        return want

    def get(self, path, params, kind, endpoint=None):
        if path == "/2/users" or (path.startswith("/2/users/") and not path.endswith("/tweets")):
            return {"data": []}          # author look-ups / the username check before a search
        self.calls.append(dict(params))
        if self.fail_after is not None and len(self.calls) > self.fail_after:
            raise BudgetHalt("simulated interruption")
        lo, hi = int(params.get("since_id", 0)), int(params.get("until_id", 10 ** 30))
        window = [i for i in self.ids if lo < i < hi]
        start = int(params.get("pagination_token") or params.get("next_token") or "0")
        chunk = window[start:start + self.page]
        meta = {"next_token": str(start + self.page)} if start + self.page < len(window) else {}
        if chunk:
            meta.update(newest_id=str(chunk[0]), oldest_id=str(chunk[-1]))
        return {"data": [tweet(i) for i in chunk], "meta": meta}


from datetime import datetime, timedelta, timezone  # noqa: E402

t_add = datetime.now(timezone.utc) - timedelta(hours=10)
real_snow = watch.snowflake_at
watch.snowflake_at = lambda dt: real_snow(t_add) if dt > t_add else real_snow(dt)   # "add" happened 10h ago
watch.add_watch(conn, "1", "now", None)
watch.snowflake_at = real_snow
start_id = int(conn.execute("SELECT from_id FROM user_coverage WHERE user_id='1'").fetchone()[0])
posted_after_add = [int(real_snow(t_add + timedelta(hours=h))) + 7 for h in (1, 2, 3)]
older = [int(real_snow(t_add - timedelta(days=3))) + 7]
tc = TimelineCli(posted_after_add + older)
watch.sync_user(tc, conn, cfg, "1")
got = {r[0] for r in conn.execute("SELECT tweet_id FROM tweet_sources WHERE source='user'")}
check("C2 posts between adding and the first sync are fetched", {str(i) for i in posted_after_add} <= got, len(got))
check("C2 posts before adding are not fetched (mode 'now')", str(older[0]) not in got)
check("C2 first request starts at the add-time point", int(tc.calls[0]["since_id"]) == start_id)

# ---- C4 interrupted account paging resumes without re-reading saved pages ------------------
with tx(conn):
    upsert_user(conn, {"id": "2", "username": "b", "name": "B"})
t2 = datetime.now(timezone.utc) - timedelta(days=1)
watch.snowflake_at = lambda dt: real_snow(t2) if dt > t2 else real_snow(dt)
watch.add_watch(conn, "2", "now", None)
watch.snowflake_at = real_snow
new_posts = [int(real_snow(t2 + timedelta(minutes=m))) + 7 for m in range(10, 70, 10)]   # 6 posts, 3 pages of 2
tc1 = TimelineCli(new_posts, fail_after_pages=2)
orig_tweet = tweet
tweet = lambda i, author="2": orig_tweet(i, author)   # these posts belong to account 2  # noqa: E731
try:
    watch.sync_user(tc1, conn, cfg, "2")
except BudgetHalt:
    pass
saved_first = {r[0] for r in conn.execute("SELECT tweet_id FROM tweets WHERE author_id='2'")}
check("C4 pages before the interruption are saved", len(saved_first) == 4, len(saved_first))
tc2 = TimelineCli(new_posts)
watch.sync_user(tc2, conn, cfg, "2")
asked = [c for c in tc2.calls]
first_window = asked[0]
reread = [str(i) for i in new_posts if str(i) in saved_first and
          int(first_window.get("since_id", 0)) < i < int(first_window.get("until_id", 10 ** 30))]
check("C4 retry only asks for the missing gap", not reread, first_window)
check("C4 all posts saved after the retry",
      conn.execute("SELECT COUNT(*) FROM tweets WHERE author_id='2'").fetchone()[0] == 6)
tweet = orig_tweet

# ---- C3 gates reserve the worst case of the next request -----------------------------------
gate = XClient(cfg, conn)
gate.cfg.raw["budget"] = {"total_usd": 0, "min_balance_usd": 0, "daily_usd": 1.0}
conn.execute("DELETE FROM meta WHERE key='halted'")
conn.execute("INSERT INTO api_calls(called_at,endpoint,est_cost_usd,http_status) VALUES(strftime('%Y-%m-%dT%H:%M:%SZ','now'),'x',0.99,200)")
try:
    gate.check_budget({"max_results": 100, "_path": "/2/users/1/tweets"}, "post")
    check("C3 request that could cross the daily limit is refused", False)
except BudgetHalt:
    check("C3 request that could cross the daily limit is refused", True)
conn.execute("UPDATE api_calls SET est_cost_usd=0.5 WHERE endpoint='x'")
p_ = {"max_results": 100, "_path": "/2/users/1/tweets"}
gate.check_budget(p_, "post")
check("C3 page size shrinks to what still fits", 5 <= p_["max_results"] <= 20, p_["max_results"])
gate._bal, gate._bal_call_id = 2.05, conn.execute("SELECT MAX(id) FROM api_calls").fetchone()[0]
gate.cfg.raw["budget"] = {"total_usd": 0, "min_balance_usd": 2.0, "daily_usd": 0}
try:
    gate.check_budget({"ids": ",".join(["1"] * 10)}, "post")
    check("C3 balance floor is enforced per request", False)
except BudgetHalt:
    check("C3 balance floor is enforced per request", True)
conn.execute("DELETE FROM meta WHERE key='halted'")
conn.execute("DELETE FROM api_calls WHERE endpoint='x'")
settings.apply(cfg, conn)

# ---- C5 shared media downloads if any referencing post wants it ----------------------------
with tx(conn):
    conn.execute("INSERT INTO x_folders(folder_id,name,media_policy) VALUES('S','S','skip')")
    for tid, src in (("9001", "bookmark"), ("9002", "manual")):
        conn.execute("INSERT INTO tweets(tweet_id,author_id,text,created_at,raw_json,first_seen_at) VALUES(?,?,?,?,?,?)",
                     (tid, "1", "x", "2026-11-04T00:00:00.000Z", "{}", "x"))
        conn.execute("INSERT INTO tweet_sources(tweet_id,source,first_seen_at) VALUES(?,?,?)", (tid, src, "x"))
    conn.execute("INSERT INTO tweet_x_folders(tweet_id,folder_id,position,seen_at) VALUES('9001','S',0,'x')")
    conn.execute("INSERT INTO media(media_key,type,remote_url,download_status) VALUES('kboth','photo','https://pbs.twimg.com/media/b.png?name=orig','pending')")
    conn.execute("INSERT INTO tweet_media VALUES('9001','kboth',0)")
    conn.execute("INSERT INTO tweet_media VALUES('9002','kboth',0)")
media.httpx.Client = lambda *a, **k: orig_client(transport=httpx.MockTransport(lambda r: httpx.Response(200, content=PNG)))
media.run_media(conn, cfg)
media.httpx.Client = orig_client
check("C5 media shared by a skipped bookmark and a saved post is downloaded",
      conn.execute("SELECT download_status FROM media WHERE media_key='kboth'").fetchone()[0] == "done")

# ---- C6 re-authorization keeps the old token when the identity check fails -----------------
ts = TokenStore(cfg)
with ts.lock():
    ts.reload()
    before = ts.data["access_token"]
oauth.start(cfg, conn)
state = json.loads(get_meta(conn, "oauth_pending"))["state"]


def fake_x(request):
    if request.url.path.endswith("/oauth2/token"):
        return httpx.Response(200, json={"access_token": "OTHER", "refresh_token": "R9", "expires_in": 7200})
    return httpx.Response(503, text="unavailable")


orig_oauth_client = oauth.httpx.Client
oauth.httpx.Client = lambda *a, **k: orig_oauth_client(transport=httpx.MockTransport(fake_x))
try:
    oauth.finish(cfg, conn, f"http://127.0.0.1:8765/callback?state={state}&code=c")
    check("C6 identity check failure keeps the old token", False)
except ValueError:
    ts.reload()
    check("C6 identity check failure keeps the old token", ts.data["access_token"] == before)
oauth.httpx.Client = orig_oauth_client

# ---- daily backup ---------------------------------------------------------------------------
path = jobs.backup_db(cfg)
import sqlite3  # noqa: E402
check("backup is a readable SQLite copy", sqlite3.connect(path).execute("SELECT COUNT(*) FROM tweets").fetchone()[0] >= 0)
for d in range(1, 10):
    (cfg.data_dir / "backup" / f"xb-2026010{d}.db").write_bytes(b"")
jobs.backup_db(cfg)
check("backup keeps the newest 7", len(list((cfg.data_dir / "backup").glob("xb-[0-9]*.db"))) == 7)


# =========================== Codex review round 2 ==========================================
from xbackup.sync import replay_pending  # noqa: E402

# ---- R1 interrupted daily bookmark sync does not miss the rest ----------------------------
set_meta(conn, "bookmarks_backfill_done", 1)
inc_pages = [[6101, 6102], [6103, 6104], [1000, 1001, 1002]]   # 1000.. are old, already known
try:
    sync.sync_bookmarks(FakeCli(inc_pages, fail_on=1), conn, cfg)
except BudgetHalt:
    pass
check("R1 first page of the interrupted run is saved but marked unfinished",
      conn.execute("SELECT COUNT(*) FROM bookmarks WHERE tweet_id IN ('6101','6102') AND pending=1").fetchone()[0] == 2)
r = sync.sync_bookmarks(FakeCli(inc_pages), conn, cfg)
got = {x[0]: x[1] for x in conn.execute("SELECT tweet_id, seq FROM bookmarks WHERE tweet_id IN ('6101','6102','6103','6104')")}
check("R1 retry continues past the unfinished items and saves the rest", len(got) == 4, got)
check("R1 order stays newest-first", got.get("6101", 0) > got.get("6102", 0) > got.get("6103", 0) > got.get("6104", 0))
check("R1 nothing left marked unfinished", conn.execute("SELECT COUNT(*) FROM bookmarks WHERE pending=1").fetchone()[0] == 0)


# ---- R2 a paid response survives a failure in the follow-up lookups -----------------------
class FailingResolveCli(FakeCli):
    def get(self, path, params, kind, endpoint=None):
        if endpoint == "users/lookup":
            raise BudgetHalt("simulated: author lookup refused")
        if endpoint == "tweets/lookup":
            return {"data": [tweet(i, author="77") for i in params["ids"].split(",")]}
        return super().get(path, params, kind, endpoint)


class WorkingResolveCli(FakeCli):
    def get(self, path, params, kind, endpoint=None):
        if endpoint == "users/lookup":
            return {"data": [{"id": "77", "username": "u77", "name": "U77"}]}
        return super().get(path, params, kind, endpoint)


try:
    sync.hydrate(FailingResolveCli([]), conn, ["6201"], "bookmark", as_bookmark=True)
except BudgetHalt:
    pass
check("R2 the paid page is kept while its author lookup failed",
      conn.execute("SELECT COUNT(*) FROM pending_payloads").fetchone()[0] == 1)
n = replay_pending(WorkingResolveCli([]), conn)
check("R2 next run stores it without asking X for the post again",
      n == 1 and conn.execute("SELECT COUNT(*) FROM tweets WHERE tweet_id='6201'").fetchone()[0] == 1
      and conn.execute("SELECT COUNT(*) FROM bookmarks WHERE tweet_id='6201'").fetchone()[0] == 1
      and conn.execute("SELECT COUNT(*) FROM pending_payloads").fetchone()[0] == 0)

# ---- R3 concurrent requests cannot jointly exceed the budget ------------------------------
conn.execute("DELETE FROM meta WHERE key='halted'")
budget = {"total_usd": 0, "min_balance_usd": 0, "daily_usd": 0}
A, B = XClient(cfg, connect(cfg.db_path)), XClient(cfg, connect(cfg.db_path))
worst_one = A._item_worst("post")
spent_now = A.spent_today()
for c_ in (A, B):
    c_.cfg.raw["budget"] = dict(budget, daily_usd=round(spent_now + worst_one * 1.5, 6))
inner = {}


def a_transport(request):
    # while A's request is in flight, B tries one of the same size
    try:
        B.get("/2/tweets", {"ids": "1"}, kind="post", endpoint="tweets/lookup")
        inner["b"] = "sent"
    except BudgetHalt:
        inner["b"] = "refused"
    return httpx.Response(200, json={"data": [tweet(1)]})


A.http = httpx.Client(transport=httpx.MockTransport(a_transport))
B.http = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"data": [tweet(1)]})))
A.tokens.data["access_token"] = B.tokens.data["access_token"] = "T"
A.tokens.data["expires_at"] = B.tokens.data["expires_at"] = None
A.get("/2/tweets", {"ids": "1"}, kind="post", endpoint="tweets/lookup")
check("R3 a second request during the first is refused (booking counted)", inner.get("b") == "refused", inner)
check("R3 the booking is settled to the real estimate afterwards",
      conn.execute("SELECT COUNT(*) FROM api_calls WHERE summary_json LIKE '%reserved%'").fetchone()[0] == 0)
settings.apply(cfg, conn)

# ---- R4 unknown balance blocks paid requests when a floor is set --------------------------
U = XClient(cfg, conn)
U.cfg.raw["budget"] = {"total_usd": 0, "min_balance_usd": 2.0, "daily_usd": 0}
U.balance = lambda record=True: None
try:
    U.preflight()
    check("R4 preflight stops when the balance cannot be read", False)
except BudgetHalt as e:
    check("R4 preflight stops when the balance cannot be read", not e.persist)
try:
    U.check_budget({"ids": "1"}, "post")
    check("R4 single paid request also refused", False)
except BudgetHalt:
    check("R4 single paid request also refused", True)
check("R4 free requests still allowed", U.check_budget({}, "folder") == 0.0)
settings.apply(cfg, conn)

# ---- R5 switching to all-max continues past an 'all' that already finished ----------------
with tx(conn):
    upsert_user(conn, {"id": "3", "username": "c", "name": "C"})
watch.add_watch(conn, "3", "all", None)
conn.execute("UPDATE user_coverage SET complete_to_start=1 WHERE user_id='3'")
watch.add_watch(conn, "3", "all-max", None)
tc5 = TimelineCli([])
watch.sync_user(tc5, conn, cfg, "3")
check("R5 all-max backfill runs although 'all' was complete",
      any("exclude" not in c or "replies" not in c.get("exclude", "") for c in tc5.calls if "since_id" not in c),
      [c.get("exclude") for c in tc5.calls])

# ---- R8 'last N' stores exactly N even though X pages hold at least 5 ---------------------
with tx(conn):
    upsert_user(conn, {"id": "4", "username": "d", "name": "D"})
watch.add_watch(conn, "4", "count", 1)
start4 = int(conn.execute("SELECT from_id FROM user_coverage WHERE user_id='4'").fetchone()[0])
older4 = [start4 - k * 1000 for k in range(1, 8)]
tweet = lambda i, author="4": orig_tweet(i, author)  # noqa: E731
watch.sync_user(TimelineCli(older4, page=5), conn, cfg, "4")
tweet = orig_tweet
n4 = conn.execute("SELECT COUNT(*) FROM tweets WHERE author_id='4'").fetchone()[0]
check("R8 'last 1' stores exactly 1", n4 == 1, n4)
check("R8 estimate counts the 5-post page minimum", watch.estimate(cfg, {"tweet_count": 100}, "count", 1)["max_posts"] == 5)

# ---- R6 / R7 scheduler retries when busy; backup runs even when the sync stops -------------
jobs.LOCK.acquire()
try:
    res = jobs.scheduler_tick(cfg, datetime.now().replace(hour=23, minute=59))
finally:
    jobs.LOCK.release()
check("R6 busy at the scheduled time -> not marked done, retried next tick",
      res == "busy" and get_meta(conn, "scheduler_last_day") is None, res)
sconn = connect(cfg.db_path)
res_w = jobs.scheduler_tick(cfg, datetime.now().replace(hour=0, minute=0), conn=sconn)
check("R6 tick reuses the caller's connection (left open)",
      res_w == "waiting" and sconn.execute("SELECT 1").fetchone()[0] == 1, res_w)
sconn.close()
_dt = cfg.raw.setdefault("schedule", {}).get("daily_time")
cfg.raw["schedule"]["daily_time"] = "06:00"
base = datetime(2026, 1, 1)
check("R6 waiting: wakes right at the scheduled minute",
      jobs.scheduler_wait(cfg, "waiting", base.replace(hour=5, minute=58, second=30)) == 91)
check("R6 waiting far ahead: capped, so setting changes are picked up",
      jobs.scheduler_wait(cfg, "waiting", base.replace(hour=1)) == jobs.SCHEDULER_IDLE_S)
check("R6 busy retries sooner; done-today sleeps the idle interval",
      jobs.scheduler_wait(cfg, "busy") == jobs.SCHEDULER_BUSY_S
      and jobs.scheduler_wait(cfg, "done-today") == jobs.SCHEDULER_IDLE_S)
if _dt is None:
    del cfg.raw["schedule"]["daily_time"]
else:
    cfg.raw["schedule"]["daily_time"] = _dt
for f_ in (cfg.data_dir / "backup").glob("xb-*.db"):
    f_.unlink()
set_meta(conn, "halted", "simulated stop")
try:
    jobs.run(cfg, "daily")
except BudgetHalt:
    pass
set_meta(conn, "halted", None)
check("R7 daily backup is written even though the sync stopped at a gate",
      len(list((cfg.data_dir / "backup").glob("xb-*.db"))) == 1)


# =========================== following picker + local tags =================================
from xbackup.following import sync_following  # noqa: E402


class FollowCli(FakeCli):
    def get(self, path, params, kind, endpoint=None):
        if endpoint == "users/following":
            page = int(params.get("pagination_token", "0"))
            people = [[{"id": "f1", "username": "alice", "name": "Alice", "description": "cats"},
                       {"id": "f2", "username": "bob", "name": "Bob"}],
                      [{"id": "f3", "username": "carol", "name": "Carol"}]][page]
            return {"data": people, "meta": {"next_token": "1"} if page == 0 else {}}
        return super().get(path, params, kind, endpoint)


r = sync_following(FollowCli([]), conn)
check("F1 following list synced across pages", r["following"] == 3 and
      conn.execute("SELECT COUNT(*) FROM following").fetchone()[0] == 3)
lst = lan.get("/api/following").json()
check("F1 nobody is picked by default", not any(u["watched"] for u in lst["users"]), [u["watched"] for u in lst["users"]])
pv = impact.preview(cfg, conn, {"watch_add:f1": {"mode": "count", "value": 50}, "action:following": True})
check("F2 picking an account shows its cost before saving", pv["once_usd"] > 0 and len(pv["items"]) == 2, pv["once_usd"])
r = lan.post("/api/following/apply", json={"add": ["f1", "f2"], "remove": []}).json()
check("F2 picked accounts start archiving with the default backfill", r["added"] == 2 and
      conn.execute("SELECT COUNT(*) FROM watch_users WHERE user_id IN ('f1','f2') AND enabled=1").fetchone()[0] == 2
      and conn.execute("SELECT COUNT(*) FROM user_coverage WHERE user_id='f1'").fetchone()[0] == 1)
r = lan.post("/api/following/apply", json={"add": [], "remove": ["f2"]}).json()
check("F2 unpicking stops archiving", r["removed"] == 1 and
      conn.execute("SELECT enabled FROM watch_users WHERE user_id='f2'").fetchone()[0] == 0)

# tags
r = lan.post("/api/tweets/6101/tags", json={"name": "收藏夹A"}).json()
tid_tag = r["id"]
lan.post("/api/tweets/6102/tags", json={"name": "收藏夹A"})
lan.post("/api/tweets/6102/tags", json={"id": tid_tag})            # duplicate is ignored
tags_ = lan.get("/api/tags").json()
check("T1 tagging by name creates the tag once", len([g for g in tags_ if g["name"] == "收藏夹A"]) == 1
      and [g for g in tags_ if g["name"] == "收藏夹A"][0]["count"] == 2, tags_)
items = lan.get(f"/api/tweets?view=tag&tag={tid_tag}").json()["items"]
check("T1 tag view lists exactly the tagged posts", sorted(i["id"] for i in items) == ["6101", "6102"])
check("T1 posts carry their tags", all(any(g["id"] == tid_tag for g in i["tags"]) for i in items))
lan.post("/api/tags", json={"name": "其他"})
check("T2 renaming onto an existing name is refused", lan.patch(f"/api/tags/{tid_tag}", json={"name": "其他"}).status_code == 409)
check("T2 rename works", lan.patch(f"/api/tags/{tid_tag}", json={"name": "精选"}).status_code == 200)
lan.delete(f"/api/tweets/6101/tags/{tid_tag}")
check("T3 untag removes only the link", conn.execute("SELECT COUNT(*) FROM tweet_folders WHERE folder_id=?", (tid_tag,)).fetchone()[0] == 1
      and conn.execute("SELECT COUNT(*) FROM tweets WHERE tweet_id='6101'").fetchone()[0] == 1)
lan.delete(f"/api/tags/{tid_tag}")
check("T3 deleting a tag keeps the posts", conn.execute("SELECT COUNT(*) FROM folders WHERE folder_id=?", (tid_tag,)).fetchone()[0] == 0
      and conn.execute("SELECT COUNT(*) FROM tweets WHERE tweet_id='6102'").fetchone()[0] == 1)


# =========================== Codex review round 3 ==========================================
# ---- Q1 a daily sync cut short continues from its saved page next time --------------------
conn.execute("DELETE FROM meta WHERE key IN ('halted','bookmarks_inc_resume')")
pages_q1 = [[7101, 7102], [7103, 7104], [1000, 1001, 1002]]
try:
    sync.sync_bookmarks(FakeCli(pages_q1, fail_on=1), conn, cfg)
except BudgetHalt:
    pass
check("Q1 resume point saved when the daily run stops", json.loads(get_meta(conn, "bookmarks_inc_resume") or "{}").get("token") == "p1")
cq = FakeCli(pages_q1)
sync.sync_bookmarks(cq, conn, cfg)
first_tok = cq.calls[0][1].get("pagination_token")
check("Q1 next run starts at the saved page, not page 1 again", first_tok == "p1", first_tok)
got = {x[0] for x in conn.execute("SELECT tweet_id FROM bookmarks WHERE tweet_id IN ('7101','7102','7103','7104')")}
check("Q1 all bookmarks of the interrupted run end up saved", len(got) == 4 and
      conn.execute("SELECT COUNT(*) FROM bookmarks WHERE pending=1").fetchone()[0] == 0, got)

# ---- Q2 requests in flight when the balance was read still count against the floor --------
Q = XClient(cfg, connect(cfg.db_path))
Q.cfg.raw["budget"] = {"total_usd": 0, "min_balance_usd": 2.0, "daily_usd": 0}
from xbackup.xapi import PROCESS_TAG  # noqa: E402
inflight_id = conn.execute("INSERT INTO api_calls(called_at,endpoint,est_cost_usd,owner,stage) VALUES(?,?,?,?,'sent')",
                           ("2026-01-01T00:00:00Z", "inflight", Q._item_worst("post"), PROCESS_TAG)).lastrowid
Q.http = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"data": {"total_balance": 2.03}})))
Q.cfg.keys["bearer_token"] = "x"
Q.balance(record=False)
try:
    Q.check_budget({"ids": "1"}, "post")
    check("Q2 a request still in flight at the balance read is counted", False)
except BudgetHalt:
    check("Q2 a request still in flight at the balance read is counted", True)

# ---- Q4 a gate filled only by in-flight bookings pauses instead of halting for good --------
Q.cfg.raw["budget"] = {"total_usd": round(Q.spent_total() - Q._item_worst("post") + 0.03, 6), "min_balance_usd": 0, "daily_usd": 0}
Q._bal = None
conn.execute("DELETE FROM meta WHERE key='halted'")
try:
    Q.get("/2/tweets", {"ids": "1"}, kind="post", endpoint="tweets/lookup")
    check("Q4 in-flight booking -> temporary pause", False)
except BudgetHalt as e:
    check("Q4 in-flight booking -> temporary pause, no lasting halt", not e.persist and get_meta(conn, "halted") is None, str(e))
conn.execute("DELETE FROM api_calls WHERE id=?", (inflight_id,))
settings.apply(cfg, conn)


# ---- Q3 a stashed page carries its progress: the rerun does not request it again ----------
class ImportCli(FakeCli):
    """first import of 2 pages; author lookups fail until `ok` is set."""
    ok = False

    def get(self, path, params, kind, endpoint=None):
        if endpoint == "users/lookup":
            if not ImportCli.ok:
                raise BudgetHalt("simulated: author lookup refused")
            return {"data": [{"id": "88", "username": "u88", "name": "U88"}]}
        r = super().get(path, params, kind, endpoint)
        for t in r.get("data") or []:
            t["author_id"] = "88"
        return r


set_meta(conn, "bookmarks_backfill_done", 0)          # first import not finished yet
conn.execute("UPDATE sync_state SET cursor=NULL WHERE job_key='bookmarks'")
with tx(conn):
    conn.execute("DELETE FROM bookmarks WHERE origin='backfill'")
pages_q3 = [[7301, 7302], [7303]]
try:
    sync.sync_bookmarks(ImportCli(pages_q3), conn, cfg)
except BudgetHalt:
    pass
cur = conn.execute("SELECT cursor FROM sync_state WHERE job_key='bookmarks'").fetchone()["cursor"]
check("Q3 the page's progress is saved with the stashed page", cur and json.loads(cur)["token"] == "p1", cur)
ImportCli.ok = True
c3 = ImportCli(pages_q3)
replay_pending(c3, conn)
sync.sync_bookmarks(c3, conn, cfg)
toks = [c[1].get("pagination_token") for c in c3.calls if c[0].startswith("bookmarks")]
check("Q3 the rerun continues with the next page only", toks == ["p1"], toks)
seqs = dict(conn.execute("SELECT tweet_id, seq FROM bookmarks WHERE tweet_id IN ('7301','7302','7303')").fetchall())
check("Q3 replayed bookmarks keep their planned order", len(seqs) == 3 and seqs["7301"] > seqs["7302"] > seqs["7303"], seqs)

# ---- Q5 turning on replies re-fetches history under the new settings ----------------------
with tx(conn):
    upsert_user(conn, {"id": "5", "username": "e", "name": "E"})
watch.add_watch(conn, "5", "all-max", None)
conn.execute("UPDATE user_coverage SET complete_to_start=2 WHERE user_id='5'")
conn.execute("UPDATE watch_users SET backfill_done=1 WHERE user_id='5'")
conn.execute("UPDATE watch_users SET include_replies=1 WHERE user_id='5'")
t5 = TimelineCli([])
watch.sync_user(t5, conn, cfg, "5")
back = [c for c in t5.calls if "since_id" not in c]
check("Q5 history is fetched again with replies kept", back and "replies" not in back[0].get("exclude", ""),
      [c.get("exclude") for c in t5.calls])

# ---- Q6 saving posts that are already local works even when the balance check would fail ----
settings.save(conn, {"budget.min_balance_usd": 2.0})
local_id = conn.execute("SELECT tweet_id FROM tweets WHERE length(tweet_id) >= 15 LIMIT 1").fetchone()[0]
r6 = lan.post("/api/manual", json={"text": local_id})
check("Q6 local-only save needs no balance check", r6.status_code == 200 and r6.json()["already"] == [local_id],
      (r6.status_code, r6.text[:200], conn.execute("SELECT COUNT(*) FROM tweets WHERE tweet_id=?", (local_id,)).fetchone()[0]))
conn.execute("DELETE FROM settings WHERE key='budget.min_balance_usd'")
settings.apply(cfg, conn)


# ---- Q7 a following sync cut short leaves the previous list in place ----------------------
class HalfFollowCli(FollowCli):
    def get(self, path, params, kind, endpoint=None):
        if endpoint == "users/following" and params.get("pagination_token"):
            raise BudgetHalt("simulated: stopped on page 2")
        return super().get(path, params, kind, endpoint)


before_list = sorted(r_[0] for r_ in conn.execute("SELECT user_id FROM following"))
before_ts = get_meta(conn, "following_synced_at")
try:
    sync_following(HalfFollowCli([]), conn)
except BudgetHalt:
    pass
after_list = sorted(r_[0] for r_ in conn.execute("SELECT user_id FROM following"))
check("Q7 half a list never replaces the visible one", after_list == before_list and get_meta(conn, "following_synced_at") == before_ts)

# ---- Q8 estimate matches real page reads ---------------------------------------------------
check("Q8 'last 101' is estimated as 100 + 5 reads", watch.estimate(cfg, {"tweet_count": 999}, "count", 101)["max_posts"] == 105)


# =========================== Codex review round 4 ==========================================
# ---- W1 a resumed run that reached its end is settled even if the next pass fails ---------
set_meta(conn, "bookmarks_backfill_done", 1)
conn.execute("DELETE FROM meta WHERE key IN ('halted','bookmarks_inc_resume')")
pw = [[8101, 8102], [8103, 8104], [1000, 1001, 1002]]
try:
    sync.sync_bookmarks(FakeCli(pw, fail_on=1), conn, cfg)          # day 1: stops on page 2
except BudgetHalt:
    pass


class NoFreshCli(FakeCli):
    def get(self, path, params, kind, endpoint=None):
        if endpoint.startswith("bookmarks") and not params.get("pagination_token"):
            raise BudgetHalt("simulated: budget gone before the newest-page check")
        return super().get(path, params, kind, endpoint)


try:
    sync.sync_bookmarks(NoFreshCli(pw), conn, cfg)                   # day 2: resume ok, fresh pass fails
except BudgetHalt:
    pass
check("W1 bookmarks of a finished resume are no longer 'unfinished'",
      conn.execute("SELECT COUNT(*) FROM bookmarks WHERE pending=1").fetchone()[0] == 0)
c3 = FakeCli(pw)
sync.sync_bookmarks(c3, conn, cfg)                                    # day 3
toks = [c[1].get("pagination_token") for c in c3.calls]
check("W1 day 3 stops at the known bookmarks instead of re-reading the batch", "p2" not in toks, toks)

# ---- W2 a request that settles while the balance is being read is still counted -----------
Wq = XClient(cfg, connect(cfg.db_path))
Wq.cfg.raw["budget"] = {"total_usd": 0, "min_balance_usd": 2.0, "daily_usd": 0}
rid = conn.execute("INSERT INTO api_calls(called_at,endpoint,est_cost_usd,owner,stage) VALUES(?,?,?,?,'sent')",
                   ("2026-01-01T00:00:00Z", "settles-during-balance", Wq._item_worst("post"), PROCESS_TAG)).lastrowid


def credits(request):
    # the in-flight request finishes while X is computing the balance
    connect(cfg.db_path).execute("UPDATE api_calls SET http_status=200 WHERE id=?", (rid,))
    return httpx.Response(200, json={"data": {"total_balance": 2.03}})


Wq.http = httpx.Client(transport=httpx.MockTransport(credits))
Wq.cfg.keys["bearer_token"] = "x"
Wq.balance(record=False)
try:
    Wq.check_budget({"ids": "1"}, "post")
    check("W2 cost settled during the balance read still counts", False)
except BudgetHalt:
    check("W2 cost settled during the balance read still counts", True)
conn.execute("DELETE FROM api_calls WHERE id=?", (rid,))
settings.apply(cfg, conn)

# ---- W3 the CLI path also finishes stashed pages before doing anything else ----------------
import xbackup.ingest as ingest_mod  # noqa: E402
orig_bal = XClient.balance
XClient.balance = lambda self, record=True: 100.0          # healthy balance, no network
pid = ingest_mod.stash(conn, {"data": [tweet(8301)]}, "manual")
with jobs.job(cfg, conn, "cli-test") as (cli_, summary_):
    pass
XClient.balance = orig_bal
check("W3 a job entered from the CLI replays stashed pages", summary_.get("recovered_payloads") == 1 and
      conn.execute("SELECT COUNT(*) FROM tweets WHERE tweet_id='8301'").fetchone()[0] == 1)


# ---- W4 first import interrupted on its last page does not start over ----------------------
class LastPageFails(FakeCli):
    def get(self, path, params, kind, endpoint=None):
        if endpoint == "users/lookup":
            raise BudgetHalt("simulated: author lookup refused on the last page")
        r = super().get(path, params, kind, endpoint)
        if endpoint.startswith("bookmarks") and params.get("pagination_token") == "p1":
            for t in r["data"]:
                t["author_id"] = "99"              # unknown author -> lookup -> fails
        return r


set_meta(conn, "bookmarks_backfill_done", 0)
conn.execute("UPDATE sync_state SET cursor=NULL WHERE job_key='bookmarks'")
with tx(conn):
    conn.execute("DELETE FROM bookmarks WHERE origin='backfill'")
try:
    sync.sync_bookmarks(LastPageFails([[8401], [8402]]), conn, cfg)
except BudgetHalt:
    pass
check("W4 receiving the last page marks the import as received", get_meta(conn, "bookmarks_backfill_done") == "1")
c4 = FakeCli([[8401], [8402]])
class Author99(FakeCli):
    def get(self, path, params, kind, endpoint=None):
        if endpoint == "users/lookup":
            return {"data": [{"id": "99", "username": "u99", "name": "U99"}]}
        return super().get(path, params, kind, endpoint)


replay_pending(Author99([]), conn)             # what every job does first (author lookup works now)
sync.sync_bookmarks(c4, conn, cfg)
check("W4 the next run does not start the import over", not any(c[0] == "bookmarks:import" for c in c4.calls)
      and conn.execute("SELECT COUNT(*) FROM bookmarks WHERE tweet_id IN ('8401','8402') AND origin='backfill'").fetchone()[0] == 2,
      [c[0] for c in c4.calls])

# ---- W5 the following list continues from where the budget stopped it ----------------------
conn.execute("DELETE FROM meta WHERE key='following_cursor'")
try:
    sync_following(HalfFollowCli([]), conn)
except BudgetHalt:
    pass
check("W5 cursor kept after a partial following sync", get_meta(conn, "following_cursor") == "1")
fc = FollowCli([])
calls_before = []
orig_get = fc.get
fc.get = lambda path, params, kind, endpoint=None: (calls_before.append(dict(params)), orig_get(path, params, kind, endpoint))[1]
r = sync_following(fc, conn)
check("W5 next sync continues on page 2 and publishes the full list",
      calls_before and calls_before[0].get("pagination_token") == "1" and r["following"] == 3, (calls_before[:1], r))

# ---- W6 posts between changing the settings and the next sync are not missed ---------------
with tx(conn):
    upsert_user(conn, {"id": "6", "username": "g", "name": "G"})
watch.add_watch(conn, "6", "now", None)
lan.patch("/api/watch/6", json={"include_replies": True})
start6 = int(conn.execute("SELECT from_id FROM user_coverage WHERE user_id='6' AND filters='rt0re1q1'").fetchone()[0])
reply_after_change = start6 + 4096                                   # posted right after the change
tweet = lambda i, author="6": orig_tweet(i, author)  # noqa: E731
real_utcnow = watch._utcnow
watch._utcnow = lambda: real_utcnow() + timedelta(minutes=10)    # the next sync runs 10 minutes later
watch.sync_user(TimelineCli([reply_after_change]), conn, cfg, "6")
watch._utcnow = real_utcnow
tweet = orig_tweet
check("W6 a reply posted after enabling replies but before the sync is archived",
      conn.execute("SELECT COUNT(*) FROM tweets WHERE tweet_id=?", (str(reply_after_change),)).fetchone()[0] == 1)


# =========================== Codex review round 5 ==========================================
from xbackup import manual  # noqa: E402
from xbackup.xapi import XApiError, release_orphans  # noqa: E402
import socket  # noqa: E402


# ---- V1 retrying a single save finishes the stashed response instead of asking X again -----
class SaveCli(FakeCli):
    def get(self, path, params, kind, endpoint=None):
        self.calls.append((endpoint, dict(params)))
        if endpoint == "users/lookup":
            return {"data": [{"id": "55", "username": "u55", "name": "U55"}]}
        raise AssertionError(f"unexpected request {endpoint}")


ingest_mod.stash(conn, {"data": [tweet(9501, author="55")]}, "manual")
sc = SaveCli([])
r = r_v1 = manual.save_posts(sc, conn, ["9501"])
check("V1 retry stores the stashed post without a new post request",
      conn.execute("SELECT COUNT(*) FROM tweets WHERE tweet_id='9501'").fetchone()[0] == 1
      and not any(c[0].startswith("tweets") for c in sc.calls) and r["already"] == ["9501"], sc.calls)
check("V1 stash entry is cleared", conn.execute("SELECT COUNT(*) FROM pending_payloads").fetchone()[0] == 0)

# ---- V2 bookings left by a process that died ------------------------------------------------
dead = f"{socket.gethostname()}:999999:deadbeef"
r_res = conn.execute("INSERT INTO api_calls(called_at,endpoint,est_cost_usd,owner,stage) VALUES(?,?,?,?,'reserved')",
                     ("2026-01-02T00:00:00Z", "orphan-reserved", 5.0, dead)).lastrowid
r_sent = conn.execute("INSERT INTO api_calls(called_at,endpoint,est_cost_usd,owner,stage) VALUES(?,?,?,?,'sent')",
                      ("2026-01-02T00:00:00Z", "orphan-sent", 0.02, dead)).lastrowid
release_orphans(conn)
a_ = conn.execute("SELECT http_status, est_cost_usd FROM api_calls WHERE id=?", (r_res,)).fetchone()
b_ = conn.execute("SELECT http_status, est_cost_usd FROM api_calls WHERE id=?", (r_sent,)).fetchone()
check("V2 never-sent booking of a dead process is released", tuple(a_) == (0, 0.0), tuple(a_))
check("V2 sent-but-unknown booking keeps its worst case, marked unknown", tuple(b_) == (-1, 0.02), tuple(b_))
conn.execute("DELETE FROM api_calls WHERE id IN (?,?)", (r_res, r_sent))


# ---- V4 a rejected following cursor restarts the staging list, keeping the visible one -----
class StaleCursorCli(FollowCli):
    def get(self, path, params, kind, endpoint=None):
        if endpoint == "users/following" and params.get("pagination_token") == "stale":
            raise XApiError(400, "invalid pagination token")
        return super().get(path, params, kind, endpoint)


set_meta(conn, "following_cursor", "stale")
conn.execute("INSERT OR IGNORE INTO following_staging(user_id) VALUES('old-partial')")
r = sync_following(StaleCursorCli([]), conn)
lst = sorted(x[0] for x in conn.execute("SELECT user_id FROM following"))
check("V4 rejected cursor -> list fetched again from page 1 and published",
      r["following"] == 3 and "old-partial" not in lst and get_meta(conn, "following_cursor") is None, lst)

# =========================== Codex review round 6 ==========================================
check("V1 recovered post reported so the page starts its media download", r_v1.get("recovered") == ["9501"], r_v1)

# ---- U1 a sent request whose answer is lost keeps its booking; a failed connect releases it --
from xbackup.xapi import _lock_path, _process_alive  # noqa: E402
U = XClient(cfg, connect(cfg.db_path))
U.cfg.raw["budget"] = {"total_usd": 0, "min_balance_usd": 0, "daily_usd": 0}
U.tokens.expiring = lambda: False


def _raise(exc):
    def h(req):
        raise exc("boom", request=req)
    return h


for exc, want in ((httpx.ReadTimeout, "kept"), (httpx.ConnectError, "released")):
    U.http = httpx.Client(transport=httpx.MockTransport(_raise(exc)))
    try:
        U.get("/2/tweets", {"ids": "1"}, kind="post", endpoint=f"u1-{want}")
    except exc:
        pass
    row = conn.execute("SELECT http_status, est_cost_usd FROM api_calls WHERE endpoint=?", (f"u1-{want}",)).fetchone()
    ok = (row["http_status"] == -1 and row["est_cost_usd"] > 0) if want == "kept" else \
         (row["http_status"] == 0 and row["est_cost_usd"] == 0)
    check(f"U1 {exc.__name__}: booking {want}", ok, tuple(row))
conn.execute("DELETE FROM api_calls WHERE endpoint LIKE 'u1-%'")

# ---- U2 liveness follows the owner's lock, not its hostname ---------------------------------
other = "container-old:7:cafe0001"
fd = os.open(_lock_path(U.run_dir, other), os.O_RDWR | os.O_CREAT, 0o600)
import fcntl  # noqa: E402
fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
check("U2 owner on another hostname holding its lock counts as running", _process_alive(other, U.run_dir))
os.close(fd)                                    # the old container is gone
check("U2 owner whose lock was dropped counts as gone, whatever its hostname",
      not _process_alive(other, U.run_dir) and not _lock_path(U.run_dir, other).exists())
r_o = conn.execute("INSERT INTO api_calls(called_at,endpoint,est_cost_usd,owner,stage) VALUES(?,?,?,?,'reserved')",
                   ("2026-01-03T00:00:00Z", "u2", 9.0, other)).lastrowid
release_orphans(conn, U.run_dir)
check("U2 its never-sent booking is released", conn.execute("SELECT http_status FROM api_calls WHERE id=?", (r_o,)).fetchone()[0] == 0)
conn.execute("DELETE FROM api_calls WHERE id=?", (r_o,))


# ---- U3 a following list that keeps failing restarts once, then stops --------------------------
class Always400Cli(FollowCli):
    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.first_pages = 0

    def get(self, path, params, kind, endpoint=None):
        if endpoint == "users/following":
            if params.get("pagination_token"):
                raise XApiError(400, "invalid pagination token")
            self.first_pages += 1
            if self.first_pages > 3:
                raise AssertionError("page 1 requested again and again")
        return super().get(path, params, kind, endpoint)


set_meta(conn, "following_cursor", "stale")
a4 = Always400Cli([])
try:
    sync_following(a4, conn)
    check("U3 repeated 400 stops after one restart", False)
except XApiError:
    check("U3 repeated 400 stops after one restart", a4.first_pages == 1, a4.first_pages)
set_meta(conn, "following_cursor", None)

# =========================== Codex review round 7 ==========================================
# ---- Y1 a 200 received but not yet written down still counts after a crash ------------------
U.http = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"data": [tweet(1)]})))
orig_est = U._estimate


def crash_estimate(*a, **k):
    raise SystemExit("simulated crash before the cost is written")


U._estimate = crash_estimate
try:
    U.get("/2/tweets", {"ids": "1"}, kind="post", endpoint="y1")
except SystemExit:
    pass
U._estimate = orig_est
row = conn.execute("SELECT http_status, est_cost_usd, stage FROM api_calls WHERE endpoint='y1'").fetchone()
check("Y1 answered-with-200 but unrecorded keeps its worst case", row["http_status"] == -1 and row["est_cost_usd"] > 0, tuple(row))
conn.execute("UPDATE api_calls SET http_status=NULL, owner='gone:1:x' WHERE endpoint='y1'")
release_orphans(conn, U.run_dir)
row = conn.execute("SELECT http_status, est_cost_usd FROM api_calls WHERE endpoint='y1'").fetchone()
check("Y1 same booking left by a dead process is kept too", tuple(row)[0] == -1 and row[1] > 0, tuple(row))
conn.execute("DELETE FROM api_calls WHERE endpoint='y1'")

# ---- Y2 threads taking the process lock for the first time at once --------------------------
import threading  # noqa: E402
import xbackup.xapi as xapi_mod  # noqa: E402
fresh = pathlib.Path(tempfile.mkdtemp()) / "run"
errs = []


def take():
    try:
        xapi_mod.hold_process_lock(fresh)
    except Exception as e:      # noqa: BLE001
        errs.append(repr(e))


ths = [threading.Thread(target=take) for _ in range(16)]
[t_.start() for t_ in ths]
[t_.join() for t_ in ths]
check("Y2 concurrent first lock in one process: no thread fails", not errs, errs)

# =========================== review 2026-11-26 =============================================
from xbackup import db as db_mod, ingest as ingest_mod2, following as following_mod  # noqa: E402
from xbackup.xapi import spending  # noqa: E402

NOW_ = datetime.now(timezone.utc)


def at_(dt):
    watch.snowflake_at = lambda d: real_snow(dt) if d > dt else real_snow(d)


# ---- Z1 changing an account's filters does not lose posts made since the last sync ----------
with tx(conn):
    upsert_user(conn, {"id": "91", "username": "z1", "name": "Z1"})
tweet = lambda i, author="91": orig_tweet(i, author)  # noqa: E731
at_(NOW_ - timedelta(hours=20)); watch.add_watch(conn, "91", "now", None)
at_(NOW_ - timedelta(hours=18)); watch.sync_user(TimelineCli([]), conn, cfg, "91")
p_z1 = int(real_snow(NOW_ - timedelta(hours=10))) + 7
at_(NOW_ - timedelta(hours=2))
prev_ = watch.filters_key(0, 0, 1)
conn.execute("UPDATE watch_users SET include_replies=1 WHERE user_id='91'")
watch.ensure_start(conn, "91", prev_)
watch.snowflake_at = real_snow
watch.sync_user(TimelineCli([p_z1]), conn, cfg, "91")
check("Z1 post made between the last sync and a filter change is archived",
      conn.execute("SELECT COUNT(*) FROM tweets WHERE tweet_id=?", (str(p_z1),)).fetchone()[0] == 1)

# ---- Z2 turning a filter off never re-reads the history; turning one on says what it costs ---
with tx(conn):
    upsert_user(conn, {"id": "92", "username": "z2", "name": "Z2"})
tweet = lambda i, author="92": orig_tweet(i, author)  # noqa: E731
hist_ = [int(real_snow(NOW_ - timedelta(days=d))) + 7 for d in range(3, 13)]
watch.add_watch(conn, "92", "all", None)
watch.sync_user(TimelineCli(hist_), conn, cfg, "92")
conn.execute("UPDATE watch_users SET keep_quotes=0 WHERE user_id='92'")
watch.ensure_start(conn, "92", watch.filters_key(0, 0, 1))
tz2 = TimelineCli(hist_)
watch.sync_user(tz2, conn, cfg, "92")
tweet = orig_tweet
check("Z2 dropping quotes does not read the history again", not [c for c in tz2.calls if "since_id" not in c],
      len(tz2.calls))
pv_on = impact.preview(cfg, conn, {"watch:92:include_retweets": True})
pv_back = impact.preview(cfg, conn, {"watch:92:keep_quotes": True})
pv_off = impact.preview(cfg, conn, {"watch:91:keep_quotes": False})
check("Z2 turning retweets on shows the one-off re-backfill cost", pv_on["once_usd"] > 0, pv_on["items"])
check("Z2 back to settings fetched before / turning off: no one-off cost",
      pv_back["once_usd"] == 0 and pv_off["once_usd"] == 0, (pv_back["once_usd"], pv_off["once_usd"]))

# ---- Z3 one job at a time across processes ------------------------------------------------
import fcntl  # noqa: E402
other_fd = os.open(cfg.data_dir / "run" / "job.lock", os.O_RDWR | os.O_CREAT, 0o600)
fcntl.flock(other_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)            # held like another process would
os.ftruncate(other_fd, 0)
os.pwrite(other_fd, json.dumps({"name": "bookmarks", "pid": 4242}).encode(), 0)
try:
    jobs.run(cfg, "media")
    check("Z3 a job held by another process blocks this one", False)
except jobs.JobBusy as e:
    check("Z3 a job held by another process blocks this one", "4242" in str(e), str(e))
check("Z3 the page shows the other process's job", (jobs.running(cfg) or {}).get("name") == "bookmarks")
fcntl.flock(other_fd, fcntl.LOCK_UN)
os.close(other_fd)
check("Z3 a slot left behind by a dead process is free", jobs.running(cfg) is None)
jobs.run(cfg, "media")
check("Z3 after release the job runs and frees the slot", jobs.running(cfg) is None and not jobs.LOCK.locked())

# ---- Z4 'today' is the local calendar day ---------------------------------------------------
day0 = datetime.strptime(db_mod.local_day_start_utc(), "%Y-%m-%dT%H:%M:%S")
base_ = spending(conn)["today"]
for dt_, usd in ((day0 - timedelta(hours=1), 0.5), (day0 + timedelta(minutes=1), 0.25)):
    conn.execute("INSERT INTO api_calls(called_at,endpoint,http_status,est_cost_usd) VALUES(?,?,200,?)",
                 (dt_.strftime("%Y-%m-%dT%H:%M:%S.000000Z"), "z4", usd))
check("Z4 only spending since local midnight counts as today", abs(spending(conn)["today"] - base_ - 0.25) < 1e-9)
conn.execute("DELETE FROM api_calls WHERE endpoint='z4'")

# ---- Z5 following sync keeps history and holds back wiped profiles -------------------------
with tx(conn):
    upsert_user(conn, {"id": "81", "username": "h81", "name": "H", "description": "hello"})
    upsert_user(conn, {"id": "82", "username": "h82", "name": "Old"})


class Follow2(FakeCli):
    def get(self, path, params, kind, endpoint=None):
        return {"data": [{"id": "81", "username": "h81", "name": "H", "description": ""},
                         {"id": "82", "username": "h82", "name": "New"}]}


set_meta(conn, "following_cursor", None)
rf = following_mod.sync_following(Follow2([]), conn)
check("Z5 a profile that looks wiped is not overwritten",
      conn.execute("SELECT bio FROM users WHERE user_id='81'").fetchone()[0] == "hello" and rf["profiles_held"] == 1, rf)
check("Z5 a normal change is applied and the old version kept",
      conn.execute("SELECT display_name FROM users WHERE user_id='82'").fetchone()[0] == "New"
      and conn.execute("SELECT COUNT(*) FROM user_profile_history WHERE user_id='82'").fetchone()[0] == 1)

# ---- Z6 X's &amp; &lt; &gt; are decoded (new posts and stored ones) ------------------------
txt = ingest_mod2._expand_text({"text": "a &amp; b &lt;3 https://t.co/x", "entities": {"urls": [
    {"url": "https://t.co/x", "expanded_url": "https://e.com/?a=1&para=2"}]}})
check("Z6 entities decoded, expanded URL left alone", txt == "a & b <3 https://e.com/?a=1&para=2", txt)
with tx(conn):
    conn.execute("INSERT INTO tweets(tweet_id,author_id,text,created_at,raw_json,first_seen_at) VALUES"
                 "('9601','1','fish &amp; chips','2026-11-05T00:00:00.000Z','{}','x')")
set_meta(conn, "text_unescaped", None)
db_mod._unescape_stored_text(conn)
check("Z6 stored text is migrated and searchable",
      conn.execute("SELECT text FROM tweets WHERE tweet_id='9601'").fetchone()[0] == "fish & chips"
      and conn.execute("""SELECT COUNT(*) FROM tweets_fts WHERE tweets_fts MATCH '"fish & chips"'""").fetchone()[0] == 1)

# ---- Z7 a retweet is shown as the post it retweets -----------------------------------------
with tx(conn):
    upsert_user(conn, {"id": "83", "username": "orig", "name": "Orig"})
    conn.execute("INSERT INTO tweets(tweet_id,author_id,text,created_at,raw_json,first_seen_at) VALUES"
                 "('9611','83','the whole original text','2026-11-05T00:00:00.000Z','{}','x')")
    conn.execute("INSERT INTO tweets(tweet_id,author_id,text,created_at,retweeted_id,raw_json,first_seen_at) VALUES"
                 "('9612','1','RT @orig: the whole orig…','2026-11-06T00:00:00.000Z','9611','{}','x')")
it_ = web._tweets_out(conn, conn.execute("SELECT t.*, 0 AS is_bookmarked FROM tweets t WHERE tweet_id='9612'"))[0]
check("Z7 retweet shows the original text and author, marked with the retweeter",
      it_["text"] == "the whole original text" and it_["author"]["id"] == "83" and it_["retweeted_by"]["id"] == "1"
      and it_["id"] == "9612", it_)

# ---- Z8 deleting an account locally ---------------------------------------------------------
with tx(conn):
    upsert_user(conn, {"id": "84", "username": "gone", "name": "Gone"})
    for tid in ("9621", "9622"):
        conn.execute("INSERT INTO tweets(tweet_id,author_id,text,created_at,raw_json,first_seen_at) VALUES(?,?,?,?,?,?)",
                     (tid, "84", "x", "2026-11-05T00:00:00.000Z", "{}", "x"))
        conn.execute("INSERT INTO tweet_sources(tweet_id,source,first_seen_at) VALUES(?,?,?)", (tid, "user", "x"))
    conn.execute("INSERT INTO following(user_id,synced_at) VALUES('84','x')")
watch.add_watch(conn, "84", "now", None)
(cfg.media_dir / "avatars/84").mkdir(parents=True, exist_ok=True)
(cfg.media_dir / "avatars/84/a.jpg").write_bytes(b"x")
r8 = lan.delete("/api/users/84")
check("Z8 account, its posts, task and avatars are removed; posts stay ignored",
      r8.status_code == 200 and r8.json()["posts"] == 2
      and not conn.execute("SELECT 1 FROM users WHERE user_id='84'").fetchone()
      and not conn.execute("SELECT 1 FROM tweets WHERE author_id='84'").fetchone()
      and not conn.execute("SELECT 1 FROM watch_users WHERE user_id='84'").fetchone()
      and not conn.execute("SELECT 1 FROM user_coverage WHERE user_id='84'").fetchone()
      and conn.execute("SELECT COUNT(*) FROM ignored_tweets WHERE tweet_id IN ('9621','9622')").fetchone()[0] == 2
      and not (cfg.media_dir / "avatars/84").exists(), (r8.status_code, r8.text[:200]))

# ---- Z9 small fixes -------------------------------------------------------------------------
cid_ = conn.execute("INSERT INTO api_calls(called_at,endpoint,http_status,est_cost_usd) VALUES(?,?,-1,0.02)",
                    (db_mod.now(), "z9")).lastrowid
check("Z9 unknown-outcome request listed", any(r["id"] == cid_ for r in lan.get("/api/costs").json()["unknown"]))
lan.post(f"/api/costs/unknown/{cid_}", json={"billed": False})
check("Z9 settled as not billed -> no longer counted",
      tuple(conn.execute("SELECT http_status, est_cost_usd FROM api_calls WHERE id=?", (cid_,)).fetchone()) == (-2, 0.0))
conn.execute("DELETE FROM api_calls WHERE id=?", (cid_,))


class GoneTweetCli(FakeCli):
    def get(self, path, params, kind, endpoint=None):
        return {"errors": [{"resource_id": params.get("ids"), "detail": "Could not find tweet"}]}


try:
    watch.resolve_target(GoneTweetCli([]), conn, "https://x.com/a/status/1234567890123")
    check("Z9 deleted post link gives a clear error", False)
except ValueError as e:
    check("Z9 deleted post link gives a clear error", "拿不到" in str(e), str(e))

R429 = XClient(cfg, conn)
R429.http = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(
    429, headers={"x-rate-limit-reset": str(int(__import__("time").time()) + 900)})))
R429.max_wait_s = 30
try:
    R429.get("/2/tweets", {"ids": "1"}, kind="free", endpoint="z429")
    check("Z9 page request gives up on a long rate-limit wait", False)
except XApiError as e:
    check("Z9 page request gives up on a long rate-limit wait",
          e.status == 429 and conn.execute("SELECT http_status FROM api_calls WHERE endpoint='z429'").fetchone()[0] == 0)
R429.close()

# sessions: logout and password change end them; non-ASCII env password is not a 500
c1 = TestClient(app, client=("192.168.1.31", 5000))
c1.post("/api/login", json={"password": "test-pass-123"})
tok_ = c1.cookies.get("xb_session")
c1.post("/api/logout")
c1b = TestClient(app, client=("192.168.1.31", 5000), cookies={"xb_session": tok_})
check("Z9 a logged-out cookie no longer works", c1b.get("/api/tags").status_code == 401)
c2 = TestClient(app, client=("192.168.1.32", 5000))
c2.post("/api/login", json={"password": "test-pass-123"})
saved_hash = get_meta(conn, "web_password_hash")
set_meta(conn, "web_password_hash", web.hash_password("another-pass"))
check("Z9 a password change ends existing sessions", c2.get("/api/tags").status_code == 401)
set_meta(conn, "web_password_hash", saved_hash)
os.environ["XB_PASSWORD"] = "中文密码"
c3 = TestClient(app, client=("192.168.1.33", 5000))
codes = (c3.post("/api/login", json={"password": "错的"}).status_code,
         c3.post("/api/login", json={"password": "中文密码"}).status_code)
os.environ.pop("XB_PASSWORD")
check("Z9 non-ASCII password: wrong -> 401, right -> 200", codes == (401, 200), codes)
check("Z9 the main test session survives all of this", lan.get("/api/tags").status_code == 200)

# =========================== 2026-11-27 additions ===========================================
# ---- N1 pasting links into an X folder ------------------------------------------------------
with tx(conn):
    conn.execute("INSERT INTO x_folders(folder_id,name,media_policy) VALUES('FI','FI','download')")
    conn.execute("INSERT INTO x_folders(folder_id,name,media_policy) VALUES('FS','FS','skip')")
    upsert_user(conn, {"id": "1", "username": "a", "name": "A"})
    conn.execute("""INSERT OR IGNORE INTO tweets(tweet_id,author_id,text,created_at,raw_json,first_seen_at)
                    VALUES('88803','1','x','2026-01-01T00:00:00.000Z','{}','2026-01-01')""")
from xbackup.manual import parse_ids  # noqa: E402
ids_ = parse_ids("https://x.com/a/status/88801\nhttps://x.com/b/status/88802?s=20 88803")
pv = impact.preview(cfg, conn, {"folder_import:FI": "https://x.com/a/status/88801 88802 88803"})
check("N1 preview counts only the posts that must be looked up",
      len(pv["items"]) == 1 and "识别到 3 条" in pv["items"][0]["detail"] and "1 条本地已有" in pv["items"][0]["detail"]
      and "2 条要向 X 查询" in pv["items"][0]["detail"] and pv["once_usd"] > 0, pv["items"])
L_ = []
r_ = sync.import_folder(FakeCli([], lookups=L_), conn, "FI", ids_)
check("N1 only posts not stored are looked up", L_ == [["88801", "88802"]], L_)
check("N1 all pasted posts become folder members and bookmarks",
      conn.execute("SELECT COUNT(*) FROM tweet_x_folders WHERE folder_id='FI'").fetchone()[0] == 3
      and conn.execute("SELECT COUNT(*) FROM bookmarks WHERE tweet_id IN ('88801','88802','88803')").fetchone()[0] == 3, r_)
L_ = []
sync.import_folder(FakeCli([], lookups=L_), conn, "FI", ids_)
check("N1 importing the same links again costs nothing", L_ == [], L_)
try:
    sync.import_folder(FakeCli([]), conn, "FS", ids_)
    check("N1 a 'skip' folder refuses imports", False)
except ValueError:
    check("N1 a 'skip' folder refuses imports", True)
check("N1 web: skip folder -> 400, no links -> 400",
      lan.post("/api/folders/FS/import", json={"text": "88801"}).status_code == 400
      and lan.post("/api/folders/FI/import", json={"text": "hello"}).status_code == 400)
with jobs.exclusive(cfg, "test"):
    check("N1 web: busy job slot -> 409", lan.post("/api/folders/FI/import", json={"text": "88801"}).status_code == 409)

# ---- N2 changing an account's backfill mode keeps what was fetched -------------------------
with tx(conn):
    upsert_user(conn, {"id": "40", "username": "y2", "name": "Y2", "public_metrics": {"tweet_count": 5000}})
watch.add_watch(conn, "40", "all", None)
bottom_ = int(conn.execute("SELECT MIN(CAST(from_id AS INTEGER)) FROM user_coverage WHERE user_id='40'").fetchone()[0])
with tx(conn):
    conn.execute("UPDATE user_coverage SET complete_to_start=1 WHERE user_id='40'")
    conn.execute("UPDATE watch_users SET backfill_done=1, backfill_progress=3 WHERE user_id='40'")
ch_ = watch.backfill_change(cfg, conn, "40", "all-max", None)
check("N2 all -> all-max: not covered yet, previous reads subtracted", not ch_["covered"] and ch_["progress"] == 3
      and ch_["max_posts"] == 5000 - 3, ch_)
check("N2 all-max -> all after 'all' finished is covered", watch.backfill_change(cfg, conn, "40", "all", None)["covered"])
pv = impact.preview(cfg, conn, {"watch_mode:40": {"mode": "all-max"}})
check("N2 preview lists the change with a cost", len(pv["items"]) == 1 and pv["once_usd"] > 0, pv["items"])
check("N2 preview: same mode -> no change", impact.preview(cfg, conn, {"watch_mode:40": {"mode": "all"}})["items"] == [])
check("N2 web: count without a number -> 400",
      lan.patch("/api/watch/40", json={"backfill_mode": "count"}).status_code == 400)
check("N2 web: switch to all-max", lan.patch("/api/watch/40", json={"backfill_mode": "all-max"}).status_code == 200)
w_ = conn.execute("SELECT * FROM watch_users WHERE user_id='40'").fetchone()
check("N2 mode changed, progress kept, backfill pending again",
      w_["backfill_mode"] == "all-max" and w_["backfill_progress"] == 3 and w_["backfill_done"] == 0, dict(w_))
tcy = TimelineCli([bottom_ - 5000, bottom_ - 9000])
watch.sync_user(tcy, conn, cfg, "40")
bf_ = [c for c in tcy.calls if "since_id" not in c]
check("N2 the backfill continues below the oldest covered post (nothing re-read)",
      bf_ and all(int(c["until_id"]) <= bottom_ for c in bf_) and all("replies" not in (c.get("exclude") or "") for c in bf_),
      bf_)
check("N2 older posts are stored", {str(bottom_ - 5000), str(bottom_ - 9000)} <= {r[0] for r in conn.execute(
      "SELECT tweet_id FROM tweets WHERE author_id='1'")} | {r[0] for r in conn.execute("SELECT tweet_id FROM tweets")})
check("N2 web: switch to 'now' marks backfill done",
      lan.patch("/api/watch/40", json={"backfill_mode": "now"}).status_code == 200
      and conn.execute("SELECT backfill_done FROM watch_users WHERE user_id='40'").fetchone()[0] == 1)

# ---- N3 a user's page can hide retweets / replies / quotes ---------------------------------
with tx(conn):
    upsert_user(conn, {"id": "41", "username": "y3", "name": "Y3"})
    for tid_, col in (("9401", None), ("9402", "retweeted_id"), ("9403", "reply_to_id"), ("9404", "quoted_id")):
        conn.execute("""INSERT INTO tweets(tweet_id,author_id,text,created_at,raw_json,first_seen_at)
                        VALUES(?,?,?,?,?,?)""", (tid_, "41", "y", f"2026-02-0{tid_[-1]}T00:00:00.000Z", "{}", "2026-02-01"))
        if col:
            conn.execute(f"UPDATE tweets SET {col}='9499' WHERE tweet_id=?", (tid_,))
        conn.execute("INSERT INTO tweet_sources(tweet_id,source,first_seen_at) VALUES(?,'user','2026-02-01')", (tid_,))
ids_of = lambda q: sorted(i["id"] for i in lan.get("/api/tweets?user=41" + q).json()["items"])
check("N3 no filter shows all four", ids_of("") == ["9401", "9402", "9403", "9404"], ids_of(""))
check("N3 hide retweets + replies", ids_of("&hide_rt=1&hide_re=1") == ["9401", "9404"], ids_of("&hide_rt=1&hide_re=1"))
check("N3 hide quotes", ids_of("&hide_qt=1") == ["9401", "9402", "9403"], ids_of("&hide_qt=1"))

# ---- N4 media skipped by folder policy can be downloaded on request ------------------------
with tx(conn):
    for k_ in ("ky1", "ky2"):
        conn.execute("""INSERT INTO media(media_key,type,remote_url,download_status,skip_reason)
                        VALUES(?,'photo','http://127.0.0.1:9/x.jpg','skipped','policy')""", (k_,))
        conn.execute("INSERT INTO tweet_media(tweet_id,media_key,position) VALUES('9401',?,?)", (k_, int(k_[-1])))
with jobs.exclusive(cfg, "test"):
    r_ = lan.post("/api/media/download", json={"keys": ["ky1", "ky2"]})
check("N4 both queued as forced (job busy -> picked up later)", r_.status_code == 200 and r_.json() == {"queued": 2, "started": False}
      and conn.execute("SELECT COUNT(*) FROM media WHERE media_key IN ('ky1','ky2') AND download_status='pending' "
                       "AND skip_reason='forced'").fetchone()[0] == 2, r_.text)
check("N4 nothing left to queue -> 404", lan.post("/api/media/download", json={"keys": ["nope"]}).status_code == 404)

# ---- N5 a forced download queued while a media run is going is taken in the same run ------
real_fetch = media._fetch
queued_mid = []
def fetch_and_queue(http, url, dest, cap=0, progress=None):
    if not queued_mid:
        conn.execute("UPDATE media SET download_status='pending', skip_reason='forced' WHERE media_key='ky2'")
        queued_mid.append(1)
    raise RuntimeError("offline")
media._fetch = fetch_and_queue
conn.execute("UPDATE media SET download_status='skipped', skip_reason='policy' WHERE media_key='ky2'")
conn.execute("UPDATE media SET download_status='done' WHERE media_key NOT IN ('ky1','ky2') AND download_status<>'done'")
st_ = media.run_media(conn, cfg)
media._fetch = real_fetch
check("N5 ky2 (queued mid-run) was attempted in the same run",
      conn.execute("SELECT download_status FROM media WHERE media_key='ky2'").fetchone()[0] == "failed", st_)

# ---- N6 'sync all bookmarks' button explains what it does before spending ------------------
pv = impact.preview(cfg, conn, {"action:bookmarks": True})
check("N6 preview says it ignores folder settings", len(pv["items"]) == 1 and "文件夹" in pv["items"][0]["detail"], pv["items"])

# ---- N7 'all-max' = full-archive search below the oldest covered post, filtered by X -------
with tx(conn):
    upsert_user(conn, {"id": "42", "username": "y7", "name": "Y7", "public_metrics": {"tweet_count": 1911}})
watch.add_watch(conn, "42", "all-max", None)
b42 = int(conn.execute("SELECT MIN(CAST(from_id AS INTEGER)) FROM user_coverage WHERE user_id='42'").fetchone()[0])
with tx(conn):     # as left by the old all-max (timeline with exclude=retweets) that stopped early
    conn.execute("UPDATE user_coverage SET complete_to_start=2 WHERE user_id='42'")
    conn.execute("UPDATE watch_users SET backfill_done=1, backfill_progress=5 WHERE user_id='42'")
check("N7 old all-max level no longer counts as covered", not watch.backfill_change(cfg, conn, "42", "all-max", None)["covered"])
check("N7 re-applying all-max to the stopped account is offered with a cost",
      impact.preview(cfg, conn, {"watch_mode:42": {"mode": "all-max"}})["once_usd"] > 0)
check("N7 the old level does not resume by itself (no spending without confirmation)",
      conn.execute("SELECT backfill_done FROM watch_users WHERE user_id='42'").fetchone()[0] == 1)
watch.set_backfill(conn, "42", "all-max", None)
orig7, rt7 = str(b42 - 9000), str(b42 - 4000)
newer7 = str(b42 + 5)          # already covered: must never be asked for again

class SearchCli:
    """Fake X: the username check, the (empty) incremental timeline, and full-archive search
    honouring until_id, -is:retweet and next_token (2 posts a page)."""
    def __init__(self):
        self.calls, self.job_key = [], None
    def batch_size(self, kind, want=100):
        return want
    def get(self, path, params, kind, endpoint=None):
        self.calls.append((path, dict(params)))
        if path == "/2/users/42":
            return {"data": {"id": "42", "username": "y7renamed", "name": "Y7"}}
        if path.endswith("/tweets"):
            return {"data": [], "meta": {}}
        if path == "/2/users":
            return {"data": []}
        assert path == "/2/tweets/search/all", path
        posts = [dict(tweet(newer7, "42")), dict(tweet(rt7, "42"), referenced_tweets=[{"type": "retweeted", "id": "5"}]),
                 dict(tweet(orig7, "42"))]
        posts = [t for t in posts if int(t["id"]) < int(params["until_id"])]
        if "-is:retweet" in params["query"]:
            posts = [t for t in posts if not t.get("referenced_tweets")]
        start = int(params.get("next_token") or 0)
        chunk = posts[start:start + 2]
        meta = {"next_token": str(start + 2)} if start + 2 < len(posts) else {}
        if chunk:
            meta.update(newest_id=chunk[0]["id"], oldest_id=chunk[-1]["id"])
        return {"data": chunk, "meta": meta}

watch.SEARCH_PAUSE_S = 0
sc7 = SearchCli()
rep7 = watch.sync_user(sc7, conn, cfg, "42")
srch = [p_ for path_, p_ in sc7.calls if path_ == "/2/tweets/search/all"]
check("N7 the username is checked before searching (a renamed account would match nothing)",
      [c[0] for c in sc7.calls].index("/2/users/42") < [c[0] for c in sc7.calls].index("/2/tweets/search/all"))
check("N7 search query follows the account's settings, with the current username",
      srch and srch[0]["query"] == "from:y7renamed -is:retweet -is:reply", srch and srch[0]["query"])
check("N7 search starts below the oldest covered post (nothing covered is read again)",
      all(int(c["until_id"]) == b42 for c in srch) and "exclude" not in srch[0], srch)
got7 = {r[0] for r in conn.execute("SELECT tweet_id FROM tweets WHERE tweet_id IN (?,?,?)", (orig7, rt7, newer7))}
check("N7 the original is stored; the retweet was filtered by X, not billed", got7 == {orig7}, got7)
check("N7 finished search marks the history complete (level 4) and the backfill done",
      conn.execute("SELECT MAX(complete_to_start) FROM user_coverage WHERE user_id='42'").fetchone()[0] == 4
      and conn.execute("SELECT backfill_done FROM watch_users WHERE user_id='42'").fetchone()[0] == 1, rep7)
check("N7 afterwards all-max counts as covered (re-applying costs nothing)",
      watch.backfill_change(cfg, conn, "42", "all-max", None)["covered"])
with tx(conn):
    conn.execute("UPDATE watch_users SET keep_quotes=0, include_replies=1 WHERE user_id='42'")
check("N7 quotes off / replies on change the query", watch.search_query(conn, conn.execute(
      "SELECT * FROM watch_users WHERE user_id='42'").fetchone()) == "from:y7renamed -is:retweet -is:quote")
with tx(conn):
    conn.execute("UPDATE watch_users SET keep_quotes=1, include_replies=0 WHERE user_id='42'")
check("N7 estimate bound is the account's post count", watch.estimate(cfg, {"tweet_count": 5000}, "all-max", None)["max_posts"] == 5000)

# ---- N8 a history that reaches the account's creation needs no deeper backfill --------------
with tx(conn):
    upsert_user(conn, {"id": "43", "username": "y8", "name": "Y8", "created_at": "2024-01-01T00:00:00.000Z",
                       "public_metrics": {"tweet_count": 900}})
watch.add_watch(conn, "43", "all-max", None)
early = watch.snowflake_at(datetime(2024, 1, 10, tzinfo=timezone.utc))
with tx(conn):
    conn.execute("UPDATE user_coverage SET from_id=?, complete_to_start=2 WHERE user_id='43'", (early,))
    conn.execute("UPDATE watch_users SET backfill_done=1 WHERE user_id='43'")
check("N8 reaches the account start", watch.reaches_account_start(conn, "43") is True)
check("N8 re-applying all-max costs nothing there", watch.backfill_change(cfg, conn, "43", "all-max", None)["covered"]
      and impact.preview(cfg, conn, {"watch_mode:43": {"mode": "all-max"}})["items"] == [])
conn.execute("UPDATE users SET account_created_at='2020-01-01T00:00:00.000Z' WHERE user_id='42'")
check("N8 unknown creation date -> no claim either way", watch.reaches_account_start(conn, "44") is None)
w43 = [w for w in lan.get("/api/watch").json() if w["user_id"] in ("42", "43")]
check("N8 watch list flags only the account with older posts missing",
      {w["user_id"]: w["older_missing"] for w in w43} == {"42": True, "43": False}, w43 and [(w["user_id"], w["older_missing"]) for w in w43])

# =========================== first-run setup ("连接 X") ======================================
from xbackup import setup as xsetup  # noqa: E402
import base64 as _b64  # noqa: E402

good_cid = _b64.b64encode(b"AbCdEfGhIjKlMnOp:1:ci").decode().rstrip("=")
bearer = "A" * 22 + "B" * 60
lint_of = lambda **k: {w["field"]: w["level"] for w in xsetup.lint(k)}  # noqa: E731
check("S1 a correct set passes the format checks", lint_of(client_id=good_cid, client_secret="s" * 50, bearer_token=bearer) == {})
check("S1 API Key pasted as Client ID is caught", lint_of(client_id="aB3dE5fG7hI9jK1lM3nO5pQ7r", client_secret="s" * 50, bearer_token=bearer).get("client_id") == "error")
check("S1 Bearer Token pasted as Client Secret is caught", lint_of(client_id=good_cid, client_secret=bearer, bearer_token=bearer).get("client_secret") == "error")
check("S1 stray space is caught", lint_of(client_id=good_cid + " ", client_secret="s" * 50, bearer_token=bearer).get("client_id") == "error")
check("S1 localhost callback warned", any(w["level"] == "warn" for w in xsetup.lint_redirect("http://localhost:8765/callback")))
check("S2 redirect mismatch explained", "回调地址" in (xsetup.explain(400, '{"error":"invalid_request","error_description":"Value passed for the redirect uri did not match the uri of the authorization code."}', "token") or ""))
check("S2 wrong secret explained", "Client Secret" in (xsetup.explain(401, '{"error":"unauthorized_client","error_description":"Missing valid authorization header"}', "token") or ""))
check("S2 no credits explained", "充值" in (xsetup.explain(402, '{"title":"CreditsDepleted"}') or ""))
check("S2 client-not-enrolled explained", "client-not-enrolled" in (xsetup.explain(403, '{"reason":"client-not-enrolled"}') or ""))
check("S2 API errors carry the hint", "充值" in str(XApiError(402, '{"title":"CreditsDepleted"}')))

# keys typed on the page: saved 600, applied at once, override the KEYS file, env wins over both
import stat  # noqa: E402
cfg.keys["client_id"] = "from-keys-file"
os.environ.pop("X_CLIENT_SECRET", None)
os.environ["X_BEARER_TOKEN"] = "from-env"
r = xsetup.save_keys(cfg, {"client_id": good_cid, "client_secret": "s" * 50, "bearer_token": "ignored"})
mode = stat.S_IMODE(os.stat(xsetup.app_keys_path(cfg)).st_mode)
check("S3 saved keys are private (600) and applied", mode == 0o600 and cfg.keys["client_id"] == good_cid, oct(mode))
check("S3 env value is not overwritten from the page", "bearer_token" not in r["changed"] and xsetup.sources(cfg)["bearer_token"] == "env")
from xbackup.config import load_config  # noqa: E402
saved = xsetup.load_app_keys(cfg.secrets_dir)
check("S3 page-saved keys are read back on start", saved.get("client_id") == good_cid and saved.get("client_secret") == "s" * 50)
os.environ.pop("X_BEARER_TOKEN", None)
cfg.keys["bearer_token"] = bearer


# live check: only the free balance request, with plain-language results
def credits(status, body):
    return httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(status, json=body)))


items = {i["id"]: i for i in xsetup.check(cfg, conn, http=credits(200, {"data": {"total_balance": 0}}))}
check("S4 zero balance flagged with the fix", items["bearer"]["ok"] is False and "充值" in (items["bearer"]["fix"] or ""), items["bearer"])
items = {i["id"]: i for i in xsetup.check(cfg, conn, http=credits(401, {"title": "Unauthorized"}))}
check("S4 bad bearer explained", items["bearer"]["ok"] is False and "Bearer Token" in (items["bearer"]["fix"] or ""), items["bearer"])
items = {i["id"]: i for i in xsetup.check(cfg, conn, http=credits(200, {"data": {"total_balance": 5}}))}
check("S4 healthy balance ok", items["bearer"]["ok"] is True)


# folder list only: names, default policy, nothing downloaded
class FolderListCli(FakeCli):
    def get(self, path, params, kind, endpoint=None):
        if endpoint == "bookmarks/folders":
            self.calls.append((endpoint, dict(params)))
            return {"data": [{"id": "fl1", "name": "New A"}, {"id": "fl2", "name": "New B"}]}
        raise AssertionError(f"unexpected request {endpoint}")


from xbackup.sync import fetch_folder_list  # noqa: E402
fc_ = FolderListCli([])
got = fetch_folder_list(fc_, conn, cfg)
pols = dict(conn.execute("SELECT folder_id, media_policy FROM x_folders WHERE folder_id IN ('fl1','fl2')").fetchall())
check("S5 folder list read with one request, new folders default to skip",
      len(got) == 2 and len(fc_.calls) == 1 and set(pols.values()) == {cfg["folders"]["default_policy"]}, pols)
conn.execute("DELETE FROM x_folders WHERE folder_id IN ('fl1','fl2')")

# web: setup info never returns secret values
info = lan.get("/api/setup").json()
check("S6 setup page shows masked values only", good_cid not in json.dumps(info) and info["fields"]["client_id"]["masked"].startswith(good_cid[:4]))

# ==== X archive import, likes and your own posts (fake archive, synthetic data only) ==========
import io  # noqa: E402
import zipfile as _zf  # noqa: E402

from PIL import Image  # noqa: E402

from xbackup import archive as xarch  # noqa: E402
from xbackup import owned  # noqa: E402

xarch._poster = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("offline"))   # no network for video posters
ME = get_meta(conn, "my_user_id")
L_NEW1, L_NEW2 = "1860000000000000001", "1860000000000000002"
OWN1, OWN2, OWN_RT = "1870000000000000001", "1870000000000000002", "1870000000000000003"
long_text = "这是一条很长的推文，开头三十个字以内都和 tweets.js 里的一样，" + "后面还有很多很多字。" * 40


def js(var, items):
    return f"window.YTD.{var}.part0 = " + json.dumps(items, ensure_ascii=False)


def make_archive(path, account_id=ME):
    jpg = io.BytesIO()
    Image.new("RGB", (40, 30), (200, 10, 10)).save(jpg, "JPEG")
    with _zf.ZipFile(path, "w") as z:
        z.writestr("data/account.js", js("account", [{"account": {"accountId": account_id, "username": "me_test",
                                                                   "accountDisplayName": "Me Test"}}]))
        z.writestr("data/like.js", js("like", [
            {"like": {"tweetId": L_NEW1, "fullText": "liked one", "expandedUrl": "https://x.com/i/web/status/" + L_NEW1}},
            {"like": {"tweetId": L_NEW2, "fullText": "liked two"}},
            {"like": {"tweetId": "7301", "fullText": "already stored"}}]))
        z.writestr("data/tweets.js", js("tweets", [
            {"tweet": {"id_str": OWN1, "full_text": "my photo https://t.co/abc", "created_at": "Mon Nov 02 10:00:00 +0000 2026",
                       "entities": {"urls": []},
                       "extended_entities": {"media": [{"id_str": "555", "type": "photo", "url": "https://t.co/abc",
                                                        "media_url_https": "https://pbs.twimg.com/media/PIC1.jpg",
                                                        "original_info": {"width": 40, "height": 30}}]}}},
            {"tweet": {"id_str": OWN2, "full_text": long_text[:270] + "… https://t.co/x", "created_at": "Tue Nov 03 10:00:00 +0000 2026",
                       "entities": {}}},
            {"tweet": {"id_str": OWN_RT, "full_text": "RT @someone: hi", "created_at": "Tue Nov 03 11:00:00 +0000 2026"}}]))
        z.writestr("data/note-tweet.js", js("noteTweet", [{"noteTweet": {"createdAt": "2026-11-03T10:00:01.000Z",
                                                                          "core": {"text": long_text}}}]))
        z.writestr(f"data/tweets_media/{OWN1}-PIC1.jpg", jpg.getvalue())
        z.writestr("data/direct-messages.js", "window.YTD.direct_messages.part0 = [\"PRIVATE\"]")


zpath = TMP / "archive-test.zip"
make_archive(zpath)
a_ = xarch.Archive(zpath)
check("F1 only the allowed files are visible (direct messages never)", not any("direct" in n for n in a_.names)
      and len(a_.names) == 5, a_.names)
a_.close()

sc = xarch.scan(cfg, conn, zpath)
check("F2 scan counts likes, own posts (no retweets) and the fill-in cost",
      sc["account_matches"] is True and sc["likes"]["total"] == 3 and sc["likes"]["already_full"] == 1
      and sc["mine"]["total"] == 2 and sc["mine"]["media_files"] == 1 and sc["fill"]["posts"] == 2
      and sc["fill"]["total_usd"] > 0, sc)

other = TMP / "archive-other.zip"
make_archive(other, account_id="123456")
try:
    xarch.import_archive(cfg, conn, other)
    refused = False
except xarch.ArchiveError:
    refused = True
check("F3 someone else's archive is refused, nothing stored",
      refused and conn.execute("SELECT COUNT(*) FROM owned_items").fetchone()[0] == 0)

r_imp = xarch.import_archive(cfg, conn, zpath, echo=lambda *_: None)
parts = dict(conn.execute("SELECT tweet_id, partial FROM tweets WHERE tweet_id IN (?,?,?)", (L_NEW1, L_NEW2, "7301")).fetchall())
check("F4 likes imported: new ones as text-only placeholders, a stored post kept as it was",
      parts == {L_NEW1: 1, L_NEW2: 1, "7301": 0} and r_imp["likes"]["new"] == 3
      and conn.execute("SELECT COUNT(*) FROM tweet_sources WHERE tweet_id='7301' AND source='like'").fetchone()[0] == 1, (parts, r_imp))
own = {r["tweet_id"]: r for r in conn.execute("SELECT * FROM tweets WHERE author_id=?", (ME,))}
med = conn.execute("SELECT * FROM media WHERE media_key='3_555'").fetchone()
check("F4 own posts imported without the retweet, long post in full, photo copied from the zip",
      set(own) == {OWN1, OWN2} and own[OWN2]["text"].endswith("后面还有很多很多字。")
      and med and med["download_status"] == "done" and (cfg.media_dir / med["local_path"]).exists() and med["thumb_path"],
      (list(own), dict(med) if med else None))
again = xarch.import_archive(cfg, conn, zpath, echo=lambda *_: None)
check("F5 importing the same archive again adds nothing", again["likes"]["new"] == 0 and again["mine"]["new"] == 0, again)

lk = lan.get("/api/tweets?view=likes").json()["items"]
mn = lan.get("/api/tweets?view=mine").json()["items"]
us = lan.get("/api/users").json()
check("F6 likes / my posts views, placeholders marked, placeholder author not listed",
      len(lk) == 3 and sum(t["partial"] for t in lk) == 2 and {t["id"] for t in mn} == {OWN1, OWN2}
      and not any(u["id"] == "0" for u in us), (len(lk), [t["partial"] for t in lk], len(mn)))
st_ = lan.get("/api/status").json()["counts"]
check("F6 status counts", st_["likes"] == 3 and st_["likes_partial"] == 2 and st_["mine"] == 2, st_)


# sync after the import: only what is newer than the archive is paid for
class LikesCli(FakeCli):
    def get(self, path, params, kind, endpoint=None):
        if endpoint.startswith("likes:"):
            self.calls.append((endpoint, dict(params)))
            ids = ["1890000000000000002", "1890000000000000001", L_NEW1, L_NEW2, "7301"]
            return {"data": [tweet(i) for i in ids], "meta": {"next_token": "more"}}
        return super().get(path, params, kind, endpoint)


lc = LikesCli([])
r8 = owned.sync_owned(lc, conn, cfg, "like")
rows = conn.execute("SELECT tweet_id, seq, pending FROM owned_items WHERE kind='like' ORDER BY seq DESC").fetchall()
check("F7 like sync stops at posts the archive already had (one page, 2 new)",
      len(lc.calls) == 1 and r8["new"] == 2 and [r[0] for r in rows[:2]] == ["1890000000000000002", "1890000000000000001"]
      and all(r[2] == 0 for r in rows), (lc.calls, r8, [tuple(r) for r in rows]))

parts = dict(conn.execute("SELECT tweet_id, partial FROM tweets WHERE tweet_id IN (?,?)", (L_NEW1, L_NEW2)).fetchall())
check("F7 placeholders on the synced page were filled in at no extra cost", parts == {L_NEW1: 0, L_NEW2: 0}, parts)

conn.execute("UPDATE tweets SET partial=1, author_id='0' WHERE tweet_id=?", (L_NEW1,))   # a placeholder again
fc8 = FakeCli([])
r9 = owned.fill_partial(fc8, conn)
check("F8 fill-in looks up only the placeholders and replaces them",
      fc8.lookups == [[L_NEW1]] and conn.execute("SELECT partial, author_id FROM tweets WHERE tweet_id=?", (L_NEW1,)).fetchone()[:] == (0, "1"),
      fc8.lookups)

lan.delete(f"/api/tweets/{L_NEW2}")
check("F9 deleting a liked post removes it from the likes list",
      not conn.execute("SELECT 1 FROM owned_items WHERE tweet_id=?", (L_NEW2,)).fetchone())

# missing like.read: the like sync refuses before paying for anything
tok_path = cfg.secrets_dir / "tokens.json"
had_tok = tok_path.read_text() if tok_path.exists() else None
tok_path.write_text(json.dumps({"access_token": "x", "scope": "tweet.read users.read bookmark.read offline.access"}))
lc2 = LikesCli([])
try:
    owned.sync_owned(lc2, conn, cfg, "like")
    stopped = False
except RuntimeError:
    stopped = True
check("F10 like sync without like.read stops with a re-authorize hint, no requests",
      stopped and not lc2.calls and "like.read" in lan.get("/api/status").json()["missing_scopes"])
if had_tok is None:
    tok_path.unlink()
else:
    tok_path.write_text(had_tok)

# web upload: name sanitized, stays in data/import, scan works, delete works
up = lan.put("/api/import/upload?name=../../evil name.zip", content=zpath.read_bytes())
nm = up.json().get("name", "")
check("F11 upload keeps the file inside data/import with a safe name",
      up.status_code == 200 and "/" not in nm and (cfg.data_dir / "import" / nm).exists(), up.text[:200])
sc2 = lan.post("/api/import/scan", json={"file": nm})
check("F11 scan of the uploaded file", sc2.status_code == 200 and sc2.json()["likes"]["total"] == 3, sc2.text[:200])
check("F11 a non-archive is rejected with a message",
      lan.put("/api/import/upload?name=junk.zip", content=b"nope").status_code == 200
      and lan.post("/api/import/scan", json={"file": "junk.zip"}).status_code == 400)
lan.delete(f"/api/import/files/{nm}")
lan.delete("/api/import/files/junk.zip")
check("F11 delete removes the zip", not list((cfg.data_dir / "import").glob("*.zip")))

# ==== sidebar layout: stored on the server, required entries stay ==========================
r_sb = lan.put("/api/sidebar", json={"items": [
    {"id": "likes", "hidden": False, "icon": "😀😀😀"}, {"id": "all", "hidden": True},
    {"id": "tasks", "hidden": True}, {"id": "nope"}, {"id": "likes"}, {"id": "tags", "hidden": True, "icon": "x"}]})
sb = r_sb.json()["items"]
ids = [x["id"] for x in sb]
by = {x["id"]: x for x in sb}
check("D1 order kept, unknown / repeated ids dropped, missing ones added",
      ids[:2] == ["likes", "all"] and len(ids) == len(set(ids)) == 12 and "nope" not in ids, ids)
check("D1 icon trimmed to 2 characters, sections have none", by["likes"]["icon"] == "😀😀" and by["tags"]["icon"] is None, by["likes"])
check("D1 setup and tasks cannot be hidden", by["tasks"]["hidden"] is False and by["all"]["hidden"] is True)
check("D1 groups stay together (browse, sections, manage)",
      ids.index("costs") > ids.index("tags") > ids.index("mine"), ids)
check("D2 every device gets the same layout", lan.get("/api/status").json()["sidebar"] == sb)
lan.put("/api/sidebar", json={})
check("D2 reset restores the default", lan.get("/api/status").json()["sidebar"][0] == {"id": "all", "hidden": False, "icon": None})

# ==== Codex review round 8: cursors, stashed lookups, media after a halt, "last N" ============
from xbackup.xapi import XApiError  # noqa: E402
from xbackup import owned as owned_mod, setup as setup_mod  # noqa: E402
from xbackup.ingest import stash as stash_  # noqa: E402

STALE = ('{"errors":[{"parameters":{"pagination_token":["t100"]},"message":"The `pagination_token` '
         'query parameter value [t100] is not valid"}],"title":"Invalid Request","status":400}')


def fresh_db(name):
    c = connect(TMP / f"{name}.db")
    with tx(c):
        upsert_user(c, {"id": "1", "username": "a", "name": "A"})
    return c


class ListCli(FakeCli):
    """Bookmarks / likes / own posts over one newest-first id list; cursors are 't<offset>'.
    Each run's fake hands out cursors with its own letter (pfx); a cursor from an earlier run
    is refused like an expired one (HTTP 400 naming pagination_token)."""
    def __init__(self, ids, prefix="bookmarks", size=100, fail_tok=None, pfx="t", first_fail=None,
                 reject_body=STALE):
        super().__init__([])
        self.ids, self.prefix, self.size, self.pfx = ids, prefix, size, pfx
        self.fail_tok, self.first_fail, self.reject_body = fail_tok, first_fail, reject_body

    def get(self, path, params, kind, endpoint=None):
        if endpoint.split(":")[0] != self.prefix:
            return super().get(path, params, kind, endpoint)
        self.calls.append((endpoint, dict(params)))
        tok = params.get("pagination_token")
        if tok and not tok.startswith(self.pfx):
            raise XApiError(400, self.reject_body)
        if tok and tok == self.fail_tok:
            raise BudgetHalt("simulated stop")
        if not tok and self.first_fail:
            raise self.first_fail
        off = int(tok[1:]) if tok else 0
        meta = {"next_token": f"{self.pfx}{off + self.size}"} if off + self.size < len(self.ids) else {}
        return {"data": [tweet(i) for i in self.ids[off:off + self.size]], "meta": meta}


def order(c, sql):
    return [r[0] for r in c.execute(sql)]


old_ids = list(range(30249, 29999, -1))           # 250 bookmarks, newest first
added_ids = list(range(30304, 30299, -1))         # 5 bookmarked after the interrupted import
BM_ORDER = "SELECT tweet_id FROM bookmarks ORDER BY seq DESC"

# ---- K1 first bookmark import: an expired cursor -> read again from the newest page ---------
c1 = fresh_db("c1")
try:
    sync.sync_bookmarks(ListCli(old_ids, fail_tok="t100"), c1, cfg)
except BudgetHalt:
    pass
cur1 = json.loads(c1.execute("SELECT cursor FROM sync_state WHERE job_key='bookmarks'").fetchone()["cursor"])
check("K1 interrupted import keeps 100 bookmarks and the cursor", cur1["token"] == "t100" and
      len(order(c1, BM_ORDER)) == 100)
lc1 = ListCli(added_ids + old_ids, pfx="s")
r_c1 = sync.sync_bookmarks(lc1, c1, cfg)
want = [str(i) for i in added_ids + old_ids]
check("K1 one run recovers: complete, no duplicates, newest-first order (new ones on top)",
      order(c1, BM_ORDER) == want and get_meta(c1, "bookmarks_backfill_done") == "1", r_c1)
check("K1 the re-read is visible in the result and the request log",
      r_c1.get("reread") and any(e == "bookmarks:reread" for e, _ in lc1.calls)
      and c1.execute("SELECT cursor FROM sync_state WHERE job_key='bookmarks'").fetchone()["cursor"] is None)
check("K1 the expired cursor was sent once", sum(p.get("pagination_token") == "t100" for _, p in lc1.calls) == 1)

# first page fails too: a clear error, the dead cursor is gone, the next run starts over
c1b = fresh_db("c1b")
try:
    sync.sync_bookmarks(ListCli(old_ids, fail_tok="t100"), c1b, cfg)
except BudgetHalt:
    pass
try:
    sync.sync_bookmarks(ListCli(old_ids, pfx="s", first_fail=XApiError(503, "down")), c1b, cfg)
    check("K1 first page failing too ends the run with an error", False)
except XApiError as e:
    check("K1 first page failing too ends the run with an error", e.status == 503)
check("K1 ... and the expired cursor is not kept for the next run",
      c1b.execute("SELECT cursor FROM sync_state WHERE job_key='bookmarks'").fetchone()["cursor"] is None
      and get_meta(c1b, "bookmarks_backfill_done") != "1")
lc1b = ListCli(old_ids, pfx="s")
sync.sync_bookmarks(lc1b, c1b, cfg)
check("K1 ... which then completes without sending it again",
      order(c1b, BM_ORDER) == [str(i) for i in old_ids] and not any(p.get("pagination_token") == "t100" for _, p in lc1b.calls),
      (len(order(c1b, BM_ORDER)), order(c1b, BM_ORDER)[:3], [p.get("pagination_token") for _, p in lc1b.calls]))

# any other 400 on the resumed page is a real error (cursor kept, nothing re-read)
c1c = fresh_db("c1c")
try:
    sync.sync_bookmarks(ListCli(old_ids, fail_tok="t100"), c1c, cfg)
except BudgetHalt:
    pass
lc1c = ListCli(old_ids, pfx="s", reject_body='{"title":"Invalid Request","detail":"tweet.fields is invalid"}')
try:
    sync.sync_bookmarks(lc1c, c1c, cfg)
    check("K1 another 400 is reported, not treated as an expired cursor", False)
except XApiError as e:
    keep = json.loads(c1c.execute("SELECT cursor FROM sync_state WHERE job_key='bookmarks'").fetchone()["cursor"])
    check("K1 another 400 is reported, not treated as an expired cursor",
          e.status == 400 and keep["token"] == "t100" and len(lc1c.calls) == 1)

# ---- K2 likes / my posts: an expired cursor while resuming the first read ------------------
orig_missing = setup_mod.missing_scopes
setup_mod.missing_scopes = lambda cfg_: set()
for kind_, job_ in (("like", "likes"), ("mine", "mine")):
    OW_ORDER = f"SELECT tweet_id FROM owned_items WHERE kind='{kind_}' ORDER BY seq DESC"
    c2 = fresh_db(f"c2{kind_}")
    try:
        owned_mod.sync_owned(ListCli(old_ids, prefix=job_, fail_tok="t100"), c2, cfg, kind_)
    except BudgetHalt:
        pass
    lc2 = ListCli(added_ids + old_ids, prefix=job_, pfx="s")
    r_c2 = owned_mod.sync_owned(lc2, c2, cfg, kind_)
    check(f"K2 {job_}: one run recovers from an expired cursor (order, no duplicates, done)",
          order(c2, OW_ORDER) == want and get_meta(c2, f"{job_}_backfill_done") == "1"
          and r_c2["pages"] > 0 and r_c2.get("reread"), r_c2)
    c2b = fresh_db(f"c2b{kind_}")
    try:
        owned_mod.sync_owned(ListCli(old_ids, prefix=job_, fail_tok="t100"), c2b, cfg, kind_)
    except BudgetHalt:
        pass
    try:
        owned_mod.sync_owned(ListCli(old_ids, prefix=job_, pfx="s", first_fail=XApiError(503, "down")),
                             c2b, cfg, kind_)
        check(f"K2 {job_}: first page failing too is an error, not a success", False)
    except XApiError:
        check(f"K2 {job_}: first page failing too is an error, not a success",
              get_meta(c2b, f"{job_}_backfill_done") != "1" and get_meta(c2b, f"{job_}_resume") is None)
setup_mod.missing_scopes = orig_missing

# ---- K3 a quoted post paid for before an interruption is not looked up again ---------------
c3 = fresh_db("c3")


class RefCli(FakeCli):
    def __init__(self):
        super().__init__([])
        self.ref_calls, self.user_fail = 0, True

    def get(self, path, params, kind, endpoint=None):
        if endpoint == "tweets/lookup_referenced":
            self.ref_calls += 1
            return {"data": [tweet(5002, "77")]}
        if endpoint == "users/lookup":
            if "77" in params["ids"].split(","):
                if self.user_fail:
                    self.user_fail = False
                    raise BudgetHalt("simulated stop")
                return {"data": [{"id": "77", "username": "q77", "name": "Q"}]}
            return {"data": []}
        return super().get(path, params, kind, endpoint)


rc3 = RefCli()
pid3 = stash_(c3, {"data": [{**tweet(5001), "referenced_tweets": [{"type": "quoted", "id": "5002"}]}]}, "manual")
try:
    sync.finish_payload(rc3, c3, pid3)
except BudgetHalt:
    pass
sync.replay_pending(rc3, c3)
check("K3 resume reuses the stashed quoted post: one lookup, both stored, nothing left stashed",
      rc3.ref_calls == 1 and c3.execute("SELECT COUNT(*) FROM tweets WHERE tweet_id IN ('5001','5002')").fetchone()[0] == 2
      and c3.execute("SELECT COUNT(*) FROM pending_payloads").fetchone()[0] == 0, rc3.ref_calls)

# ---- K5 "last N" counts posts the settings keep --------------------------------------------


class QuoteTimeline(TimelineCli):
    def __init__(self, ids, quotes, uid, **kw):
        super().__init__(ids, **kw)
        self.quotes, self.uid = {int(q) for q in quotes}, uid

    def get(self, path, params, kind, endpoint=None):
        r = super().get(path, params, kind, endpoint)
        for t in r.get("data") or []:
            t["author_id"] = self.uid
            if int(t["id"]) in self.quotes:
                t["referenced_tweets"] = [{"type": "quoted", "id": "1"}]
        if endpoint and path.endswith("/tweets"):        # the request log, as XClient writes it
            log_request(self.uid, endpoint, params.get("until_id"), len(r.get("data") or []))
        return r


def log_request(uid, endpoint, until, items):
    conn.execute("""INSERT INTO api_calls(called_at, job_key, endpoint, http_status, items_returned, params_json)
                    VALUES(datetime('now'), ?, ?, 200, ?, ?)""",
                 (f"user:{uid}", endpoint, items, json.dumps({"until_id": str(until)} if until else {})))


def last_n_case(uid, n, kinds, runs):
    """kinds: 'q'/'o' per post, newest first. runs: list of fail_after_pages (None = no failure)."""
    with tx(conn):
        upsert_user(conn, {"id": uid, "username": f"u{uid}", "name": uid})
    watch.add_watch(conn, uid, "count", n, quotes=False)
    start = int(conn.execute("SELECT from_id FROM user_coverage WHERE user_id=?", (uid,)).fetchone()[0])
    ids = [start - (k + 1) * 1000 for k in range(len(kinds))]
    quotes = [i for i, k in zip(ids, kinds) if k == "q"]
    for fail in runs:
        try:
            watch.sync_user(QuoteTimeline(ids, quotes, uid, page=2, fail_after_pages=fail), conn, cfg, uid)
        except BudgetHalt:
            pass
    stored = {int(r[0]) for r in conn.execute("SELECT tweet_id FROM tweets WHERE author_id=?", (uid,))}
    w = conn.execute("SELECT * FROM watch_users WHERE user_id=?", (uid,)).fetchone()
    low = min(int(r[0]) for r in conn.execute("SELECT from_id FROM user_coverage WHERE user_id=?", (uid,)))
    return ids, stored, w, low


ids5, st5, w5, _ = last_n_case("51", 1, "qo", [None])
check("K5 quotes off + last 1: the original under a quote is stored",
      st5 == {ids5[1]} and w5["backfill_done"] == 1 and w5["backfill_kept"] == 1 and w5["backfill_progress"] == 2, (st5, ids5))
ids5, st5, w5, _ = last_n_case("52", 1, "qqoo", [None])
check("K5 a page that is all filtered keeps paging", st5 == {ids5[2]} and w5["backfill_done"] == 1, st5)
# interrupted after two backfill pages (q o | q q), then resumed
ids5, st5, w5, low5 = last_n_case("53", 2, "qoqqoo", [2, None])
check("K5 interrupted 'last 2' resumes below what it read and stops at the 2nd kept post",
      st5 == {ids5[1], ids5[4]} and w5["backfill_done"] == 1 and w5["backfill_kept"] == 2, (st5, ids5))
check("K5 coverage ends at the last post checked (older ones stay unread for a larger N)",
      low5 == ids5[4], (low5, ids5))

# ---- K6 two expired cursors in a row keep X's order (bookmarks, likes, my posts) -----------
many_new = list(range(30549, 30399, -1))           # 150 new items: more than one page
want6 = [str(i) for i in many_new + old_ids]
setup_mod.missing_scopes = lambda cfg_: set()
for prefix_, kind_ in (("bookmarks", None), ("likes", "like"), ("mine", "mine")):
    c6 = fresh_db(f"c6{prefix_}")

    def run6(cli_, c_=c6, kind_=kind_):
        try:
            return (sync.sync_bookmarks(cli_, c_, cfg) if kind_ is None
                    else owned_mod.sync_owned(cli_, c_, cfg, kind_))
        except BudgetHalt:
            return None
    run6(ListCli(old_ids, prefix=prefix_, fail_tok="t100"))                      # first read stops
    run6(ListCli(many_new + old_ids, prefix=prefix_, pfx="s", fail_tok="s100"))  # re-read stops too
    r6 = run6(ListCli(many_new + old_ids, prefix=prefix_, pfx="u"))               # cursor expired again
    sql6 = (BM_ORDER if kind_ is None else
            f"SELECT tweet_id FROM owned_items WHERE kind='{kind_}' ORDER BY seq DESC")
    got6 = order(c6, sql6)
    done6 = get_meta(c6, "bookmarks_backfill_done" if kind_ is None else f"{prefix_}_backfill_done")
    check(f"K6 {prefix_}: two expired cursors in a row: complete, X's order, no duplicates",
          got6 == want6 and done6 == "1" and r6 and r6.get("reread"),
          (len(got6), next((k for k, (a, b) in enumerate(zip(got6, want6)) if a != b), None)))
setup_mod.missing_scopes = orig_missing

# ---- K7 "last N" from an older version (progress counted filtered quotes too) --------------
with tx(conn):
    upsert_user(conn, {"id": "54", "username": "u54", "name": "54"})
watch.add_watch(conn, "54", "count", 3, quotes=False)
start7 = int(conn.execute("SELECT from_id FROM user_coverage WHERE user_id='54'").fetchone()[0])
ids7 = [start7 - (k + 1) * 1000 for k in range(6)]               # q q o o o o, newest first
try:
    watch.sync_user(QuoteTimeline(ids7, ids7[:2], "54", page=2, fail_after_pages=1), conn, cfg, "54")
except BudgetHalt:
    pass
# what the older version left after reading the page of 2 quotes: progress 2, no kept counter
check("K7 setup: one page of quotes read, nothing kept",
      conn.execute("SELECT backfill_progress, backfill_kept FROM watch_users WHERE user_id='54'").fetchone()[:] == (2, 0))
conn.execute("UPDATE watch_users SET backfill_kept=NULL WHERE user_id='54'")
tl7 = QuoteTimeline(ids7, ids7[:2], "54", page=2)
watch.sync_user(tl7, conn, cfg, "54")
st7 = {int(r[0]) for r in conn.execute("SELECT tweet_id FROM tweets WHERE author_id='54'")}
w7 = conn.execute("SELECT * FROM watch_users WHERE user_id='54'").fetchone()
check("K7 upgraded 'last 3' still stores 3 kept posts, without re-reading the quotes",
      st7 == set(ids7[2:5]) and w7["backfill_done"] == 1 and w7["backfill_kept"] == 3 and w7["backfill_progress"] == 5
      and all(int(c.get("until_id", 0)) <= ids7[1] for c in tl7.calls if "since_id" not in c), (st7, dict(w7)))

# ---- K8 the "last N" estimate says skipped quotes are billed too ---------------------------
e_on = watch.estimate(cfg, {"tweet_count": 5000}, "count", 1)
e_off = watch.estimate(cfg, {"tweet_count": 5000}, "count", 1, quotes=False)
check("K8 quotes off: estimate is bounded by the timeline (3200) and explains why",
      e_on["max_posts"] == 5 and "note" not in e_on and e_off["max_posts"] == 3200
      and "引用" in e_off["note"] and e_off["max_usd"] > e_on["max_usd"], e_off)
r8 = lan.post("/api/watch/estimate", json={"user_id": "54", "mode": "count", "value": 2, "quotes": False}).json()
check("K8 the web estimate passes the quotes setting", "note" in r8 and r8["keep_posts"] == 2, r8)
watch.add_watch(conn, "54", "count", 5, quotes=False)
ch8 = watch.backfill_change(cfg, conn, "54", "count", 9)
check("K8 changing 'last N' with quotes off carries the note", "引用" in ch8.get("note", ""), ch8)

def older_ids(uid, n):
    """Post ids clearly older than the account's added_at (an hour before), so a check against
    added_at never depends on two clock reads landing in the same millisecond."""
    w = conn.execute("SELECT added_at FROM watch_users WHERE user_id=?", (uid,)).fetchone()
    start = int(conn.execute("SELECT MIN(CAST(from_id AS INTEGER)) FROM user_coverage WHERE user_id=?", (uid,)).fetchone()[0])
    added = datetime.fromisoformat(w["added_at"].replace("Z", "+00:00"))
    base = min(start, int(watch.snowflake_at(added - timedelta(hours=1))))
    base -= int(uid) * 10 ** 6            # accounts added in the same millisecond get distinct ids
    return [base - (k + 1) * 1000 for k in range(n)]


# ---- K9 a "last N" that an older version ended short is flagged, not silently re-run --------
with tx(conn):
    upsert_user(conn, {"id": "61", "username": "u61", "name": "61"})
watch.add_watch(conn, "61", "count", 1, quotes=False)
start9 = int(conn.execute("SELECT from_id FROM user_coverage WHERE user_id='61'").fetchone()[0])
ids9 = [start9 - 1000, start9 - 2000]                                # quote, then original
# what the older version left: the quote read and counted as 1 of 1, marked done, nothing kept
with tx(conn):
    watch._add_coverage(conn, "61", str(ids9[0]), str(start9), key=watch._wkey(
        conn.execute("SELECT * FROM watch_users WHERE user_id='61'").fetchone()))
    conn.execute("UPDATE watch_users SET backfill_progress=1, backfill_done=1, backfill_kept=NULL WHERE user_id='61'")
connect(cfg.db_path).close()                                         # upgrade: migration runs
w9 = conn.execute("SELECT * FROM watch_users WHERE user_id='61'").fetchone()
listed9 = next(x for x in lan.get("/api/watch").json() if x["user_id"] == "61")
check("K9 upgrade flags the short 'last 1' (kept 0) and keeps it done until the user confirms",
      w9["backfill_kept"] == 0 and w9["backfill_check"] == 1 and w9["backfill_done"] == 1
      and listed9["backfill_check"] == 1, dict(w9))
ch9 = watch.backfill_change(cfg, conn, "61", "count", 1)
check("K9 re-applying shows a cost (with the quotes note) before anything is read",
      not ch9["covered"] and ch9["max_usd"] > 0 and "引用" in ch9.get("note", ""), ch9)
watch.set_backfill(conn, "61", "count", 1)
tl9 = QuoteTimeline(ids9, ids9[:1], "61", page=2)
watch.sync_user(tl9, conn, cfg, "61")
w9 = conn.execute("SELECT * FROM watch_users WHERE user_id='61'").fetchone()
st9 = {int(r[0]) for r in conn.execute("SELECT tweet_id FROM tweets WHERE author_id='61'")}
check("K9 after confirming, the original is stored without re-reading the quote",
      st9 == {ids9[1]} and w9["backfill_done"] == 1 and w9["backfill_check"] == 0
      and all(int(c.get("until_id", 0)) <= ids9[0] for c in tl9.calls if "since_id" not in c), (st9, dict(w9)))

# ---- K10 an older "last N months" in progress: kept posts are counted before new ones -------
with tx(conn):
    upsert_user(conn, {"id": "62", "username": "u62", "name": "62"})
watch.add_watch(conn, "62", "months", 1)
ids10 = older_ids("62", 4)
try:
    watch.sync_user(QuoteTimeline(ids10, [], "62", page=2, fail_after_pages=1), conn, cfg, "62")
except BudgetHalt:
    pass
conn.execute("UPDATE watch_users SET backfill_kept=NULL WHERE user_id='62'")    # older version
connect(cfg.db_path).close()
watch.sync_user(QuoteTimeline(ids10, [], "62", page=2), conn, cfg, "62")
w10 = conn.execute("SELECT * FROM watch_users WHERE user_id='62'").fetchone()
check("K10 upgraded months backfill counts the 2 stored before + 2 after", w10["backfill_kept"] == 4, dict(w10))
watch.set_backfill(conn, "62", "count", 4)
tl10 = QuoteTimeline(ids10 + [ids10[-1] - 9000, ids10[-1] - 10000], [], "62", page=2)
watch.sync_user(tl10, conn, cfg, "62")
n10 = conn.execute("SELECT COUNT(*) FROM tweets WHERE author_id='62'").fetchone()[0]
check("K10 switching to 'last 4' then reads nothing more", n10 == 4 and not [c for c in tl10.calls if "since_id" not in c],
      (n10, len(tl10.calls)))

# ---- K11 new items between two stored ones with consecutive numbers keep X's order ----------
setup_mod.missing_scopes = lambda cfg_: set()
for prefix_, kind_ in (("bookmarks", None), ("likes", "like"), ("mine", "mine")):
    c11 = fresh_db(f"c11{prefix_}")

    def run11(cli_, c_=c11, kind_=kind_):
        try:
            return (sync.sync_bookmarks(cli_, c_, cfg) if kind_ is None
                    else owned_mod.sync_owned(cli_, c_, cfg, kind_))
        except BudgetHalt:
            return None
    run11(ListCli([31006, 31004, 31003, 31001], prefix=prefix_, size=3, fail_tok="t3"))   # stores A B C
    final = [31006, 31010, 31009, 31004, 31003, 31001]                                 # A X Y B C D
    run11(ListCli(final, prefix=prefix_, size=3, pfx="s"))                              # cursor expired
    sql11 = (BM_ORDER if kind_ is None else
             f"SELECT tweet_id FROM owned_items WHERE kind='{kind_}' ORDER BY seq DESC")
    seqs = [r[0] for r in c11.execute(sql11.replace("SELECT tweet_id", "SELECT seq"))]
    check(f"K11 {prefix_}: A X Y B C D in X's order, all numbers distinct",
          order(c11, sql11) == [str(i) for i in final] and len(set(seqs)) == len(seqs), (order(c11, sql11), seqs))
setup_mod.missing_scopes = orig_missing

# ---- K12 upgrade counts pages an older version paid for but had not stored yet -------------
with tx(conn):
    upsert_user(conn, {"id": "71", "username": "u71", "name": "71"})
watch.add_watch(conn, "71", "count", 8)
w12 = conn.execute("SELECT * FROM watch_users WHERE user_id='71'").fetchone()
start12 = int(conn.execute("SELECT from_id FROM user_coverage WHERE user_id='71'").fetchone()[0])
ids12 = older_ids("71", 14)
# older version: page of 4 stashed with its progress + coverage, then interrupted before storing
pid12 = stash_(conn, {"data": [{**tweet(i, "71")} for i in ids12[:4]]}, "user", "71", also=lambda c: (
    watch._add_coverage(c, "71", str(ids12[3]), str(start12), key=watch._wkey(w12)),
    c.execute("UPDATE watch_users SET backfill_progress=4, backfill_kept=NULL WHERE user_id='71'")))
connect(cfg.db_path).close()
k12 = conn.execute("SELECT backfill_kept FROM watch_users WHERE user_id='71'").fetchone()[0]
tl12 = QuoteTimeline(ids12, [], "71", page=4)
sync.finish_payload(tl12, conn, pid12)                 # what the next job's replay does
watch.sync_user(tl12, conn, cfg, "71")
n12 = conn.execute("SELECT COUNT(*) FROM tweets WHERE author_id='71'").fetchone()[0]
check("K12 stashed-but-unstored page counts toward 'last 8': 8 stored, not 12", k12 == 4 and n12 == 8, (k12, n12))

# ---- K13 an older "last N" that ended because X had no more posts is not flagged -----------
with tx(conn):
    upsert_user(conn, {"id": "72", "username": "u72", "name": "72"})
watch.add_watch(conn, "72", "count", 3, quotes=False)
id13 = older_ids("72", 1)[0]
w13 = conn.execute("SELECT * FROM watch_users WHERE user_id='72'").fetchone()
start13 = int(conn.execute("SELECT from_id FROM user_coverage WHERE user_id='72'").fetchone()[0])
pid13 = stash_(conn, {"data": [tweet(id13, "72")]}, "user", "72", also=lambda c: watch._add_coverage(
    c, "72", str(id13), str(start13), key=watch._wkey(w13)))         # the old run's page and its coverage
log_request("72", "users/tweets:backfill-count", start13, 1)
sync.finish_payload(tl12, conn, pid13)
conn.execute("UPDATE watch_users SET backfill_progress=1, backfill_done=1, backfill_kept=NULL WHERE user_id='72'")
connect(cfg.db_path).close()
w13 = conn.execute("SELECT * FROM watch_users WHERE user_id='72'").fetchone()
check("K13 old 'last 3' that read only 1 (timeline ended) is complete, not flagged",
      w13["backfill_kept"] == 1 and w13["backfill_check"] == 0, dict(w13))

# ---- K14 repair what the first version of the migration wrote (review branch 82eaa79) -------
with tx(conn):
    upsert_user(conn, {"id": "73", "username": "u73", "name": "73"})
watch.add_watch(conn, "73", "count", 8, quotes=False)
w14 = conn.execute("SELECT * FROM watch_users WHERE user_id='73'").fetchone()
ids14 = older_ids("73", 14)
start14 = int(conn.execute("SELECT from_id FROM user_coverage WHERE user_id='73'").fetchone()[0])
pid14 = stash_(conn, {"data": [tweet(i, "73") for i in ids14[:4]]}, "user", "73", also=lambda c: (
    watch._add_coverage(c, "73", str(ids14[3]), str(start14), key=watch._wkey(w14)),
    c.execute("UPDATE watch_users SET backfill_progress=4 WHERE user_id='73'")))
log_request("73", "users/tweets:backfill-count", start14, 4)
# 82eaa79 counted 0 (stash skipped); a 'last 1' that had simply ended was flagged as short
conn.execute("UPDATE watch_users SET backfill_kept=0 WHERE user_id='73'")
conn.execute("UPDATE watch_users SET backfill_check=1 WHERE user_id='72'")
set_meta(conn, "backfill_kept_fix", None)
connect(cfg.db_path).close()
k14 = conn.execute("SELECT backfill_kept FROM watch_users WHERE user_id='73'").fetchone()[0]
tl14 = QuoteTimeline(ids14, [], "73", page=4)
sync.finish_payload(tl14, conn, pid14)
watch.sync_user(tl14, conn, cfg, "73")
n14 = conn.execute("SELECT COUNT(*) FROM tweets WHERE author_id='73'").fetchone()[0]
check("K14 counts left by the first migration are repaired once: 'last 8' stores 8, wrong flag cleared",
      k14 == 4 and n14 == 8 and conn.execute("SELECT backfill_check FROM watch_users WHERE user_id='72'").fetchone()[0] == 0
      and get_meta(conn, "backfill_kept_fix") == "2", (k14, n14))

# ---- K15 a stashed post deleted locally does not count toward "last N" -----------------------
with tx(conn):
    upsert_user(conn, {"id": "74", "username": "u74", "name": "74"})
watch.add_watch(conn, "74", "count", 8)
w15 = conn.execute("SELECT * FROM watch_users WHERE user_id='74'").fetchone()
ids15 = older_ids("74", 14)
start15 = int(conn.execute("SELECT from_id FROM user_coverage WHERE user_id='74'").fetchone()[0])
pid15 = stash_(conn, {"data": [tweet(i, "74") for i in ids15[:4]]}, "user", "74", also=lambda c: (
    watch._add_coverage(c, "74", str(ids15[3]), str(start15), key=watch._wkey(w15)),
    c.execute("UPDATE watch_users SET backfill_progress=4, backfill_kept=NULL WHERE user_id='74'")))
conn.execute("INSERT INTO ignored_tweets(tweet_id, ignored_at) VALUES(?, datetime('now'))", (str(ids15[1]),))
connect(cfg.db_path).close()
k15 = conn.execute("SELECT backfill_kept FROM watch_users WHERE user_id='74'").fetchone()[0]
tl15 = QuoteTimeline(ids15, [], "74", page=4)
sync.finish_payload(tl15, conn, pid15)
watch.sync_user(tl15, conn, cfg, "74")
n15 = conn.execute("SELECT COUNT(*) FROM tweets WHERE author_id='74'").fetchone()[0]
check("K15 deleted post in a stashed page is not counted: 'last 8' still stores 8", k15 == 3 and n15 == 8, (k15, n15))

# ---- K16 the repair also fixes counts left after the stash was already stored, and counts
#          that included a deleted post (databases opened by 82eaa79 / 64224fb) ---------------
def stashed_legacy(uid, n_new, deleted=None):
    with tx(conn):
        upsert_user(conn, {"id": uid, "username": f"u{uid}", "name": uid})
    watch.add_watch(conn, uid, "count", 8)
    w_ = conn.execute("SELECT * FROM watch_users WHERE user_id=?", (uid,)).fetchone()
    ids_ = older_ids(uid, 14)
    start_ = int(conn.execute("SELECT from_id FROM user_coverage WHERE user_id=?", (uid,)).fetchone()[0])
    pid_ = stash_(conn, {"data": [tweet(i, uid) for i in ids_[:4]]}, "user", uid, also=lambda c: (
        watch._add_coverage(c, uid, str(ids_[3]), str(start_), key=watch._wkey(w_)),
        c.execute("UPDATE watch_users SET backfill_progress=4 WHERE user_id=?", (uid,))))
    if deleted is not None:
        conn.execute("INSERT INTO ignored_tweets(tweet_id, ignored_at) VALUES(?, datetime('now'))", (str(ids_[deleted]),))
    return ids_, pid_


ids16a, pid16a = stashed_legacy("75", 4)
sync.finish_payload(QuoteTimeline(ids16a, [], "75", page=4), conn, pid16a)   # 82eaa79 replayed the page
conn.execute("UPDATE watch_users SET backfill_kept=0 WHERE user_id='75'")    # ... after counting 0
ids16b, pid16b = stashed_legacy("76", 4, deleted=1)
conn.execute("UPDATE watch_users SET backfill_kept=4 WHERE user_id='76'")    # 64224fb counted the deleted one
set_meta(conn, "backfill_kept_fix", 1)                                         # repair of 7d0c3c1 already ran
connect(cfg.db_path).close()
k16 = {u: conn.execute("SELECT backfill_kept FROM watch_users WHERE user_id=?", (u,)).fetchone()[0] for u in ("75", "76")}
tl16b = QuoteTimeline(ids16b, [], "76", page=4)
sync.finish_payload(tl16b, conn, pid16b)
watch.sync_user(QuoteTimeline(ids16a, [], "75", page=4), conn, cfg, "75")
watch.sync_user(tl16b, conn, cfg, "76")
n16 = {u: conn.execute("SELECT COUNT(*) FROM tweets WHERE author_id=?", (u,)).fetchone()[0] for u in ("75", "76")}
check("K16 repair recounts: stash already stored -> 4, deleted post excluded -> 3; both 'last 8' store 8",
      k16 == {"75": 4, "76": 3} and n16 == {"75": 8, "76": 8} and get_meta(conn, "backfill_kept_fix") == "2", (k16, n16))

# ---- K17 control: quotes stored earlier (quotes kept) do not count toward a later "last N"
#          that skips quotes, also when a review-build database is recounted -----------------
with tx(conn):
    upsert_user(conn, {"id": "78", "username": "u78", "name": "78"})
watch.add_watch(conn, "78", "count", 2, quotes=True)
ids17 = older_ids("78", 9)          # q q (stored while quotes were kept) q q (skipped later) o o o o o


class StopAfterFirstOriginal(QuoteTimeline):
    """Interrupts the run on the request after the page holding the first original."""
    def get(self, path, params, kind, endpoint=None):
        if getattr(self, "seen_original", False) and path.endswith("/tweets"):
            raise BudgetHalt("simulated stop")
        r = super().get(path, params, kind, endpoint)
        if any(t["id"] == str(ids17[4]) for t in r.get("data") or []):
            self.seen_original = True
        return r


watch.sync_user(QuoteTimeline(ids17, ids17[:4], "78", page=1), conn, cfg, "78")       # stores the newest 2 quotes
watch.add_watch(conn, "78", "count", 4, quotes=False)                                 # then: skip quotes, last 4
try:
    watch.sync_user(StopAfterFirstOriginal(ids17, ids17[:4], "78", page=1), conn, cfg, "78")
except BudgetHalt:
    pass
before17 = conn.execute("SELECT backfill_kept FROM watch_users WHERE user_id='78'").fetchone()[0]
set_meta(conn, "backfill_kept_fix", 1)                       # a review-build database being upgraded
connect(cfg.db_path).close()
after17 = conn.execute("SELECT backfill_kept FROM watch_users WHERE user_id='78'").fetchone()[0]
watch.sync_user(QuoteTimeline(ids17, ids17[:4], "78", page=1), conn, cfg, "78")
orig17 = conn.execute("SELECT COUNT(*) FROM tweets WHERE author_id='78' AND quoted_id IS NULL").fetchone()[0]
w17 = conn.execute("SELECT * FROM watch_users WHERE user_id='78'").fetchone()
check("K17 earlier quotes are not counted: kept stays 1 through the upgrade, 4 originals stored",
      before17 == 1 and after17 == 1 and orig17 == 4 and w17["backfill_done"] == 1, (before17, after17, orig17))

# ---- K18 a database coming from a release is counted once and not recounted ----------------
fresh18 = TMP / "release.db"
c18 = connect(fresh18)
check("K18 a new / release database skips the review-build repair",
      get_meta(c18, "backfill_kept_fix") == "2"
      and "backfill_check" in {r[1] for r in c18.execute("PRAGMA table_info(watch_users)")})
c18.close()

# ---- K19 / K20 release database: filters widened after an incremental sync, so the backfill
#          started where the old filters last synced (not at added_at), then interrupted -------
def widened_backfill(uid, *, quotes_after, replies_after, quote_ids_every=0):
    with tx(conn):
        upsert_user(conn, {"id": uid, "username": f"u{uid}", "name": uid})
    watch.add_watch(conn, uid, "now", None, quotes=False)
    w0 = conn.execute("SELECT * FROM watch_users WHERE user_id=?", (uid,)).fetchone()
    start_ = int(conn.execute("SELECT from_id FROM user_coverage WHERE user_id=?", (uid,)).fetchone()[0])
    top_ = start_ + 50_000_000 + int(uid) * 10 ** 6
    with tx(conn):                                   # an incremental sync with the old filters
        watch._add_coverage(conn, uid, str(start_), str(top_), key=watch._wkey(w0))
    watch.add_watch(conn, uid, "count", 8, quotes=quotes_after, replies=replies_after)   # history read again
    ids_ = [top_ - (k + 1) * 1000 for k in range(16)]
    quotes_ = ids_[::quote_ids_every] if quote_ids_every else []
    try:
        watch.sync_user(QuoteTimeline(ids_, quotes_, uid, page=4, fail_after_pages=1), conn, cfg, uid)
    except BudgetHalt:
        pass
    live = conn.execute("SELECT backfill_kept FROM watch_users WHERE user_id=?", (uid,)).fetchone()[0]
    conn.execute("UPDATE watch_users SET backfill_kept=NULL WHERE user_id=?", (uid,))   # as from 54441eb
    connect(cfg.db_path).close()
    up = conn.execute("SELECT backfill_kept FROM watch_users WHERE user_id=?", (uid,)).fetchone()[0]
    watch.sync_user(QuoteTimeline(ids_, quotes_, uid, page=4), conn, cfg, uid)
    stored = conn.execute("SELECT COUNT(*) FROM tweets WHERE author_id=?", (uid,)).fetchone()[0]
    return live, up, stored, ids_[0] > start_


live19, up19, n19, above19 = widened_backfill("81", quotes_after=True, replies_after=False)
check("K19 quotes turned on after a sync: the 4 posts read count after the upgrade, 'last 8' stores 8",
      above19 and live19 == 4 and up19 == 4 and n19 == 8, (live19, up19, n19))
live20, up20, n20, _ = widened_backfill("82", quotes_after=False, replies_after=True, quote_ids_every=4)
check("K20 same with quotes skipped (count from the old filters' end): 3 kept stay 3, 8 originals stored",
      live20 == 3 and up20 == 3 and n20 == 8, (live20, up20, n20))

w21 = dict(conn.execute("SELECT * FROM watch_users WHERE user_id='82'").fetchone())
for k_, (until_, items_) in enumerate([(900_000, 5), (800_000, 5), (700_000, 4), (600_000, 4)]):
    log_request("82x", "users/tweets:backfill-count", until_, items_)
w21["user_id"] = "82x"
check("K21 the batch start is where the last requests add up to what it read",
      watch._batch_origin(conn, w21, 8) == 700_000 and watch._batch_origin(conn, w21, 9) == 800_000
      and watch._batch_origin(conn, w21, 99) is None)

# ---- K22 / K23 release database: account re-added for a second "last N" batch -------------
def readded_batch(uid, drop_log=False):
    with tx(conn):
        upsert_user(conn, {"id": uid, "username": f"u{uid}", "name": uid})
    watch.add_watch(conn, uid, "count", 4, quotes=False)
    ids_ = older_ids(uid, 20)                                   # o o o o | q o q o | o x 12
    quotes_ = [ids_[4], ids_[6]]
    watch.sync_user(QuoteTimeline(ids_, quotes_, uid, page=4), conn, cfg, uid)       # batch 1: 4 originals
    watch.add_watch(conn, uid, "count", 8, quotes=False)                             # re-added: batch 2
    try:
        watch.sync_user(QuoteTimeline(ids_, quotes_, uid, page=4, fail_after_pages=1), conn, cfg, uid)
    except BudgetHalt:
        pass
    live = conn.execute("SELECT backfill_kept FROM watch_users WHERE user_id=?", (uid,)).fetchone()[0]
    conn.execute("UPDATE watch_users SET backfill_kept=NULL WHERE user_id=?", (uid,))   # as from 54441eb
    if drop_log:
        conn.execute("DELETE FROM api_calls WHERE job_key=?", (f"user:{uid}",))
    connect(cfg.db_path).close()
    return ids_, quotes_, live


ids22, q22, live22 = readded_batch("84")
w22 = conn.execute("SELECT * FROM watch_users WHERE user_id='84'").fetchone()
watch.sync_user(QuoteTimeline(ids22, q22, "84", page=4), conn, cfg, "84")
n22 = conn.execute("SELECT COUNT(*) FROM tweets WHERE author_id='84'").fetchone()[0]
check("K22 re-added account: only this batch counts (2), so batch 2 still stores 8 (12 in all)",
      live22 == 2 and w22["backfill_kept"] == 2 and w22["backfill_check"] == 0 and n22 == 12,
      (live22, w22["backfill_kept"], n22))

ids23, q23, _ = readded_batch("85", drop_log=True)
w23 = conn.execute("SELECT * FROM watch_users WHERE user_id='85'").fetchone()
tl23 = QuoteTimeline(ids23, q23, "85", page=4)
r23 = watch.sync_user(tl23, conn, cfg, "85")
listed23 = next(x for x in lan.get("/api/watch").json() if x["user_id"] == "85")
check("K23 no request log to tell the batch apart: the backfill pauses and asks, nothing is read",
      w23["backfill_check"] == 1 and w23["backfill_done"] == 0 and r23.get("backfill") == {"paused": "needs confirmation"}
      and not [c for c in tl23.calls if "since_id" not in c] and listed23["backfill_check"] == 1, (dict(w23), r23))
ch23 = watch.backfill_change(cfg, conn, "85", "count", 8)
watch.set_backfill(conn, "85", "count", 8)
watch.sync_user(QuoteTimeline(ids23, q23, "85", page=4), conn, cfg, "85")
n23 = conn.execute("SELECT COUNT(*) FROM tweets WHERE author_id='85'").fetchone()[0]
check("K23 after the user confirms (cost shown first), it stores 8 more as the page said",
      not ch23["covered"] and ch23["max_usd"] > 0 and n23 == 4 + 2 + 8, (ch23, n23))

# ---- K4 a budget halt in the paid part still downloads media of posts already stored -------
from xbackup import jobs as jobs_mod  # noqa: E402


class MediaPageCli(ListCli):
    def get(self, path, params, kind, endpoint=None):
        r = super().get(path, params, kind, endpoint)
        if endpoint.startswith("bookmarks:"):
            for t in r["data"]:
                t["attachments"] = {"media_keys": [f"mk{t['id']}"]}
            r["includes"] = {"media": [{"media_key": f"mk{t['id']}", "type": "photo",
                                        "url": f"https://pbs.twimg.com/media/{t['id']}.jpg"} for t in r["data"]]}
        return r


orig_sb, orig_rm, orig_bal4 = jobs_mod.sync_bookmarks, jobs_mod.run_media, XClient.balance
XClient.balance = lambda self, record=True: 100.0
set_meta(conn, "bookmarks_inc_resume", None)
conn.execute("UPDATE sync_state SET cursor=NULL WHERE job_key='bookmarks'")
seen4 = []
jobs_mod.sync_bookmarks = lambda cli_, c_, cfg_: sync.sync_bookmarks(
    MediaPageCli([9702, 9701], size=1, fail_tok="t1"), c_, cfg_)


def fake_media(c_, cfg_, **k):
    seen4.append(c_.execute("SELECT download_status FROM media WHERE media_key='mk9702'").fetchone())
    return {"done": 1}


jobs_mod.run_media = fake_media
try:
    jobs_mod.run(cfg, "bookmarks")
    halted4 = False
except BudgetHalt:
    halted4 = True
row4 = conn.execute("SELECT status, summary_json FROM job_runs WHERE job_key='bookmarks' ORDER BY id DESC").fetchone()
check("K4 budget halt: media of the stored page still runs, the job still reports 'halted'",
      halted4 and seen4 and seen4[0] is not None and seen4[0][0] == "pending" and row4["status"] == "halted"
      and json.loads(row4["summary_json"]).get("media") == {"done": 1}, (seen4, dict(row4)))


def media_down(c_, cfg_, **k):
    raise RuntimeError("cdn down")


def halt_now(cli_, c_, cfg_):
    raise BudgetHalt("simulated stop")


jobs_mod.sync_bookmarks, jobs_mod.run_media = halt_now, media_down
try:
    jobs_mod.run(cfg, "bookmarks")
    err4 = None
except Exception as e:
    err4 = e
row4 = conn.execute("SELECT status, summary_json FROM job_runs WHERE job_key='bookmarks' ORDER BY id DESC").fetchone()
check("K4 media failing too: both errors can be found (halt raised, media error in the record)",
      isinstance(err4, BudgetHalt) and row4["status"] == "halted"
      and "cdn down" in json.loads(row4["summary_json"])["media"]["error"], (err4, dict(row4)))
jobs_mod.sync_bookmarks, jobs_mod.run_media, XClient.balance = orig_sb, orig_rm, orig_bal4

# =========================== folder paging + cost confirmation (2026-12-18) =================
# X began returning next_token for folders in December 2026: one daily check suddenly saw (and
# paid for) the whole history of every folder.
class PagedFolders(FakeCli):
    """20 ids per page, newest first, a next_token on every page but the last (like X now)."""
    def __init__(self, folders, legacy=False, loop=False):
        super().__init__([], folders=folders)
        self.legacy, self.loop, self.pages_read = legacy, loop, 0

    def get(self, path, params, kind, endpoint=None):
        if endpoint != "bookmarks/folder_posts":
            return super().get(path, params, kind, endpoint)
        self.pages_read += 1
        assert self.pages_read < 500, "endless paging"
        ids, at = self.folders[path.rsplit("/", 1)[1]], int(params.get("pagination_token", "0"))
        more = at + 20 < len(ids) and not self.legacy
        return {"data": [{"id": i} for i in ids[at:at + 20]],
                "meta": {"next_token": "0" if self.loop else str(at + 20)} if more else {}}

    def asked(self):
        return [i for batch in self.lookups for i in batch]


fp_db = connect(TMP / "folder-paging.db")
with tx(fp_db):
    upsert_user(fp_db, {"id": "1", "username": "a", "name": "A"})
    fp_db.execute("INSERT INTO x_folders(folder_id,name,media_policy) VALUES('P','P','download')")
set_meta(fp_db, "my_user_id", "999")
hist = [str(700000 - i) for i in range(947)]

c_ = PagedFolders({"P": hist}, legacy=True)
rep = sync.sync_folders(c_, fp_db, cfg)["P"]
check("FP1 a small check is fetched without asking", len(c_.asked()) == 20 and rep["held"] == 0, rep)
fp_db.execute("UPDATE x_folders SET listed_to_end=0")        # state written by earlier versions

c_ = PagedFolders({"P": hist})
rep = sync.sync_folders(c_, fp_db, cfg)["P"]
check("FP2 the whole history appears: listed, nothing paid, held for the user",
      c_.asked() == [] and rep["returned"] == 947 and rep["held"] == 927 and c_.pages_read == 48, (rep, c_.pages_read))
hs = impact.held_summary(cfg, fp_db)
pv = impact.preview(cfg, fp_db, {"folder_held:P": True})
check("FP3 the held cost is shown and adds up", hs["posts"] == 927 and abs(hs["usd"] - pv["once_usd"]) < 0.01
      and abs(pv["once_usd"] - 927 * impact.folder_post_cost(cfg, fp_db)) < 0.01 and pv["costs_money"], (hs, pv))

newer = ["700002", "700001"] + hist
c_ = PagedFolders({"P": newer})
rep = sync.sync_folders(c_, fp_db, cfg)["P"]
check("FP4 next check stops at the first page without anything new, fetches only the new posts",
      c_.pages_read == 2 and c_.asked() == ["700002", "700001"] and rep["held"] == 927, (c_.pages_read, c_.asked()))
c_ = PagedFolders({"P": newer})
sync.sync_folders(c_, fp_db, cfg)
check("FP5 nothing new: one page, nothing paid", c_.pages_read == 1 and c_.asked() == [], c_.pages_read)


class StopsSecond(PagedFolders):
    def get(self, path, params, kind, endpoint=None):
        if endpoint == "tweets/lookup" and len(self.lookups) == 1:
            raise BudgetHalt("simulated stop")
        return super().get(path, params, kind, endpoint)


c_ = StopsSecond({"P": newer})
try:
    sync.fetch_held(c_, fp_db, "P", sync.held_posts(fp_db, "P"))
    stopped = False
except BudgetHalt:
    stopped = True
c2_ = PagedFolders({"P": newer})
rep = sync.sync_folders(c2_, fp_db, cfg)["P"]
check("FP6 accepted posts survive a budget stop: the next check fetches the rest, none twice",
      stopped and len(c_.asked()) == 100 and len(c2_.asked()) == 827 and not set(c_.asked()) & set(c2_.asked())
      and rep["held"] == 0, (len(c_.asked()), len(c2_.asked())))

# two folders share one allowance; pasted members do not end a listing early; loops end
with tx(fp_db):
    fp_db.execute("INSERT INTO x_folders(folder_id,name,media_policy) VALUES('Q1','Q1','download'),('Q2','Q2','text_only')")
c_ = PagedFolders({"Q1": [str(800000 - i) for i in range(60)], "Q2": [str(810000 - i) for i in range(60)]})
rep = sync.sync_folders(c_, fp_db, cfg)
check("FP7 the limit counts all folders of a check together", len(c_.asked()) == 60 and rep["Q1"]["held"] == 0
      and rep["Q2"]["held"] == 60, {k: v["held"] for k, v in rep.items()})
sync.set_fetch_state(fp_db, "Q2", sync.held_posts(fp_db, "Q2"), "declined")
c_ = PagedFolders({"Q1": [str(800000 - i) for i in range(60)], "Q2": [str(810000 - i) for i in range(60)]})
rep = sync.sync_folders(c_, fp_db, cfg)
check("FP8 declined posts are not fetched or offered again", c_.asked() == [] and rep["Q2"]["held"] == 0)
sync.set_folder_policy(fp_db, "Q2", "skip", accept=True)
pv = impact.preview(cfg, fp_db, {"folder:Q2": "download"})
sync.set_folder_policy(fp_db, "Q2", "download", accept=True)
c_ = PagedFolders({"Q1": [str(800000 - i) for i in range(60)], "Q2": [str(810000 - i) for i in range(60)]})
sync.sync_folders(c_, fp_db, cfg)
check("FP9 skip -> download: cost shown, accepted once, then fetched", pv["once_usd"] > 0 and len(c_.asked()) == 60, pv["items"])

q3 = [str(820000 - i) for i in range(50)]
with tx(fp_db):
    fp_db.execute("INSERT INTO x_folders(folder_id,name,media_policy,listed_to_end) VALUES('Q3','Q3','download',1)")
sync.import_folder(PagedFolders({}), fp_db, "Q3", q3[:20])
c_ = PagedFolders({"Q3": q3})
sync.sync_folders(c_, fp_db, cfg)
check("FP10 a page of pasted links does not end the listing early", len(c_.asked()) == 30 and c_.pages_read == 3, c_.pages_read)
fp_db.execute("UPDATE x_folders SET listed_to_end=0 WHERE folder_id='Q3'")
c_ = PagedFolders({"Q3": q3}, loop=True)
sync.sync_folders(c_, fp_db, cfg)
check("FP11 a repeated page position ends the listing and does not count as the end", c_.pages_read <= 3 and
      fp_db.execute("SELECT listed_to_end FROM x_folders WHERE folder_id='Q3'").fetchone()[0] == 0, c_.pages_read)

# posts X refused are asked again after a week, for free: they neither wait nor use the allowance
with tx(fp_db):
    fp_db.execute("INSERT INTO x_folders(folder_id,name,media_policy) VALUES('Q4','Q4','download')")
    for i in range(150):
        fp_db.execute("INSERT INTO tweet_x_folders(tweet_id,folder_id,position,seen_at) VALUES(?,'Q4',?,'x')", (str(830000 + i), i))
        fp_db.execute("INSERT INTO unavailable_tweets(tweet_id,reason,checked_at) VALUES(?,'Not Found','2026-01-01 00:00:00')", (str(830000 + i),))
c_ = PagedFolders({"Q4": []})
rep = sync.sync_folders(c_, fp_db, cfg)
check("FP12 unavailable posts are retried without asking", len(c_.asked()) == 150 and rep["Q4"]["held"] == 0, rep["Q4"])

# every manual run has a preview
with tx(fp_db):
    upsert_user(fp_db, {"id": "71", "username": "w71", "name": "W", "public_metrics": {"tweet_count": 90000},
                        "created_at": "2020-01-01T00:00:00.000Z"})
    old_ = (datetime.now(timezone.utc) - timedelta(days=40)).isoformat()
    fp_db.execute("INSERT INTO watch_users(user_id,added_at,backfill_mode,backfill_done) VALUES('71',?,'now',1)", (old_,))
    fp_db.execute("INSERT INTO sync_state(job_key,last_run_at) VALUES('user:71',?)",
                  ((datetime.now(timezone.utc) - timedelta(days=2)).isoformat(),))
    for i in range(30):
        tid_, at_x = str(900000 + i), (datetime.now(timezone.utc) - timedelta(days=i, hours=1)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        fp_db.execute("INSERT INTO tweets(tweet_id,author_id,text,created_at,raw_json,first_seen_at) VALUES(?,'71','x',?,'{}','x')", (tid_, at_x))
        fp_db.execute("INSERT INTO tweet_sources(tweet_id,source,first_seen_at) VALUES(?,'user','x')", (tid_,))
pv = impact.preview(cfg, fp_db, {"action:users": True})
check("FP13 accounts: estimated from what they really posted lately (1/day), not the all-time average",
      "约有 2 条" in pv["items"][0]["detail"], pv["items"])
pf, pd = (impact.preview(cfg, fp_db, {k: True}) for k in ("action:folders", "action:daily"))
check("FP14 'run everything' = due parts, all as one-off cost", pd["daily_usd"] == 0 and pf["once_usd"] > 0
      and pd["once_usd"] >= pv["once_usd"] and impact.preview(cfg, fp_db, {"action:user:71": True})["once_usd"] == pv["once_usd"], (pf, pd))
pm = impact.preview(cfg, fp_db, {"action:manual": "900000 990001"})
check("FP15 pasting links: only posts not stored cost", abs(pm["once_usd"] - impact.folder_post_cost(cfg, fp_db)) < 0.001, pm["items"])

# web: the page must have shown the current number
with tx(conn):
    conn.execute("INSERT INTO x_folders(folder_id,name,media_policy) VALUES('WH','WH','download')")
    for i in range(3):
        conn.execute("""INSERT INTO tweet_x_folders(tweet_id,folder_id,position,seen_at,fetch_state)
                        VALUES(?,'WH',?,'x','held')""", (str(840000 + i), i))
rows_ = {f["folder_id"]: f for f in lan.get("/api/folders").json()["folders"]}
check("FP16 web: held posts and their cost are listed", rows_["WH"]["held"]["posts"] == 3 and rows_["WH"]["held"]["usd"] > 0)
started = []
orig_bg = jobs.run_in_background
jobs.run_in_background = lambda cfg_, name, **kw: started.append((name, kw))
codes = [lan.post("/api/folders/WH/held", json=b).status_code for b in
         ({"action": "fetch", "posts": 2}, {"action": "x", "posts": 3}, {"action": "fetch", "posts": 3})]
jobs.run_in_background = orig_bg
check("FP17 web: more posts than shown -> 409; otherwise the fetch starts", codes == [409, 400, 200]
      and started == [("folder-fetch", {"folder_id": "WH", "ids": ["840000", "840001", "840002"]})], (codes, started))
check("FP18 web: declining", lan.post("/api/folders/WH/held", json={"action": "decline", "posts": 3}).json() == {"declined": 3}
      and "held" in lan.get("/api/status").json() and lan.post("/api/folders/WH/held", json={"action": "fetch", "posts": 3}).status_code == 404)

# PR #4 review: only what was confirmed is fetched; a new folder's default policy can cost money
with tx(fp_db):
    fp_db.execute("INSERT INTO x_folders(folder_id,name,media_policy) VALUES('Q5','Q5','download')")
    for i in range(2):
        fp_db.execute("""INSERT INTO tweet_x_folders(tweet_id,folder_id,position,seen_at,fetch_state)
                         VALUES(?,'Q5',?,'x','held')""", (str(850000 + i), i))
c_ = PagedFolders({})
sync.fetch_held(c_, fp_db, "Q5", ["850000"])
check("FP19 a post held after the user confirmed is not fetched", c_.asked() == ["850000"]
      and sync.held_posts(fp_db, "Q5") == ["850001"], c_.asked())
fp_db.execute("UPDATE x_folders SET media_policy='skip'")
free_ = impact.preview(cfg, fp_db, {"action:folders": True})["once_usd"]
pol_ = cfg["folders"]["default_policy"]
cfg["folders"]["default_policy"] = "download"
paid_ = impact.preview(cfg, fp_db, {"action:folders": True})["once_usd"]
cfg["folders"]["default_policy"] = pol_
check("FP20 all folders skipped: free only when new folders are skipped too", free_ == 0 and paid_ > 0, (free_, paid_))
check("FP21 a manual save without any link previews as free", not impact.preview(cfg, fp_db, {"action:manual": "hi"})["costs_money"]
      and impact.preview(cfg, fp_db, {"action:manual": ",123456789,987654321"})["costs_money"])
fp_db.close()


# ---- M1 media only from X's CDN; live progress; sizes of media not downloaded -------------
check("M1 CDN addresses pass, others do not",
      media.cdn_url_ok("https://pbs.twimg.com/media/a.jpg?name=orig") and media.cdn_url_ok("https://video.twimg.com/a.mp4")
      and not any(media.cdn_url_ok(u) for u in ("http://pbs.twimg.com/a.jpg", "https://192.168.1.1/a.jpg",
                                                  "https://twimg.com.evil.example/a.jpg", "https://u:p@pbs.twimg.com/a.jpg", None, "")))
hits = []
def m1_transport(req):
    hits.append(str(req.url))
    if req.url.host == "video.twimg.com":
        return httpx.Response(302, headers={"location": "http://192.168.1.1/admin"})
    return httpx.Response(200, content=b"x")
try:
    media._fetch(httpx.Client(transport=httpx.MockTransport(m1_transport)), "http://127.0.0.1:8765/api/status", TMP / "m1")
    check("M1 a non-CDN address is refused before any request", False)
except media.BadHost:
    check("M1 a non-CDN address is refused before any request", hits == [], hits)
try:
    with media.cdn_client(cfg, transport=httpx.MockTransport(m1_transport)) as c_:
        media._fetch(c_, "https://video.twimg.com/r.mp4", TMP / "m1")
    check("M1 a redirect off the CDN is not followed", False)
except media.BadHost:
    check("M1 a redirect off the CDN is not followed", hits == ["https://video.twimg.com/r.mp4"], hits)

with tx(conn):
    conn.execute("INSERT INTO tweets(tweet_id,author_id,text,created_at,raw_json,first_seen_at) VALUES('97601','1','m','2026-11-05T00:00:00.000Z','{}','x')")
    conn.execute("INSERT INTO tweet_sources(tweet_id,source,first_seen_at) VALUES('97601','manual','x')")
    conn.execute("INSERT INTO media(media_key,type,remote_url,download_status) VALUES('km_bad','photo','http://10.0.0.7/x.jpg','pending')")
    conn.execute("INSERT INTO media(media_key,type,remote_url,download_status) VALUES('km_ok','photo','https://pbs.twimg.com/media/m1.png?name=orig','pending')")
    conn.execute("INSERT INTO tweet_media VALUES('97601','km_bad',0)")
    conn.execute("INSERT INTO tweet_media VALUES('97601','km_ok',1)")
conn.execute("UPDATE media SET download_status='done' WHERE media_key NOT IN ('km_bad','km_ok') AND download_status<>'done'")
seen_progress = []
def m1_png(req):
    hits.append(str(req.url))
    return httpx.Response(200, content=PNG, headers={"content-length": str(len(PNG))})
orig_adv = media.PROGRESS.advance
media.PROGRESS.advance = lambda k, got, total: (seen_progress.append((k, got, total, media.PROGRESS.snapshot()["total"])), orig_adv(k, got, total))[1]
hits.clear()
media.httpx.Client = lambda *a, **k: orig_client(transport=httpx.MockTransport(m1_png))
seq0 = media.PROGRESS.seq
media.run_media(conn, cfg, echo=lambda *_: None)
media.httpx.Client = orig_client
media.PROGRESS.advance = orig_adv
st_m1 = dict(conn.execute("SELECT media_key, download_status FROM media WHERE media_key IN ('km_bad','km_ok')").fetchall())
check("M1 media with a non-CDN address: never requested, marked unsupported (no retries)",
      st_m1 == {"km_bad": "unsupported", "km_ok": "done"} and not any("10.0.0.7" in h for h in hits), (st_m1, hits))
check("M1 progress reported bytes as they arrived, total = files to download",
      ("km_ok", len(PNG), len(PNG), 2) in seen_progress, seen_progress)
snap = media.PROGRESS.snapshot(seq0)
check("M1 after the run: not active, both changes listed for the page",
      not snap["active"] and set(snap["finished"]) == {"km_bad", "km_ok"} and snap["items"] == [], snap)
r_ = lan.get(f"/api/media/progress?since={seq0}&epoch={media.PROGRESS.epoch}")
check("M1 progress endpoint returns the changed media rows",
      r_.status_code == 200 and r_.json()["media"]["km_ok"]["status"] == "done" and r_.json()["seq"] == media.PROGRESS.seq, r_.text[:300])

with tx(conn):
    conn.execute("INSERT INTO media(media_key,type,remote_url,download_status,skip_reason) VALUES('km_sz','video','https://video.twimg.com/s.mp4','skipped','policy')")
    conn.execute("INSERT INTO media(media_key,type,remote_url,download_status,skip_reason) VALUES('km_sz2','video','https://10.0.0.7/s.mp4','skipped','policy')")
heads = []
def m1_head(req):
    heads.append((req.method, str(req.url)))
    return httpx.Response(200, headers={"content-length": "123456789"})
media.httpx.Client = lambda *a, **k: orig_client(transport=httpx.MockTransport(m1_head))
r_ = lan.post("/api/media/sizes", json={"keys": ["km_sz", "km_sz2", "km_ok", "nope"]})
r2_ = lan.post("/api/media/sizes", json={"keys": ["km_sz"]})
media.httpx.Client = orig_client
check("M1 size of a media not downloaded: one HEAD to the CDN, then kept",
      r_.json()["sizes"] == {"km_sz": 123456789} and r2_.json()["sizes"] == {"km_sz": 123456789}
      and heads == [("HEAD", "https://video.twimg.com/s.mp4")]
      and conn.execute("SELECT bytes FROM media WHERE media_key='km_sz'").fetchone()[0] == 123456789, (r_.text, heads))


# ---- M2 a download asked for mid-run is taken even if the run passed it over by policy -----
with tx(conn):
    conn.execute("INSERT INTO tweets(tweet_id,author_id,text,created_at,raw_json,first_seen_at) VALUES('97602','1','m','2026-11-06T00:00:00.000Z','{}','x')")
    conn.execute("INSERT INTO tweet_sources(tweet_id,source,first_seen_at) VALUES('97602','bookmark','x')")   # unfiled: skip
    conn.execute("INSERT INTO media(media_key,type,remote_url,download_status,skip_reason) VALUES('km_late','photo','https://pbs.twimg.com/media/late.png','skipped','policy')")
    conn.execute("INSERT INTO media(media_key,type,remote_url,download_status) VALUES('km_first','photo','https://pbs.twimg.com/media/first.png','pending')")
    conn.execute("INSERT INTO tweet_media VALUES('97602','km_late',0)")
    conn.execute("INSERT INTO tweet_media VALUES('97601','km_first',2)")
asked = []
def m2_png(req):
    asked.append(req.url.path)
    if req.url.path.endswith("first.png") and len(asked) == 1:   # the user forces km_late meanwhile
        conn.execute("UPDATE media SET download_status='pending', skip_reason='forced', attempts=0 WHERE media_key='km_late'")
    return httpx.Response(200, content=PNG)
media.httpx.Client = lambda *a, **k: orig_client(transport=httpx.MockTransport(m2_png))
cfg.raw["folders"]["unfiled_policy"] = "skip"
media.run_media(conn, cfg, echo=lambda *_: None)
media.httpx.Client = orig_client
check("M2 forced after the run passed it over (policy skip): downloaded in the same run",
      conn.execute("SELECT download_status FROM media WHERE media_key='km_late'").fetchone()[0] == "done"
      and "/media/late.png" in asked, asked)


# ---- M3 review: forced while its size is checked; NULL skip_reason; progress cursor --------
with tx(conn):
    conn.execute("INSERT INTO tweets(tweet_id,author_id,text,created_at,raw_json,first_seen_at) VALUES('97603','1','m','2026-11-07T00:00:00.000Z','{}','x')")
    conn.execute("INSERT INTO tweet_sources(tweet_id,source,first_seen_at) VALUES('97603','manual','x')")    # download
    conn.execute("INSERT INTO media(media_key,type,remote_url,download_status) VALUES('km_race','video','https://video.twimg.com/race.mp4','pending')")
    conn.execute("INSERT INTO tweet_media VALUES('97603','km_race',0)")
reqs = []
def m3_cdn(req):
    reqs.append(req.method)
    if req.method == "HEAD":     # the user clicks "download" while the size is being checked
        conn.execute("UPDATE media SET download_status='pending', skip_reason='forced', attempts=0 WHERE media_key='km_race'")
        return httpx.Response(200, headers={"content-length": str(500 << 20)})
    return httpx.Response(200, content=b"v" * 1000)
media.httpx.Client = lambda *a, **k: orig_client(transport=httpx.MockTransport(m3_cdn))
cfg.raw["media"]["max_video_mb"] = 20
media.run_media(conn, cfg, echo=lambda *_: None)
media.httpx.Client = orig_client
st3 = conn.execute("SELECT download_status, skip_reason FROM media WHERE media_key='km_race'").fetchone()
check("M3 forced while its size was checked: not put back to 'too large', downloaded in the same run",
      tuple(st3) == ("done", None) and reqs == ["HEAD", "GET"], (tuple(st3), reqs))

with tx(conn):
    conn.execute("INSERT INTO tweets(tweet_id,author_id,text,created_at,raw_json,first_seen_at) VALUES('97604','1','m','2026-11-08T00:00:00.000Z','{}','x')")
    conn.execute("INSERT INTO tweet_sources(tweet_id,source,first_seen_at) VALUES('97604','bookmark','x')")   # unfiled: skip
    conn.execute("INSERT INTO media(media_key,type,remote_url,download_status) VALUES('km_new','photo','https://pbs.twimg.com/n.png','pending')")
    conn.execute("INSERT INTO tweet_media VALUES('97604','km_new',0)")
media.run_media(conn, cfg, echo=lambda *_: None)
check("M3 new media (skip_reason NULL) skipped by policy is written as skipped",
      tuple(conn.execute("SELECT download_status, skip_reason FROM media WHERE media_key='km_new'").fetchone()) == ("skipped", "policy"))

base = media.PROGRESS.seq
for _ in range(201):
    media.PROGRESS.changed("km_new")
media.PROGRESS.changed("km_race")         # the 202nd change, after the page's 200
ep_ = media.PROGRESS.epoch
r1 = lan.get(f"/api/media/progress?since={base}&epoch={ep_}").json()
r2 = lan.get(f"/api/media/progress?since={r1['seq']}&epoch={r1['epoch']}").json()
check("M3 more than 200 changes: cursor stops at what was returned, the rest comes next",
      r1["more"] and r1["seq"] == base + 200 and list(r1["media"]) == ["km_new"]
      and not r2["more"] and set(r2["media"]) == {"km_new", "km_race"} and r2["seq"] == media.PROGRESS.seq, (r1["seq"], r2))
for _ in range(600):
    media.PROGRESS.changed("km_new")
r3 = lan.get(f"/api/media/progress?since={base}&epoch={ep_}").json()
st_ = lan.post("/api/media/state", json={"keys": ["km_race"]}).json()
check("M3 changes dropped before the page asked: reported as lost; state can be reloaded",
      r3["lost"] and st_["media"]["km_race"]["status"] == "done", (r3["lost"], st_))


# ---- T1 folder check interval: whole days, at least daily ---------------------------------
r_bad = settings.save(conn, {"folders.check_every_days": 0.5})
r_ok = settings.save(conn, {"folders.check_every_days": 3})
check("TS1 folder interval: half a day refused (the daily run checks it), whole days saved",
      "errors" in r_bad and r_ok.get("saved") == {"folders.check_every_days": 3}, (r_bad, r_ok))
from xbackup.jobs import folders_due  # noqa: E402
conn.execute("""INSERT INTO sync_state(job_key,last_run_at) VALUES('folders',?)
                ON CONFLICT(job_key) DO UPDATE SET last_run_at=excluded.last_run_at""",
             (datetime.now(timezone.utc).isoformat(),))
cfg.raw["folders"]["check_every_days"] = 0.5      # stored by an older version
check("TS1 an older half-day value counts as daily",
      not folders_due(cfg, conn) and jobs_mod.part_every(cfg, "folders") == 1)


# ---- P1 daily run: each part has its own switch and interval; every run is in the history ---
import copy  # noqa: E402
import xbackup.owned as owned_mod  # noqa: E402
calls_p = []
fakes = {"sync_bookmarks": lambda cli_, c_, cfg_: calls_p.append("bookmarks") or {"new": 2},
         "sync_folders": lambda cli_, c_, cfg_, only=None: calls_p.append("folders") or {},
         "sync_all_users": lambda cli_, c_, cfg_: calls_p.append("watch") or {},
         "run_media": lambda c_, cfg_, **k: calls_p.append("media") or {"done": 3, "dedup": 1}}
saved_p = {k: getattr(jobs_mod, k) for k in fakes}
saved_so, saved_bal, saved_raw = owned_mod.sync_owned, XClient.balance, copy.deepcopy(cfg.raw)
for k, v in fakes.items():
    setattr(jobs_mod, k, v)
owned_mod.sync_owned = lambda cli_, c_, cfg_, kind: calls_p.append(kind) or {"new": 1}
XClient.balance = lambda self, record=True: 100.0
conn.execute("DELETE FROM sync_state WHERE job_key LIKE 'part:%' OR job_key='folders'")
set_meta(conn, "halted", None)
for part, on, every in (("bookmarks", True, 1), ("folders", True, 3), ("watch", True, 1), ("likes", False, 1), ("mine", True, 2)):
    cfg.raw[part]["enabled"] = on
    cfg.raw[part][jobs_mod.EVERY_KEY[part]] = every
cfg.base = cfg.raw
conn.execute("DELETE FROM settings")


def daily_calls():
    calls_p.clear()
    jobs_mod.run(cfg, "daily")
    return list(calls_p)


first = daily_calls()
check("P1 first run: every part that is on (likes is off), then media",
      first == ["bookmarks", "folders", "watch", "mine", "media"], first)
second = daily_calls()
check("P1 run again the same day: nothing is due, only media", second == ["media"], second)
ago2 = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
conn.execute("UPDATE sync_state SET last_run_at=? WHERE job_key IN ('part:folders','part:mine')", (ago2,))
third = daily_calls()
check("P1 two days later: 'every 2 days' is due, 'every 3 days' is not", third == ["mine", "media"], third)
last = conn.execute("SELECT summary_json FROM job_runs WHERE job_key='daily' ORDER BY id DESC").fetchone()[0]
check("P1 the run's record says which parts ran and what media was downloaded",
      json.loads(last)["parts"] == ["mine"] and json.loads(last)["media"] == {"done": 3, "dedup": 1}, last)
calls_p.clear()
jobs_mod.run(cfg, "folders")
check("P1 the button runs a part even when it is not due, and counts as its last run",
      calls_p == ["folders", "media"] and not jobs_mod.part_due(cfg, conn, "folders"), calls_p)
calls_p.clear()
jobs_mod.run(cfg, "media")
row_m = conn.execute("SELECT status, est_cost_usd, summary_json FROM job_runs WHERE job_key='media' ORDER BY id DESC").fetchone()
check("P1 a media-only run is in the run history too (free)",
      row_m and row_m["status"] == "ok" and row_m["est_cost_usd"] == 0 and json.loads(row_m["summary_json"])["media"]["done"] == 3,
      dict(row_m) if row_m else None)
conn.execute("DELETE FROM sync_state WHERE job_key='part:folders'")
conn.execute("""INSERT INTO sync_state(job_key,last_run_at) VALUES('folders',?)
                ON CONFLICT(job_key) DO UPDATE SET last_run_at=excluded.last_run_at""", (datetime.now(timezone.utc).isoformat(),))
check("P1 folders checked by an older version count as its last run", not jobs_mod.part_due(cfg, conn, "folders"))
jr = lan.get("/api/jobs?limit=5").json()
check("P1 jobs API: each part's switch, interval and whether it is due",
      jr["parts"]["likes"] == {**jr["parts"]["likes"], "on": False} and jr["parts"]["mine"]["every"] == 2
      and jr["parts"]["folders"]["due"] is False and "names" in jr, jr["parts"])
bad = settings.save(conn, {"watch.every_days": 0})
good = settings.save(conn, {"folders.enabled": False, "watch.every_days": 2})
check("P1 settings: intervals are whole days from 1; part switches save",
      "errors" in bad and good.get("saved") == {"folders.enabled": False, "watch.every_days": 2}, (bad, good))
conn.execute("DELETE FROM settings")

# ---- P2 review: nothing due -> no paid request; due by scheduling day; bookmark span; cursor ---
import math  # noqa: E402
from xbackup import impact as impact_mod  # noqa: E402
from xbackup.ingest import stash as stash_p  # noqa: E402
from xbackup.sync import auto_page_size as aps_p  # noqa: E402
saved_rp = jobs_mod.replay_pending
jobs_mod.replay_pending = lambda cli_, c_: calls_p.append("replay") or 0
pid_p = stash_p(conn, {"data": [{"id": "98801", "author_id": "uP2x", "text": "q",
                                 "referenced_tweets": [{"type": "quoted", "id": "98802"}]}]}, "bookmark")
for part in jobs_mod.PARTS:
    cfg.raw[part]["enabled"] = False
off = daily_calls()
pv_off = impact_mod.preview(cfg, conn, {"action:daily": True})
row_off = conn.execute("SELECT job_key, est_cost_usd, summary_json FROM job_runs ORDER BY id DESC").fetchone()
check("P2 every part off, a paid response left over: the daily run only downloads media (no paid request)",
      off == ["media"] and row_off["job_key"] == "daily" and json.loads(row_off["summary_json"])["parts"] == [], (off, dict(row_off)))
check("P2 ...and its preview says so, at $0", pv_off["once_usd"] == 0 and "不调用" in pv_off["items"][0]["detail"], pv_off)
cfg.raw["mine"]["enabled"] = True
conn.execute("DELETE FROM sync_state WHERE job_key='part:mine'")
pv_on = impact_mod.preview(cfg, conn, {"action:daily": True})
rec = [i for i in pv_on["items"] if i["label"] == "先补完上次中断的同步"]
check("P2 a part is due: the preview lists finishing the left-over response, with its lookups' cost",
      len(rec) == 1 and rec[0]["once_usd"] > 0 and "1 条引用" in rec[0]["detail"] and "1 个作者" in rec[0]["detail"], pv_on["items"])
on_ = daily_calls()
check("P2 ...and the run does finish it first", on_[:2] == ["replay", "mine"], on_)
conn.execute("DELETE FROM pending_payloads WHERE id=?", (pid_p,))
jobs_mod.replay_pending = saved_rp

cfg.raw.setdefault("schedule", {})["daily_time"] = "06:00"
cfg.raw["mine"]["every_days"] = 1


def due_at(last_local, now_local, every=1):
    cfg.raw["mine"]["every_days"] = every
    conn.execute("""INSERT INTO sync_state(job_key,last_run_at) VALUES('part:mine',?)
                    ON CONFLICT(job_key) DO UPDATE SET last_run_at=excluded.last_run_at""",
                 (last_local.astimezone().astimezone(timezone.utc).isoformat(),))
    return jobs_mod.part_due(cfg, conn, "mine", now_local)


d0 = datetime(2026, 12, 20, 6, 0)
check("P2 daily: finished yesterday 08:00, today's 06:00 run is due", due_at(d0 - timedelta(hours=22), d0))
check("P2 daily: ran by hand today at 05:00 (before the schedule): today's run is still due",
      due_at(d0 - timedelta(hours=1), d0))
check("P2 daily: ran today at 10:00, not due again until tomorrow's run",
      not due_at(d0 + timedelta(hours=4), d0 + timedelta(hours=14)) and due_at(d0 + timedelta(hours=4), d0 + timedelta(days=1)))
check("P2 every 2 days: yesterday's late run is not due today, due the day after",
      not due_at(d0 - timedelta(hours=22), d0, 2) and due_at(d0 - timedelta(hours=22), d0 + timedelta(days=1), 2))
cfg.raw["mine"]["every_days"] = 1

set_meta(conn, "bookmarks_backfill_done", 1)
conn.execute("""INSERT INTO sync_state(job_key,last_run_at) VALUES('bookmarks',?)
                ON CONFLICT(job_key) DO UPDATE SET last_run_at=excluded.last_run_at""",
             ((datetime.now(timezone.utc) - timedelta(days=7)).isoformat(),))
cur_p = settings.current(cfg)
stop_p = cur_p["bookmarks.stop_after_known"]
rate_p = impact_mod._new_bookmarks_per_day(conn)
pv_b = next(i for i in impact_mod.preview(cfg, conn, {"action:bookmarks": True})["items"]
            if i["label"] == "同步全部书签（一次）")
want_b = impact_mod._bookmark_items_per_run(rate_p * 7, cur_p["bookmarks.first_page_size"] or aps_p(conn, stop_p), stop_p)
one_day = impact_mod._bookmark_items_per_run(rate_p, math.ceil(rate_p * 1.15) + stop_p, stop_p)
check("P2 bookmarks a week after the last sync: the preview uses the run's own span and first page",
      f"约读 {want_b} 条" in pv_b["detail"] and "7 天" in pv_b["detail"] and want_b > one_day, (pv_b, want_b, one_day))

P_ = media.PROGRESS
P_.changed("km_race")
r_old = lan.get("/api/media/progress?since=51&epoch=beforerestart").json()
check("P2 progress cursor from before a restart: the page is told to reload, and continues from this process's position",
      r_old["lost"] and r_old["epoch"] == P_.epoch and r_old["seq"] == P_.seq and not r_old["more"],
      {k: r_old[k] for k in ("lost", "seq", "epoch")})
r_ahead = lan.get(f"/api/media/progress?since={P_.seq + 50}&epoch={P_.epoch}").json()
check("P2 a cursor ahead of this process's count is treated the same", r_ahead["lost"], r_ahead["seq"])

# ---- P3 second review: the run keeps to the plan the user accepted; resume pass; cursor 0 ---
for part in jobs_mod.PARTS:
    cfg.raw[part]["enabled"] = False
pv_r = lan.post("/api/preview", json={"changes": {"action:daily": True}}).json()
cfg.raw["mine"]["enabled"] = True                    # the day turns over: mine becomes due
conn.execute("DELETE FROM sync_state WHERE job_key='part:mine'")
started_r = []
saved_rib = jobs_mod.run_in_background
jobs_mod.run_in_background = lambda cfg_, name, **kw: started_r.append((name, kw))
r_chg = lan.post("/api/jobs/daily", json={"parts": pv_r["plan"]["daily"]})
pv_r2 = lan.post("/api/preview", json={"changes": {"action:daily": True}}).json()
r_ok = lan.post("/api/jobs/daily", json={"parts": pv_r2["plan"]["daily"]})
r_plain = lan.post("/api/jobs/daily", json={})
jobs_mod.run_in_background = saved_rib
check("P3 accepted a $0 plan, then a part became due: not started, asked to confirm again",
      pv_r["plan"] == {"daily": []} and r_chg.status_code == 409 and "plan_changed" in r_chg.text, (pv_r.get("plan"), r_chg.text))
check("P3 confirmed again: started with exactly the accepted parts; the scheduler's run carries none",
      r_ok.status_code == 200 and started_r == [("daily", {"parts": ["mine"]}), ("daily", {})], started_r)
only_media = (calls_p.clear(), jobs_mod.run(cfg, "daily", parts=[]), list(calls_p))[2]
check("P3 a run given the accepted plan [] does not start what became due meanwhile", only_media == ["media"], only_media)

set_meta(conn, "bookmarks_inc_resume", json.dumps({"token": "t1", "next_seq": 5, "streak": 0}))
pv_res = impact_mod.preview(cfg, conn, {"action:bookmarks": True})["items"]
unit_b = impact_mod._unit(cfg, conn)["bookmark"]
check("P3 an interrupted bookmark sync: the preview counts the resume page (and says more may follow)",
      len(pv_res) == 2 and pv_res[0]["label"] == "先接着读上次中断的书签"
      and abs(pv_res[0]["once_usd"] - round(100 * unit_b, 3)) < 0.001 and "可能比这多" in pv_res[0]["detail"], pv_res)
set_meta(conn, "bookmarks_inc_resume", None)

r_zero = lan.get("/api/media/progress?since=0&epoch=beforerestart").json()
r_first = lan.get("/api/media/progress?since=0&epoch=").json()
check("P3 cursor 0 from before a restart: reload too; a page's very first poll is not a restart",
      r_zero["lost"] and r_zero["seq"] == media.PROGRESS.seq
      and r_first["lost"] == media.PROGRESS.changes(0, 200)[3] and r_first["more"] == media.PROGRESS.changes(0, 200)[2],
      (r_zero["lost"], r_first["lost"]))

for k, v in saved_p.items():
    setattr(jobs_mod, k, v)
owned_mod.sync_owned, XClient.balance = saved_so, saved_bal
cfg.raw = cfg.base = saved_raw

print()
failed = [n for n, ok in results if not ok]
print(f"{len(results) - len(failed)}/{len(results)} passed")
for n in failed:
    print("FAILED:", n)
sys.exit(1 if failed else 0)
