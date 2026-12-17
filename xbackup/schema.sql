-- xbackup schema v1. All timestamps are ISO8601 UTC strings.

CREATE TABLE IF NOT EXISTS settings (
  key   TEXT PRIMARY KEY,               -- dotted path, e.g. budget.total_usd
  value TEXT NOT NULL                   -- JSON
);

CREATE TABLE IF NOT EXISTS meta (
  key   TEXT PRIMARY KEY,
  value TEXT
);

-- Web logins. Only a hash of the cookie is stored; logging out deletes the row, and a password
-- change ends every session (cred no longer matches).
CREATE TABLE IF NOT EXISTS web_sessions (
  token_hash TEXT PRIMARY KEY,
  cred       TEXT NOT NULL,          -- fingerprint of the password the session was opened with
  expires_at INTEGER NOT NULL,       -- unix seconds
  created_at TEXT NOT NULL
);

-- ---------------------------------------------------------------- users
CREATE TABLE IF NOT EXISTS users (
  user_id            TEXT PRIMARY KEY,
  username           TEXT NOT NULL,
  display_name       TEXT,
  bio                TEXT,
  url                TEXT,
  location           TEXT,
  profile_image_url  TEXT,
  avatar_path        TEXT,
  followers_count    INTEGER,
  following_count    INTEGER,
  tweet_count        INTEGER,
  account_created_at TEXT,
  protected          INTEGER,
  status             TEXT NOT NULL DEFAULT 'active'
                     CHECK (status IN ('active','suspended','protected','not_found')),
  raw_json           TEXT,
  profile_fetched_at TEXT,
  first_seen_at      TEXT NOT NULL,
  updated_at         TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_users_username ON users(username COLLATE NOCASE);
CREATE INDEX IF NOT EXISTS idx_users_name     ON users(display_name COLLATE NOCASE);

-- Snapshot taken before every manual refresh; any row can be restored.
CREATE TABLE IF NOT EXISTS user_profile_history (
  id           INTEGER PRIMARY KEY,
  user_id      TEXT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
  snapshot     TEXT NOT NULL,          -- JSON of the users row
  reason       TEXT NOT NULL,          -- 'before_refresh' | 'observed_change'
  captured_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_uph_user ON user_profile_history(user_id, captured_at DESC);

-- ---------------------------------------------------------------- tweets
CREATE TABLE IF NOT EXISTS tweets (
  tweet_id           TEXT PRIMARY KEY,
  author_id          TEXT NOT NULL REFERENCES users(user_id),
  text               TEXT NOT NULL,
  lang               TEXT,
  created_at         TEXT NOT NULL,
  conversation_id    TEXT,
  reply_to_id        TEXT,
  quoted_id          TEXT,
  retweeted_id       TEXT,
  possibly_sensitive INTEGER,
  metrics_json       TEXT,
  raw_json           TEXT NOT NULL,
  url                TEXT GENERATED ALWAYS AS ('https://x.com/i/status/' || tweet_id) VIRTUAL,
  first_seen_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_tweets_author_time ON tweets(author_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_tweets_time        ON tweets(created_at DESC);

-- Full-text index keyed by tweets' implicit rowid. A plain VACUUM may renumber those rowids
-- and leave the index pointing at the wrong posts: compact with `xb vacuum` (rebuilds it).
CREATE VIRTUAL TABLE IF NOT EXISTS tweets_fts USING fts5(
  text, content='tweets', content_rowid='rowid', tokenize='trigram'
);
CREATE TRIGGER IF NOT EXISTS tweets_ai AFTER INSERT ON tweets BEGIN
  INSERT INTO tweets_fts(rowid, text) VALUES (new.rowid, new.text);
END;
CREATE TRIGGER IF NOT EXISTS tweets_ad AFTER DELETE ON tweets BEGIN
  INSERT INTO tweets_fts(tweets_fts, rowid, text) VALUES ('delete', old.rowid, old.text);
END;
CREATE TRIGGER IF NOT EXISTS tweets_au AFTER UPDATE OF text ON tweets BEGIN
  INSERT INTO tweets_fts(tweets_fts, rowid, text) VALUES ('delete', old.rowid, old.text);
  INSERT INTO tweets_fts(rowid, text) VALUES (new.rowid, new.text);
END;

CREATE TABLE IF NOT EXISTS tweet_sources (
  tweet_id      TEXT NOT NULL REFERENCES tweets(tweet_id) ON DELETE CASCADE,
  source        TEXT NOT NULL CHECK (source IN ('bookmark','user','manual','import','referenced','like','mine')),
  source_ref    TEXT,
  first_seen_at TEXT NOT NULL,
  PRIMARY KEY (tweet_id, source)
);

-- Paid API responses not yet ingested (author / quoted-post lookups pending). Saved right
-- after the response arrives so a failure afterwards never loses what was paid for.
CREATE TABLE IF NOT EXISTS pending_payloads (
  id              INTEGER PRIMARY KEY,
  source          TEXT NOT NULL,
  source_ref      TEXT,
  bookmark_origin TEXT,               -- set when the posts are bookmarks
  progress        TEXT,               -- JSON: bookmark rows planned for this page
  payload         TEXT NOT NULL,
  created_at      TEXT NOT NULL
);

-- Posts X would not return (deleted / protected); retried after a week.
CREATE TABLE IF NOT EXISTS unavailable_tweets (
  tweet_id   TEXT PRIMARY KEY,
  reason     TEXT,
  checked_at TEXT NOT NULL
);

-- Tweets deleted locally; never re-ingested.
CREATE TABLE IF NOT EXISTS ignored_tweets (
  tweet_id   TEXT PRIMARY KEY,
  ignored_at TEXT NOT NULL
);

-- ---------------------------------------------------------------- bookmarks
CREATE TABLE IF NOT EXISTS bookmarks (
  tweet_id      TEXT PRIMARY KEY REFERENCES tweets(tweet_id) ON DELETE CASCADE,
  seq           INTEGER,              -- bookmark order (higher = newer); NULL if unknown
  bookmarked_at TEXT NOT NULL,        -- estimated: first time we saw it
  is_estimated  INTEGER NOT NULL DEFAULT 1,
  origin        TEXT,               -- backfill | incremental | folder
  pending       INTEGER NOT NULL DEFAULT 0   -- written by a daily run that has not finished yet
);
CREATE INDEX IF NOT EXISTS idx_bookmarks_seq ON bookmarks(seq DESC);

-- Your own likes ('like') and your own posts ('mine'): from the API or the X archive zip.
-- No foreign key: a row is written together with the stashed page, before the post itself.
CREATE TABLE IF NOT EXISTS owned_items (
  kind      TEXT NOT NULL CHECK (kind IN ('like','mine')),
  tweet_id  TEXT NOT NULL,
  seq       INTEGER,                  -- order (higher = newer) where known
  origin    TEXT NOT NULL,            -- api | archive
  pending   INTEGER NOT NULL DEFAULT 0,   -- written by a sync pass that has not finished yet
  seen_at   TEXT NOT NULL,
  PRIMARY KEY (kind, tweet_id)
);

-- X bookmark folders (read-only mirror) + per-folder download policy
CREATE TABLE IF NOT EXISTS x_folders (
  folder_id      TEXT PRIMARY KEY,
  name           TEXT NOT NULL,
  media_policy   TEXT NOT NULL DEFAULT 'download'
                 CHECK (media_policy IN ('download','text_only','skip')),
  item_count     INTEGER,
  last_synced_at TEXT,
  removed_at     TEXT,                -- folder no longer exists on X
  listed_to_end  INTEGER NOT NULL DEFAULT 0   -- 1 = its whole list was read once; later checks stop early
);
CREATE TABLE IF NOT EXISTS tweet_x_folders (
  tweet_id  TEXT NOT NULL,
  folder_id TEXT NOT NULL REFERENCES x_folders(folder_id) ON DELETE CASCADE,
  position  INTEGER,                  -- NULL = pasted by the user, not seen in X's list
  seen_at   TEXT NOT NULL,
  fetch_state TEXT,                   -- NULL | held (waits for the user) | approved | declined
  PRIMARY KEY (tweet_id, folder_id)
);
CREATE INDEX IF NOT EXISTS idx_txf_folder ON tweet_x_folders(folder_id, position);

-- Local folders / tags
CREATE TABLE IF NOT EXISTS folders (
  folder_id  INTEGER PRIMARY KEY,
  name       TEXT NOT NULL UNIQUE,
  parent_id  INTEGER REFERENCES folders(folder_id),
  sort_order INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS tweet_folders (
  tweet_id  TEXT NOT NULL REFERENCES tweets(tweet_id) ON DELETE CASCADE,
  folder_id INTEGER NOT NULL REFERENCES folders(folder_id) ON DELETE CASCADE,
  added_at  TEXT NOT NULL,
  PRIMARY KEY (tweet_id, folder_id)
);

-- ---------------------------------------------------------------- media
CREATE TABLE IF NOT EXISTS media (
  media_key       TEXT PRIMARY KEY,
  type            TEXT NOT NULL CHECK (type IN ('photo','video','animated_gif')),
  remote_url      TEXT,
  preview_url     TEXT,
  width           INTEGER,
  height          INTEGER,
  duration_ms     INTEGER,
  alt_text        TEXT,
  local_path      TEXT,               -- may be shared by several rows (sha256 dedup)
  thumb_path      TEXT,
  bytes           INTEGER,
  sha256          TEXT,
  skip_reason     TEXT,               -- policy | too_large | forced (user asked to download anyway)
  download_status TEXT NOT NULL DEFAULT 'pending'
                  CHECK (download_status IN ('pending','done','failed','gone','skipped','unsupported')),
  attempts        INTEGER NOT NULL DEFAULT 0,
  last_error      TEXT,
  downloaded_at   TEXT
);
CREATE INDEX IF NOT EXISTS idx_media_status ON media(download_status);
CREATE INDEX IF NOT EXISTS idx_media_sha    ON media(sha256);

CREATE TABLE IF NOT EXISTS tweet_media (
  tweet_id  TEXT NOT NULL REFERENCES tweets(tweet_id) ON DELETE CASCADE,
  media_key TEXT NOT NULL REFERENCES media(media_key),
  position  INTEGER NOT NULL,
  PRIMARY KEY (tweet_id, media_key)
);

-- ---------------------------------------------------------------- account watching
CREATE TABLE IF NOT EXISTS watch_users (
  user_id          TEXT PRIMARY KEY REFERENCES users(user_id),
  enabled          INTEGER NOT NULL DEFAULT 1,
  include_retweets INTEGER NOT NULL DEFAULT 0,
  include_replies  INTEGER NOT NULL DEFAULT 0,
  keep_quotes      INTEGER NOT NULL DEFAULT 1,
  added_at         TEXT NOT NULL
);

-- Contiguous ID ranges of a user's timeline already fetched (inclusive).
CREATE TABLE IF NOT EXISTS user_coverage (
  user_id  TEXT NOT NULL REFERENCES users(user_id),
  filters  TEXT NOT NULL DEFAULT '',  -- which posts were kept: retweets / replies / quotes (e.g. rt0re0q1)
  from_id  TEXT NOT NULL,             -- oldest id in range
  to_id    TEXT NOT NULL,             -- newest id in range
  complete_to_start INTEGER NOT NULL DEFAULT 0,  -- history end reached: 1 = without replies (~800), 2 = all-max (3200)
  PRIMARY KEY (user_id, filters, from_id)
);

-- Following list (for the pick page only)
CREATE TABLE IF NOT EXISTS following (
  user_id    TEXT PRIMARY KEY REFERENCES users(user_id),
  synced_at  TEXT NOT NULL
);

-- rows collected by a following-list sync that has not finished yet
CREATE TABLE IF NOT EXISTS following_staging (
  user_id TEXT PRIMARY KEY
);

-- ---------------------------------------------------------------- jobs & cost
CREATE TABLE IF NOT EXISTS sync_state (
  job_key     TEXT PRIMARY KEY,
  newest_id   TEXT,
  cursor      TEXT,
  last_run_at TEXT,
  last_status TEXT,
  last_error  TEXT
);

CREATE TABLE IF NOT EXISTS api_calls (
  id             INTEGER PRIMARY KEY,
  called_at      TEXT NOT NULL,
  job_key        TEXT,
  endpoint       TEXT NOT NULL,
  http_status    INTEGER,
  items_returned INTEGER NOT NULL DEFAULT 0,
  includes_users INTEGER NOT NULL DEFAULT 0,
  includes_posts INTEGER NOT NULL DEFAULT 0,
  est_cost_usd   REAL NOT NULL DEFAULT 0,
  duration_ms    INTEGER,
  params_json    TEXT,                -- request params minus field lists (no tokens)
  summary_json   TEXT,                -- ids/counts/meta/errors only, never post text
  rate_remaining TEXT,
  error_body     TEXT,
  owner          TEXT,                -- host:pid:tag of the process that booked it
  stage          TEXT                 -- reserved | sent | answered (while http_status IS NULL)
);
CREATE INDEX IF NOT EXISTS idx_api_calls_time ON api_calls(called_at);

CREATE TABLE IF NOT EXISTS job_runs (
  id             INTEGER PRIMARY KEY,
  job_key        TEXT NOT NULL,
  started_at     TEXT NOT NULL,
  finished_at    TEXT,
  status         TEXT,                -- running | ok | error | halted
  balance_before REAL,
  balance_after  REAL,
  est_cost_usd   REAL,
  first_call_id  INTEGER,
  summary_json   TEXT,
  error          TEXT
);

CREATE TABLE IF NOT EXISTS balance_snapshots (
  id          INTEGER PRIMARY KEY,
  taken_at    TEXT NOT NULL,
  total_usd   REAL NOT NULL,
  raw_json    TEXT
);

-- ---------------------------------------------------------------- views
CREATE VIEW IF NOT EXISTS v_tweets AS
SELECT t.*,
       (b.tweet_id IS NOT NULL) AS is_bookmarked,
       b.bookmarked_at,
       b.seq AS bookmark_seq
FROM tweets t
LEFT JOIN bookmarks b USING (tweet_id);
