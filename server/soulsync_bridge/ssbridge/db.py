"""SQLite persistence for downloads, playlist jobs and the failure blocklist."""

import json
import os
import sqlite3
import threading
import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS downloads (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user TEXT NOT NULL,
    vpath TEXT NOT NULL,
    size INTEGER DEFAULT 0,
    attrs TEXT DEFAULT '{}',
    origin TEXT NOT NULL,                -- manual | playlist
    job_id INTEGER,
    track_id INTEGER,
    meta TEXT DEFAULT '{}',              -- artist / album / title / track hints
    quality TEXT DEFAULT '{}',           -- classify() of the remote file
    status TEXT NOT NULL,                -- see downloads.py
    nstatus TEXT,                        -- raw Nicotine+ status
    error TEXT,
    staging TEXT,
    final_path TEXT,
    verify TEXT,                         -- verification result JSON
    bytes_done INTEGER DEFAULT 0,
    speed REAL DEFAULT 0,
    eta REAL DEFAULT 0,
    queue_pos INTEGER DEFAULT 0,
    created REAL NOT NULL,
    updated REAL NOT NULL,
    started REAL,
    finished REAL,
    last_progress REAL,
    queued_since REAL
);
CREATE INDEX IF NOT EXISTS downloads_status ON downloads(status);
CREATE INDEX IF NOT EXISTS downloads_job ON downloads(job_id);

CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    source_url TEXT,
    status TEXT NOT NULL,                -- running | paused | cancelled | completed
    meta TEXT DEFAULT '{}',
    created REAL NOT NULL,
    updated REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS job_tracks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER NOT NULL,
    idx INTEGER NOT NULL,
    title TEXT NOT NULL,
    artists TEXT DEFAULT '[]',
    album TEXT,
    duration_ms INTEGER,
    meta TEXT DEFAULT '{}',
    state TEXT NOT NULL,
    detail TEXT,
    match_path TEXT,
    query_index INTEGER DEFAULT 0,
    candidates TEXT DEFAULT '[]',
    cand_index INTEGER DEFAULT 0,
    download_id INTEGER,
    attempts INTEGER DEFAULT 0,
    search_token INTEGER,
    search_started REAL,
    updated REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS job_tracks_job ON job_tracks(job_id);

CREATE TABLE IF NOT EXISTS blocklist (
    user TEXT NOT NULL,
    vpath TEXT NOT NULL,
    reason TEXT,
    created REAL NOT NULL,
    PRIMARY KEY (user, vpath)
);
"""

JSON_FIELDS = {"attrs", "meta", "quality", "verify", "artists", "candidates"}


def _decode(row):
    if row is None:
        return None
    item = dict(row)
    for key in JSON_FIELDS & item.keys():
        value = item[key]
        if isinstance(value, str):
            try:
                item[key] = json.loads(value)
            except ValueError:
                pass
    return item


def _encode(value):
    if isinstance(value, (dict, list)):
        return json.dumps(value)
    return value


class Database:

    def __init__(self, data_dir):
        os.makedirs(data_dir, exist_ok=True)
        self.path = os.path.join(data_dir, "soulsync.db")
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.executescript(SCHEMA)

    def close(self):
        with self._lock:
            self._conn.close()

    # Generic helpers #

    def query(self, sql, params=()):
        with self._lock:
            return [_decode(row) for row in self._conn.execute(sql, params).fetchall()]

    def query_one(self, sql, params=()):
        with self._lock:
            return _decode(self._conn.execute(sql, params).fetchone())

    def execute(self, sql, params=()):
        with self._lock:
            cursor = self._conn.execute(sql, params)
            return cursor.lastrowid

    def insert(self, table, values):
        keys = list(values)
        sql = f"INSERT INTO {table} ({', '.join(keys)}) VALUES ({', '.join('?' for _ in keys)})"
        return self.execute(sql, [_encode(values[key]) for key in keys])

    def update(self, table, row_id, values):
        if not values:
            return
        if table in ("downloads", "jobs", "job_tracks"):
            values = dict(values)
            values.setdefault("updated", time.time())
        keys = list(values)
        sql = f"UPDATE {table} SET {', '.join(f'{key} = ?' for key in keys)} WHERE id = ?"
        self.execute(sql, [_encode(values[key]) for key in keys] + [row_id])

    # Downloads #

    def get_download(self, download_id):
        return self.query_one("SELECT * FROM downloads WHERE id = ?", (download_id,))

    def downloads(self, statuses=None, limit=2000):
        if statuses:
            marks = ", ".join("?" for _ in statuses)
            return self.query(f"SELECT * FROM downloads WHERE status IN ({marks}) ORDER BY id DESC LIMIT ?",
                              (*statuses, limit))
        return self.query("SELECT * FROM downloads ORDER BY id DESC LIMIT ?", (limit,))

    # Jobs #

    def get_job(self, job_id):
        return self.query_one("SELECT * FROM jobs WHERE id = ?", (job_id,))

    def jobs(self, limit=200):
        return self.query("SELECT * FROM jobs ORDER BY id DESC LIMIT ?", (limit,))

    def job_tracks(self, job_id):
        return self.query("SELECT * FROM job_tracks WHERE job_id = ? ORDER BY idx", (job_id,))

    def get_track(self, track_id):
        return self.query_one("SELECT * FROM job_tracks WHERE id = ?", (track_id,))

    def track_counts(self, job_id):
        rows = self.query("SELECT state, COUNT(*) AS n FROM job_tracks WHERE job_id = ? GROUP BY state", (job_id,))
        return {row["state"]: row["n"] for row in rows}

    # Blocklist #

    def block(self, user, vpath, reason):
        self.execute("INSERT OR REPLACE INTO blocklist (user, vpath, reason, created) VALUES (?, ?, ?, ?)",
                     (user, vpath, reason, time.time()))

    def is_blocked(self, user, vpath):
        return self.query_one("SELECT 1 AS x FROM blocklist WHERE user = ? AND vpath = ?", (user, vpath)) is not None

    def blocked_users(self, min_failures=3):
        rows = self.query("SELECT user, COUNT(*) AS n FROM blocklist GROUP BY user HAVING n >= ?", (min_failures,))
        return {row["user"]: row["n"] for row in rows}
