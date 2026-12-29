import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path

DATA_DIR = Path(os.environ.get("DATA_DIR", "./data")).resolve()
DOWNLOAD_DIR = DATA_DIR / "downloads"
DB_PATH = DATA_DIR / "keeper.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS repos (
  id INTEGER PRIMARY KEY,
  base_url TEXT NOT NULL DEFAULT 'https://github.com',
  kind TEXT NOT NULL DEFAULT 'github',
  title TEXT,
  owner TEXT NOT NULL,
  name TEXT NOT NULL,
  patterns TEXT NOT NULL DEFAULT '',
  keep_stable INTEGER NOT NULL DEFAULT 3,
  keep_prerelease INTEGER NOT NULL DEFAULT 1,
  enabled INTEGER NOT NULL DEFAULT 1,
  etag TEXT,
  last_checked TEXT,
  last_error TEXT,
  UNIQUE(base_url, owner, name)
);
CREATE TABLE IF NOT EXISTS releases (
  id INTEGER PRIMARY KEY,
  repo_id INTEGER NOT NULL REFERENCES repos(id) ON DELETE CASCADE,
  gh_id INTEGER NOT NULL,
  tag TEXT NOT NULL,
  title TEXT,
  prerelease INTEGER NOT NULL DEFAULT 0,
  published_at TEXT,
  body TEXT,
  html_url TEXT,
  UNIQUE(repo_id, gh_id)
);
CREATE TABLE IF NOT EXISTS assets (
  id INTEGER PRIMARY KEY,
  release_id INTEGER NOT NULL REFERENCES releases(id) ON DELETE CASCADE,
  name TEXT NOT NULL,
  size INTEGER,
  updated_at TEXT,
  url TEXT NOT NULL,
  local_path TEXT,
  dl_updated_at TEXT,
  error TEXT,
  UNIQUE(release_id, name)
);
"""


@contextmanager
def connect():
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init():
    DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)
    with connect() as c:
        c.execute("PRAGMA journal_mode = WAL")
        c.executescript(SCHEMA)
        # Upgrade databases created before multi-host support.
        cols = {r["name"] for r in c.execute("PRAGMA table_info(repos)")}
        if "base_url" not in cols:
            c.execute("ALTER TABLE repos ADD COLUMN base_url TEXT NOT NULL DEFAULT 'https://github.com'")
        if "title" not in cols:
            c.execute("ALTER TABLE repos ADD COLUMN title TEXT")
        if "kind" not in cols:
            c.execute("ALTER TABLE repos ADD COLUMN kind TEXT NOT NULL DEFAULT 'github'")
