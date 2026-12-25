import logging
import os
import secrets
import sqlite3
import threading
import time
from contextlib import contextmanager

import config

log = logging.getLogger("db")
_lock = threading.RLock()
_depth = threading.local()
_last_pull = 0.0
_BLOB_KEY = "nhac-viec/data.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS people (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL DEFAULT '',
    email TEXT NOT NULL UNIQUE COLLATE NOCASE,
    created_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);

CREATE TABLE IF NOT EXISTS tasks (
    id INTEGER PRIMARY KEY,
    title TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    due_at TEXT NOT NULL,                 -- 'YYYY-MM-DDTHH:MM' giờ Việt Nam (UTC+7)
    remind_before_min INTEGER NOT NULL DEFAULT 0,
    repeat TEXT NOT NULL DEFAULT 'none',  -- none | daily | weekly | monthly
    spawned_next INTEGER NOT NULL DEFAULT 0,
    parent_id INTEGER,
    created_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);

CREATE TABLE IF NOT EXISTS assignments (
    id INTEGER PRIMARY KEY,
    task_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    email TEXT NOT NULL COLLATE NOCASE,
    name TEXT NOT NULL DEFAULT '',
    token TEXT NOT NULL UNIQUE,
    done_at TEXT,
    note TEXT NOT NULL DEFAULT '',
    assigned_sent INTEGER NOT NULL DEFAULT 0,
    before_sent INTEGER NOT NULL DEFAULT 0,
    due_sent INTEGER NOT NULL DEFAULT 0,
    overdue_sent_at TEXT,
    gcal_event_id TEXT NOT NULL DEFAULT '',
    gcal_calendar_id TEXT NOT NULL DEFAULT '',
    gcal_mode TEXT NOT NULL DEFAULT '',   -- direct | invite | error | ''
    gcal_error TEXT NOT NULL DEFAULT '',
    UNIQUE (task_id, email)
);

CREATE TABLE IF NOT EXISTS email_log (
    id INTEGER PRIMARY KEY,
    to_email TEXT NOT NULL,
    subject TEXT NOT NULL,
    body_html TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,                 -- sent | dev | error
    error TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_assign_task ON assignments(task_id);
CREATE INDEX IF NOT EXISTS idx_assign_open ON assignments(done_at);
"""


def _blob_pull(force=False):
    global _last_pull
    if not config.BLOB_ENABLED:
        return False
    now = time.monotonic()
    exists = os.path.exists(config.DB_PATH)
    if exists and not force and (now - _last_pull) < 3.0:
        return True
    try:
        from vercel.blob import sync as blob_sync
        res = blob_sync.get_blob(_BLOB_KEY, access="private")
        tmp = config.DB_PATH + ".tmp"
        with open(tmp, "wb") as fh:
            fh.write(res.body)
        os.replace(tmp, config.DB_PATH)
        _last_pull = time.monotonic()
        return True
    except Exception as exc:  # noqa: BLE001
        if exc.__class__.__name__ == "BlobNotFoundError":
            _last_pull = time.monotonic()
            return False
        log.warning("Không tải được DB từ Vercel Blob: %s", exc)
        return exists


def _blob_push():
    global _last_pull
    if not config.BLOB_ENABLED or not os.path.exists(config.DB_PATH):
        return
    try:
        from vercel.blob import sync as blob_sync
        with open(config.DB_PATH, "rb") as fh:
            raw = fh.read()
        blob_sync.put_blob(
            _BLOB_KEY,
            raw,
            access="private",
            content_type="application/vnd.sqlite3",
            add_random_suffix=False,
            allow_overwrite=True,
            cache_control_max_age=0,
        )
        _last_pull = time.monotonic()
    except Exception as exc:  # noqa: BLE001
        log.error("Không lưu được DB lên Vercel Blob: %s", exc)


def connect():
    conn = sqlite3.connect(config.DB_PATH, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


@contextmanager
def db():
    lvl = getattr(_depth, "n", 0)
    with _lock:
        if lvl == 0:
            _blob_pull(force=False)
        _depth.n = lvl + 1
        conn = connect()
        before = conn.total_changes
        changed = False
        try:
            yield conn
            conn.commit()
            changed = conn.total_changes > before
        finally:
            conn.close()
            _depth.n = lvl
            if lvl == 0 and changed:
                _blob_push()


def get_setting(key, default=""):
    with db() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else default


def set_setting(key, value):
    with db() as conn:
        conn.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?)"
            " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )


def init_db():
    with _lock:
        _blob_pull(force=True)
        with db() as conn:
            conn.executescript(SCHEMA)
            # Trên Vercel dùng DELETE để toàn bộ dữ liệu nằm gọn trong 1 file .db khi đồng bộ Blob
            conn.execute("PRAGMA journal_mode = DELETE" if config.IS_VERCEL else "PRAGMA journal_mode = WAL")
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(assignments)")}
            for col in ("gcal_event_id", "gcal_calendar_id", "gcal_mode", "gcal_error"):
                if col not in cols:
                    conn.execute(f"ALTER TABLE assignments ADD COLUMN {col} TEXT NOT NULL DEFAULT ''")
            secret = config.GCAL_SECRET_DEFAULT or secrets.token_urlsafe(24)
            conn.execute("INSERT OR IGNORE INTO settings (key, value) VALUES ('gcal_secret', ?)", (secret,))
            if config.GCAL_SECRET_DEFAULT:
                conn.execute("UPDATE settings SET value = ? WHERE key = 'gcal_secret'", (config.GCAL_SECRET_DEFAULT,))
            if config.GCAL_WEBHOOK_URL_DEFAULT:
                conn.execute(
                    "INSERT INTO settings (key, value) VALUES ('gcal_webhook_url', ?)"
                    " ON CONFLICT(key) DO UPDATE SET value = CASE WHEN settings.value = '' THEN excluded.value ELSE settings.value END",
                    (config.GCAL_WEBHOOK_URL_DEFAULT,),
                )
            conn.execute("INSERT OR IGNORE INTO settings (key, value) VALUES ('gcal_send_invites', '1')")
            if config.ADMIN_EMAIL:
                conn.execute(
                    "INSERT OR IGNORE INTO people (name, email) VALUES (?, ?)",
                    ("Tôi", config.ADMIN_EMAIL),
                )
