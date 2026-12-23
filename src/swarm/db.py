"""SQLite store. One file per run holds the board, tasks, merge queue, agent state, traces and metrics."""

import hashlib
import secrets
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from . import private

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS agents(
  name TEXT PRIMARY KEY, template TEXT, harness TEXT, model TEXT, lane TEXT, token TEXT,
  spec TEXT,                       -- the agent's full spec as JSON, so scaled-up agents survive restarts
  notify TEXT DEFAULT 'mentions',  -- mentions | lane | none
  boss TEXT DEFAULT '',            -- the agent this one reports to; '' at the top
  created REAL,
  state TEXT DEFAULT 'idle',       -- idle | running | exhausted
  hold TEXT DEFAULT '',            -- '' | paused | stopped | retired
  note TEXT DEFAULT '', session_id TEXT DEFAULT '', session_turns INTEGER DEFAULT 0,
  turns INTEGER DEFAULT 0, extra_turns INTEGER DEFAULT 0,
  tokens_in INTEGER DEFAULT 0, tokens_out INTEGER DEFAULT 0, usd REAL DEFAULT 0,
  -- totals last reported by the current harness session, for harnesses that report running totals
  sess_in INTEGER DEFAULT 0, sess_out INTEGER DEFAULT 0, sess_usd REAL DEFAULT 0,
  held_by TEXT DEFAULT '',         -- who paused it: operator | tripwire | failure | login ('' when not paused)
  failures INTEGER DEFAULT 0,      -- failed turns in a row
  retry INTEGER DEFAULT 0,         -- 1: its last turn did not end well, so it runs again once not_before passes
  not_before REAL DEFAULT 0);      -- no turn starts before this time (a failure's back-off)
CREATE TABLE IF NOT EXISTS messages(
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, channel TEXT, thread INTEGER, author TEXT, body TEXT);
CREATE INDEX IF NOT EXISTS messages_channel ON messages(channel, id);
CREATE INDEX IF NOT EXISTS messages_thread ON messages(thread);
-- Fan-out on write: one row per (agent, message) the agent must be told about.
CREATE TABLE IF NOT EXISTS inbox(agent TEXT, msg INTEGER, PRIMARY KEY(agent, msg)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS tasks(
  id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT, body TEXT DEFAULT '', lane TEXT DEFAULT '',
  status TEXT DEFAULT 'open',      -- open | claimed | done
  owner TEXT DEFAULT '', parent INTEGER, deps TEXT DEFAULT '',  -- deps: comma-separated task ids
  created_by TEXT DEFAULT 'human', created REAL, claimed REAL, done REAL,
  assigned_by TEXT DEFAULT '',     -- who handed the task to its owner, if it was not claimed
  result TEXT DEFAULT '');         -- what the owner reported on closing it: a summary, or the answer
CREATE TABLE IF NOT EXISTS submissions(
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, agent TEXT, branch TEXT, sha TEXT, title TEXT,
  status TEXT,                     -- in_review | awaiting_approval | queued | testing | merged | rejected
  detail TEXT DEFAULT '', reason TEXT DEFAULT '',  -- reason: conflict | tests | score | review | operator | error
  files TEXT DEFAULT '', score REAL, finished REAL);
CREATE INDEX IF NOT EXISTS submissions_status ON submissions(status, id);
CREATE TABLE IF NOT EXISTS reviews(
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, sub INTEGER, reviewer TEXT, verdict TEXT, comment TEXT,
  UNIQUE(sub, reviewer));
CREATE TABLE IF NOT EXISTS turns(
  id INTEGER PRIMARY KEY AUTOINCREMENT, agent TEXT, turn INTEGER, started REAL, ended REAL, ok INTEGER,
  cause TEXT,                      -- kickoff | fresh | inbox | nudge
  tokens_in INTEGER, tokens_out INTEGER, usd REAL, tools INTEGER, tool_seconds REAL,
  compactions INTEGER, error TEXT DEFAULT '');
CREATE INDEX IF NOT EXISTS turns_agent ON turns(agent, turn);
CREATE TABLE IF NOT EXISTS events(
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, agent TEXT, turn INTEGER, kind TEXT, data TEXT);
CREATE INDEX IF NOT EXISTS events_agent ON events(agent, id);
CREATE TABLE IF NOT EXISTS samples(
  ts REAL PRIMARY KEY, agents INTEGER, running INTEGER, held INTEGER, exhausted INTEGER,
  queue INTEGER, in_review INTEGER, merged INTEGER, rejected INTEGER, messages INTEGER,
  tasks_done INTEGER, turns INTEGER, tokens_in INTEGER, tokens_out INTEGER, usd REAL);
CREATE TABLE IF NOT EXISTS evals(
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, sha TEXT UNIQUE, score REAL, detail TEXT,
  seconds REAL, merged INTEGER);
CREATE TABLE IF NOT EXISTS incidents(
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, agent TEXT, turn INTEGER, rule TEXT, excerpt TEXT);
-- Every change of a reporting line: the starting organisation ('config'), hires, and moves.
CREATE TABLE IF NOT EXISTS org_changes(
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, agent TEXT, boss TEXT, by TEXT);
-- Group decisions: a question put to voters for one or more rounds (see protocols.py).
CREATE TABLE IF NOT EXISTS decisions(
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, question TEXT, opened_by TEXT,
  rule TEXT,                       -- majority | consensus | leader
  rounds INTEGER, round INTEGER DEFAULT 1, round_started REAL, voters TEXT, leader TEXT,
  gate INTEGER DEFAULT 0,          -- 1: no task can be taken until this is settled
  open INTEGER DEFAULT 0,          -- 1: voters may add options in round 1
  status TEXT DEFAULT 'open',      -- open | decided | failed
  outcome INTEGER, unanimous INTEGER, closed REAL, detail TEXT DEFAULT '');
-- A decision's options, numbered from 1; `key` is the text in lower case, so an option is listed once.
CREATE TABLE IF NOT EXISTS decision_options(
  decision INTEGER, n INTEGER, text TEXT, key TEXT, PRIMARY KEY(decision, n), UNIQUE(decision, key));
CREATE TABLE IF NOT EXISTS ballots(
  decision INTEGER, round INTEGER, agent TEXT, choice INTEGER, why TEXT, ts REAL,
  PRIMARY KEY(decision, round, agent));
-- Task auctions: the turns an agent expects a task to take.
CREATE TABLE IF NOT EXISTS bids(
  task INTEGER, agent TEXT, turns INTEGER, why TEXT, ts REAL, PRIMARY KEY(task, agent));
-- Agreed, durable facts, one per key; setting a key again replaces it (see board.set_fact).
CREATE TABLE IF NOT EXISTS facts(key TEXT PRIMARY KEY, body TEXT, by TEXT, ts REAL);
-- Durable lessons agents stored on purpose (see memory.remember); `used` counts the times recall returned one.
CREATE TABLE IF NOT EXISTS lessons(
  id INTEGER PRIMARY KEY AUTOINCREMENT, text TEXT, about TEXT DEFAULT '', by TEXT, ts REAL, used INTEGER DEFAULT 0);
-- Vectors an embed command computed for texts (see semantic.py), by the hash of the text.
CREATE TABLE IF NOT EXISTS embeddings(key TEXT PRIMARY KEY, vec TEXT);
-- The lessons a task's agent was shown, to see whether they help (see lessons.py).
CREATE TABLE IF NOT EXISTS lesson_shown(task INTEGER, lesson INTEGER, PRIMARY KEY(task, lesson));
-- Answers to a proposal: each agent it was put to accepts or declines.
CREATE TABLE IF NOT EXISTS responses(
  msg INTEGER, agent TEXT, accept INTEGER, why TEXT, ts REAL, PRIMARY KEY(msg, agent));
-- A verifier's verdict on the merged work as it stood at one commit of the integration branch, or (cmd set)
-- evidence: a command the orchestrator ran on that commit, with its exit code and output tail.
CREATE TABLE IF NOT EXISTS verifications(
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, agent TEXT, sha TEXT, ok INTEGER, text TEXT);
-- Process groups the run started and has not yet seen end (agents' turns, gate, eval and preflight
-- commands), so a driver that starts after one died can end them (see proc.reap). `started` is the
-- group leader's start time as `ps` gives it, to tell the group from a later one that reused its id.
CREATE TABLE IF NOT EXISTS procs(pgid INTEGER PRIMARY KEY, started TEXT, owner TEXT);
-- The runs this run started (family.py). usd: what the child may spend, out of this run's own cap;
-- spent and finished are written by the child when it finishes; lost: it stopped without finishing.
CREATE TABLE IF NOT EXISTS runs(
  name TEXT PRIMARY KEY, dir TEXT, by TEXT, goal TEXT, usd REAL DEFAULT 0, created REAL,
  finished REAL, spent REAL DEFAULT 0, lost INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS judgments(
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, judge TEXT, kind TEXT, target TEXT, label TEXT, detail TEXT);
"""
# Tables whose rows are only ever added, never changed or removed. A checkpoint keeps just how far each
# had grown (its last rowid) instead of a copy; a fork takes the rows up to that point from the live run.
LOGS = ("events", "samples", "incidents", "org_changes", "verifications")
# The schema this code writes. Bump it whenever SCHEMA or ADDED changes: code opening a database with a
# higher number refuses it, and a database with a lower one is migrated on open. 1 = no version stored.
# 4: agent hold state on the row, decision options in their own table, lessons keyed by their
# normalised text, a submission's one re-gate on its row. 5: the runs a run started.
SCHEMA_VERSION = 5
# How long a statement waits for another process's write lock before it fails with "database is locked".
BUSY_SECONDS = 30
# Columns added after the first release; a run started by an older version gets them on open.
ADDED = [
    "lessons ADD COLUMN origin TEXT DEFAULT 'agent'",  # agent | auto | project
    "lessons ADD COLUMN run TEXT DEFAULT ''",  # the earlier run a project lesson comes from
    "agents ADD COLUMN boss TEXT DEFAULT ''",
    "agents ADD COLUMN also TEXT DEFAULT ''",  # dotted-line managers, comma separated
    "tasks ADD COLUMN assigned_by TEXT DEFAULT ''",
    "tasks ADD COLUMN result TEXT DEFAULT ''",
    "verifications ADD COLUMN cmd TEXT DEFAULT ''",  # a run of the verifier's command is evidence, not a verdict
    "verifications ADD COLUMN rc INTEGER",
    "verifications ADD COLUMN out TEXT DEFAULT ''",
    "messages ADD COLUMN kind TEXT DEFAULT ''",  # see board.ASKS and board.NOTES
    "messages ADD COLUMN sent_to TEXT DEFAULT ''",  # who was told, as ',a,b,'
    "messages ADD COLUMN answered REAL",  # when a question or blocker got its reply, or was withdrawn
    "messages ADD COLUMN answered_by TEXT DEFAULT ''",
    "messages ADD COLUMN pinned REAL",  # when it was pinned to its channel
    "messages ADD COLUMN pinned_by TEXT DEFAULT ''",
    # delivery order: 0 operator, swarm and manager, 1 asks, 2 the rest, 3 related posts (these never wake an agent)
    "inbox ADD COLUMN rank INTEGER DEFAULT 2",
    "messages ADD COLUMN escalated REAL",  # when an unanswered blocker was taken to the asker's manager
    "agents ADD COLUMN retired REAL",  # when it left the swarm; `note` says why
    "agents ADD COLUMN turn_started REAL",  # when the turn now running began
    "submissions ADD COLUMN reviewers TEXT DEFAULT ''",  # who was asked to review it, as ',a,b,'
    "submissions ADD COLUMN task INTEGER DEFAULT 0",  # the task it is for, if its author said
    "decisions ADD COLUMN open INTEGER DEFAULT 0",
    "agents ADD COLUMN sess_cached INTEGER DEFAULT 0",  # cached input tokens of the session (see pricing.py)
    "agents ADD COLUMN estimated INTEGER DEFAULT 0",  # 1: some of its usd is tokens x price, not reported by the harness
    "submissions ADD COLUMN plant INTEGER DEFAULT 0",  # 1: a known-bad change planted to test the reviewers
    "agents ADD COLUMN held_by TEXT DEFAULT ''",
    "agents ADD COLUMN failures INTEGER DEFAULT 0",
    "agents ADD COLUMN retry INTEGER DEFAULT 0",
    "agents ADD COLUMN not_before REAL DEFAULT 0",
    "lessons ADD COLUMN key TEXT",  # norm(text): a lesson is stored once (see _schema_4)
    "submissions ADD COLUMN regated INTEGER DEFAULT 0",  # 1: gated again once after a gate that said nothing
]


def norm(text: str) -> str:
    """What makes two lessons the same: their words, in lower case."""
    return " ".join(text.lower().split())


OPERATOR_FILE = "operator.token"
# The one place run totals come from: every agent that ever ran, those who left included.
TOTALS = (
    "SELECT COUNT(*) AS agents, COALESCE(SUM(hold!='retired'), 0) AS active, COALESCE(SUM(turns), 0) AS turns, "
    "COALESCE(SUM(tokens_in), 0) AS tokens_in, COALESCE(SUM(tokens_out), 0) AS tokens_out, "
    "COALESCE(SUM(tokens_in + tokens_out), 0) AS tokens, COALESCE(SUM(usd), 0) AS usd, "
    "COALESCE(SUM(CASE WHEN estimated THEN usd END), 0) AS usd_estimated FROM agents"
)


class SchemaError(ValueError):
    """The run's database was written by newer code than this."""


def check_version(found: int) -> None:
    if found > SCHEMA_VERSION:
        raise SchemaError(f"this run was written by a newer agent-swarm (schema {found}); upgrade")


def digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class DB:
    mods: tuple[str, ...] | None = None  # the run's mods, once known (mods.of)

    def emit(self, event: str, **what) -> None:
        """Tell the run's mods that something happened. The controller replaces this; without one,
        as in a report on a finished run, nobody is listening."""

    def __init__(self, path: Path | str):
        self.path = Path(path)
        self._conn = sqlite3.connect(
            path, check_same_thread=False, isolation_level=None, timeout=BUSY_SECONDS
        )
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        try:
            found = self._conn.execute("PRAGMA user_version").fetchone()[0]
            check_version(found)
        except SchemaError:
            self._conn.close()
            raise
        self._conn.execute("PRAGMA synchronous=NORMAL")  # per connection: takes no lock
        if found < SCHEMA_VERSION:  # only then is there anything to write, so a reader never waits here
            self._migrate()

    def _migrate(self) -> None:
        """Bring an older (or new, empty) database to SCHEMA_VERSION. Every step can run twice, so two
        processes opening an old run at once, or a crash halfway, do no harm; the version goes last."""
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.executescript(SCHEMA)
        for column in ADDED:
            try:
                self._conn.execute(f"ALTER TABLE {column}")
            except sqlite3.OperationalError as e:
                if "duplicate column name" not in str(e):
                    raise
        self._protect_tokens()
        self._schema_4()
        self._conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")

    def _schema_4(self) -> None:
        """Schema 4: a decision's options move from a JSON list to decision_options, and every lesson gets
        its key; a lesson stored twice before (two `swarm remember` at once) keeps its first copy."""
        if "options" in {r[1] for r in self._conn.execute("PRAGMA table_info(decisions)")}:
            self._conn.execute(
                "INSERT OR IGNORE INTO decision_options(decision, n, text, key) "
                "SELECT d.id, j.key + 1, j.value, lower(j.value) FROM decisions d, json_each(d.options) j"
            )
            self._conn.execute("ALTER TABLE decisions DROP COLUMN options")
        self._conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS lessons_key ON lessons(key)")
        rows = self._conn.execute("SELECT id, text FROM lessons WHERE key IS NULL ORDER BY id").fetchall()
        for lesson, text in rows:
            self._conn.execute("UPDATE OR IGNORE lessons SET key=? WHERE id=?", (norm(text or ""), lesson))
        self._conn.execute("DELETE FROM lessons WHERE key IS NULL")

    @contextmanager
    def tx(self) -> Iterator[None]:
        """One transaction: every q/x/many in the block, on this thread, commits together or not at all.
        It begins IMMEDIATE (takes the write lock up front, so a read-then-write cannot lose an update),
        commits when the block ends, and rolls back on any exception, which it passes on. A tx inside a
        tx joins the outer one. Other threads wait for the block to end.

        Keep the block short and synchronous: never await inside it (another coroutine on this thread
        would join the transaction), and do not emit events from it (a mod's handler would run inside it)."""
        with self._lock:
            if self._conn.in_transaction:
                yield
                return
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield
                self._conn.execute("COMMIT")
            except BaseException:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise

    def q(self, sql: str, *args) -> list[dict]:
        with self._lock:
            return [dict(r) for r in self._conn.execute(sql, args).fetchall()]

    def one(self, sql: str, *args) -> dict | None:
        rows = self.q(sql, *args)
        return rows[0] if rows else None

    def val(self, sql: str, *args):
        """First column of the first row."""
        with self._lock:
            row = self._conn.execute(sql, args).fetchone()
        return row[0] if row else None

    def x(self, sql: str, *args) -> tuple[int, int]:
        """Execute a write. Returns (lastrowid, rowcount): a compare-and-set
        (`UPDATE ... WHERE id=? AND status=?`) took effect when rowcount is 1."""
        with self._lock:
            cur = self._conn.execute(sql, args)
            return cur.lastrowid, cur.rowcount

    def many(self, sql: str, rows: list[tuple]) -> None:
        if rows:
            with self.tx():
                self._conn.executemany(sql, rows)

    def meta(self, key: str, default: str | None = None) -> str | None:
        value = self.val("SELECT value FROM meta WHERE key=?", key)
        return default if value is None else value

    def set_meta(self, key: str, value: str) -> None:
        self.x(
            "INSERT INTO meta(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            key, value,
        )  # fmt: skip

    def _protect_tokens(self) -> None:
        """Runs from before tokens were hashed hold raw ones: move the operator's to its file, keep only
        hashes, and drop the agents' (they get a new one with every turn)."""
        if raw := self.meta("operator_token"):
            self.set_operator_token(raw)
            self.x("DELETE FROM meta WHERE key='operator_token'")
        self.x("UPDATE agents SET token='' WHERE length(token)!=64")

    def operator_token(self) -> str:
        """The operator's token, which lives in a file only its owner can read, next to the database."""
        return (self.path.parent / OPERATOR_FILE).read_text().strip()

    def set_operator_token(self, token: str) -> None:
        private.write(self.path.parent / OPERATOR_FILE, token + "\n")
        self.set_meta("operator_hash", digest(token))

    def issue_token(self, agent: str) -> str:
        """A new token for the agent's next turn. Only its hash is kept, so the database cannot give it away."""
        token = secrets.token_urlsafe(24)
        self.x("UPDATE agents SET token=? WHERE name=?", digest(token), agent)
        return token

    def whose(self, token: str) -> str | None:
        """The name of the agent this token belongs to, or None."""
        row = self.one("SELECT name FROM agents WHERE token=? AND hold!='retired'", digest(token))
        return row["name"] if token and row else None

    def totals(self) -> dict:
        """Agents, turns, tokens and dollars over every agent that ever ran, those who left included."""
        return self.one(TOTALS) or {}

    def agent(self, name: str) -> dict | None:
        return self.one("SELECT * FROM agents WHERE name=?", name)

    def close(self) -> None:
        self._conn.close()
