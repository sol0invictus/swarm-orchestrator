"""SQLite store. One file per run holds the board, tasks, merge queue, agent state and traces."""

import sqlite3
import threading
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS agents(
  name TEXT PRIMARY KEY, harness TEXT, model TEXT, lane TEXT, token TEXT,
  state TEXT DEFAULT 'idle',       -- idle | running | exhausted
  hold TEXT DEFAULT '',            -- '' | paused | stopped (set by the human or by repeated failures)
  note TEXT DEFAULT '', session_id TEXT DEFAULT '',
  turns INTEGER DEFAULT 0, extra_turns INTEGER DEFAULT 0,
  tokens_in INTEGER DEFAULT 0, tokens_out INTEGER DEFAULT 0, usd REAL DEFAULT 0,
  -- totals last reported by the current harness session, for harnesses that report running totals
  sess_in INTEGER DEFAULT 0, sess_out INTEGER DEFAULT 0, sess_usd REAL DEFAULT 0,
  cursor INTEGER DEFAULT 0);       -- last board message already delivered to this agent
CREATE TABLE IF NOT EXISTS messages(
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, channel TEXT, thread INTEGER, author TEXT, body TEXT);
CREATE INDEX IF NOT EXISTS messages_channel ON messages(channel, id);
CREATE TABLE IF NOT EXISTS tasks(
  id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT, body TEXT DEFAULT '', lane TEXT DEFAULT '',
  status TEXT DEFAULT 'open',      -- open | claimed | done
  owner TEXT DEFAULT '');
CREATE TABLE IF NOT EXISTS submissions(
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, agent TEXT, branch TEXT, sha TEXT, title TEXT,
  status TEXT,                     -- awaiting_approval | queued | testing | merged | rejected
  detail TEXT DEFAULT '');
CREATE TABLE IF NOT EXISTS events(
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, agent TEXT, turn INTEGER, kind TEXT, data TEXT);
CREATE INDEX IF NOT EXISTS events_agent ON events(agent, id);
"""


class DB:
    def __init__(self, path: Path | str):
        self._conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.executescript(SCHEMA)

    def q(self, sql: str, *args) -> list[dict]:
        with self._lock:
            return [dict(r) for r in self._conn.execute(sql, args).fetchall()]

    def one(self, sql: str, *args) -> dict | None:
        rows = self.q(sql, *args)
        return rows[0] if rows else None

    def x(self, sql: str, *args) -> tuple[int, int]:
        """Execute a write. Returns (lastrowid, rowcount)."""
        with self._lock:
            cur = self._conn.execute(sql, args)
            return cur.lastrowid, cur.rowcount

    def meta(self, key: str, default: str | None = None) -> str | None:
        row = self.one("SELECT value FROM meta WHERE key=?", key)
        return row["value"] if row else default

    def set_meta(self, key: str, value: str) -> None:
        self.x(
            "INSERT INTO meta(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            key,
            value,
        )

    def agent(self, name: str) -> dict:
        return self.one("SELECT * FROM agents WHERE name=?", name)

    def close(self) -> None:
        self._conn.close()
