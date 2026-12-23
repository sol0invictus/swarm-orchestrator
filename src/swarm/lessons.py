"""Lessons the swarm writes itself, shows when they matter, and keeps across runs.

A rejection (review, gate, preflight) is stored as a lesson about the files it touched, and so is what
a task needed to merge after a rejection, both from text the swarm already has. A lesson that applies
is shown when its task is claimed and submitted, and to a reviewer of a diff that touches its files.
With `[run] memory = "project"` lessons and facts are also kept in `<project>/.swarm/memory.db`: a new
run in the project starts with them, marked with the run they come from, and a lesson that no run
showed to anyone in `limits.lesson_runs` runs is dropped. "run" keeps memory in the run's database
only, "none" switches lessons off."""

import json
import re
import sqlite3
import time
from contextlib import closing
from pathlib import Path

from . import memory, mods

SCHEMA = """
CREATE TABLE IF NOT EXISTS lessons(
  id INTEGER PRIMARY KEY AUTOINCREMENT, key TEXT UNIQUE, text TEXT, about TEXT DEFAULT '', by TEXT, ts REAL,
  run TEXT DEFAULT '', origin TEXT DEFAULT 'agent',
  shown INTEGER DEFAULT 0, first INTEGER DEFAULT 0,  -- tasks shown it; of those, merged first time
  idle INTEGER DEFAULT 0);                          -- runs started since a task was last shown it
CREATE TABLE IF NOT EXISTS facts(key TEXT PRIMARY KEY, body TEXT, by TEXT, ts REAL, run TEXT);
"""
PATHS = re.compile(r"[\w.-]+(?:/[\w.-]+)+|[\w-]+\.[A-Za-z]\w{1,4}\b")
CLIP = 200
LESSON_CHARS = 400


def clip(text: str, n: int = CLIP) -> str:
    text = " ".join(text.split())
    return text if len(text) <= n else text[: n - 3] + "..."


# ---- the project's store ------------------------------------------------------------------------


class StoreError(ValueError):
    """The project's store is missing, or an import is malformed."""


# What `import_` reads from each line, by kind: None marks a field it needs, anything else its default.
FIELDS = {
    "lesson": {
        "text": None,
        "about": "",
        "by": "",
        "ts": 0.0,
        "run": "",
        "origin": "agent",
        "shown": 0,
        "first": 0,
    },
    "fact": {"key": None, "body": None, "by": "", "ts": 0.0, "run": ""},
}


def open_store(directory: Path, create: bool = True) -> sqlite3.Connection:
    """The project's store in `directory`. Without `create`, one that is not there is an error, not made."""
    path = directory / "memory.db"
    if create:
        directory.mkdir(parents=True, exist_ok=True)
    elif not path.exists():
        raise StoreError(f"there is no project memory at {path}")
    conn = sqlite3.connect(
        path if create else f"{path.resolve().as_uri()}?mode=rw", uri=not create, timeout=10
    )
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    return conn


def keep(cfg, sql: str, *args) -> None:
    """Write through to the project's store, where this run uses one."""
    if cfg.run.memory == "project":
        with closing(open_store(cfg.project_dir)) as conn, conn:
            conn.execute(sql, args)


def listing(directory: Path) -> list[dict]:
    """The project's lessons, the ones that helped most first."""
    with closing(open_store(directory, create=False)) as conn:
        rows = conn.execute("SELECT * FROM lessons ORDER BY first DESC, shown DESC, ts DESC").fetchall()
    return [dict(r) for r in rows]


def forget(directory: Path, lesson: int) -> bool:
    with closing(open_store(directory, create=False)) as conn, conn:
        return conn.execute("DELETE FROM lessons WHERE id=?", (lesson,)).rowcount > 0


def export(directory: Path) -> str:
    with closing(open_store(directory, create=False)) as conn:
        rows = [("lesson", r) for r in conn.execute("SELECT * FROM lessons ORDER BY id")]
        rows += [("fact", r) for r in conn.execute("SELECT * FROM facts ORDER BY key")]
    return "".join(json.dumps({"kind": kind, **dict(r)}) + "\n" for kind, r in rows)


def parse(text: str) -> list[tuple[str, dict]]:
    """`export`'s lines as (kind, fields), each field there or defaulted. A line that is not one names its number."""
    out = []
    for n, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        try:
            r = json.loads(line)
        except ValueError as e:
            raise StoreError(f"line {n} is not JSON: {e}") from None
        kind = r.get("kind") if isinstance(r, dict) else None
        if kind not in FIELDS:
            raise StoreError(f"line {n}: the kind is one of {', '.join(FIELDS)}, not {kind!r}")
        got = {k: v if r.get(k) is None else r[k] for k, v in FIELDS[kind].items()}
        if missing := [k for k, v in FIELDS[kind].items() if v is None and not str(got[k] or "").strip()]:
            raise StoreError(f"line {n}: a {kind} needs {', '.join(missing)}")
        out.append((kind, got))
    return out


def import_(directory: Path, text: str) -> tuple[int, int]:
    """Lessons and facts from `export`'s lines; those already there are left alone. (lessons, facts) added.
    All or nothing: one bad line imports none."""
    rows, added = parse(text), [0, 0]
    with closing(open_store(directory)) as conn, conn:
        for kind, r in rows:
            if kind == "lesson":
                conn.execute(
                    "INSERT OR IGNORE INTO lessons(key, text, about, by, ts, run, origin, shown, first) "
                    "VALUES(?,?,?,?,?,?,?,?,?)",
                    (memory.norm(r["text"]), r["text"], r["about"], r["by"], r["ts"], r["run"], r["origin"],
                     r["shown"], r["first"]),
                )  # fmt: skip
            else:
                conn.execute(
                    "INSERT OR IGNORE INTO facts(key, body, by, ts, run) VALUES(?,?,?,?,?)",
                    (r["key"], r["body"], r["by"], r["ts"], r["run"]),
                )
            added[kind == "fact"] += conn.execute("SELECT changes()").fetchone()[0]
    return added[0], added[1]


# ---- a run's own lessons ------------------------------------------------------------------------


@mods.on("run_start")
def begin(ctl) -> None:
    """A new run in a project starts with what earlier runs kept (once, however often it is resumed)."""
    cfg, db = ctl.cfg, ctl.db
    if cfg.run.memory != "project" or db.meta("memory:begun"):
        return
    db.set_meta("memory:begun", "1")
    cap = (
        max(cfg.limits.max_lessons // 2, 1) if cfg.limits.max_lessons else -1
    )  # room is left for what this run learns
    with closing(open_store(cfg.project_dir)) as conn, conn:
        conn.execute("UPDATE lessons SET idle=idle+1")
        if cfg.limits.lesson_runs:
            conn.execute("DELETE FROM lessons WHERE idle>=?", (cfg.limits.lesson_runs,))
        old = conn.execute("SELECT * FROM lessons ORDER BY first DESC, shown DESC, ts DESC LIMIT ?", (cap,))
        db.many(
            "INSERT OR IGNORE INTO lessons(key, text, about, by, ts, origin, run) VALUES(?,?,?,?,?,'project',?)",
            [
                (memory.norm(r["text"]), r["text"], r["about"], r["by"], r["ts"], r["run"])
                for r in old.fetchall()
            ],
        )
        facts = conn.execute("SELECT * FROM facts ORDER BY ts DESC LIMIT ?", (cfg.limits.max_facts or -1,))
        for f in facts.fetchall():
            db.x(
                "INSERT OR IGNORE INTO facts(key, body, by, ts) VALUES(?,?,?,?)",
                f["key"], f"{f['body']} (from an earlier run, {f['run']})", f["by"], f["ts"],
            )  # fmt: skip


def remember(cfg, db, who: str, text: str, about: str = "", origin: str = "agent") -> tuple[int, bool]:
    """`memory.remember`, written through to the project's store."""
    if cfg.run.memory == "none":
        raise memory.RecallError('lessons are off in this run ([run] memory = "none")')
    lesson, new = memory.remember(db, who, text, about, cfg.limits.max_lessons, origin)
    if new:
        keep(
            cfg, "INSERT OR IGNORE INTO lessons(key, text, about, by, ts, run, origin) VALUES(?,?,?,?,?,?,?)",
            memory.norm(text), text.strip(), about.strip(), who, time.time(), cfg.run.name, origin,
        )  # fmt: skip
    return lesson, new


def keep_fact(cfg, who: str, key: str, body: str) -> None:
    if body.strip():  # one statement, so two agents that set the same key at once do not collide
        keep(cfg, "INSERT OR REPLACE INTO facts(key, body, by, ts, run) VALUES(?,?,?,?,?)",
             key, body.strip(), who, time.time(), cfg.run.name)  # fmt: skip
    else:
        keep(cfg, "DELETE FROM facts WHERE key=?", key)


def learn(cfg, db, text: str, about: str = "") -> None:
    """A lesson the swarm writes itself. One that is a repeat, or does not fit under half the cap, is dropped:
    the other half stays free for `swarm remember`. Lessons brought from the project share that half."""
    cap = cfg.limits.max_lessons
    if cap and db.val("SELECT COUNT(*) FROM lessons WHERE origin IN ('auto','project')") >= max(cap // 2, 1):
        return
    try:
        remember(cfg, db, "swarm", clip(text, LESSON_CHARS), clip(about, LESSON_CHARS), "auto")
    except memory.RecallError:
        pass


def files_of(files: str) -> str:
    return " ".join(files.split()[:5])


@mods.on("rejected")
def rejected(ctl, submission: dict) -> None:
    s = submission
    if s["reason"] != "error":  # the queue's own failure says nothing about the work
        learn(ctl.cfg, ctl.db, f"Rejected ({s['reason']}): {s['title']}. {s['detail']}", files_of(s["files"]))


@mods.on("merged")
def merged(ctl, submission: dict) -> None:
    """A task that merged after a rejection: what the reviewer said both times is the lesson. And the
    lessons its agent was shown are counted as having come with a first-time merge, or not."""
    db, s = ctl.db, submission
    if not s["task"]:
        return
    tries = db.q(
        "SELECT * FROM submissions WHERE task=? AND plant=0 AND status='rejected' AND id<? ORDER BY id",
        s["task"], s["id"],
    )  # fmt: skip
    if not tries:
        for r in db.q(
            "SELECT text FROM lessons WHERE id IN (SELECT lesson FROM lesson_shown WHERE task=?)", s["task"]
        ):
            keep(ctl.cfg, "UPDATE lessons SET first=first+1 WHERE key=?", memory.norm(r["text"]))
        return
    asked = db.one("SELECT comment FROM reviews WHERE sub=? AND verdict='approve' ORDER BY id", s["id"])
    title = db.val("SELECT title FROM tasks WHERE id=?", s["task"])
    learn(
        ctl.cfg, db,
        f"Task {title!r} was rejected first ({tries[-1]['reason']}: {clip(tries[-1]['detail'], 150)}). "
        f"It merged as {clip(s['title'], 100)!r}" + (f", approved: {clip(asked['comment'], 150)}" if asked else "."),
        files_of(s["files"]),
    )  # fmt: skip


# ---- showing them -------------------------------------------------------------------------------


def relevant(cfg, db, files: str, text: str = "") -> list[dict]:
    """The lessons about these files (or paths named in `text`), then, for a text, the best ranked."""
    if cfg.run.memory == "none" or not cfg.session.recall_hits:
        return []
    paths = {*files.split(), *PATHS.findall(text)}
    paths |= {p.rsplit("/", 1)[-1] for p in paths}
    rows = db.q("SELECT * FROM lessons ORDER BY id")
    found = [r for r in rows if any(p in f"{r['about']} {r['text']}" for p in paths)]
    if text.strip() and memory.words(text):
        docs = [{"ref": r["id"], "text": memory.lesson_text(r), "ts": r["ts"]} for r in rows]
        ranked = memory.ranker(cfg.session.recall, db, cfg.session.embed_command)(text, docs)
        found += [r for r in rows if r["id"] in {d["ref"] for d in ranked} and r not in found]
    return found[: cfg.session.recall_hits]


def show(cfg, db, task: int, found: list[dict]) -> None:
    """Count these as shown to the agent of a task, once each."""
    for r in found if task else []:
        if db.x("INSERT OR IGNORE INTO lesson_shown(task, lesson) VALUES(?,?)", task, r["id"])[1]:
            keep(cfg, "UPDATE lessons SET shown=shown+1, idle=0 WHERE key=?", memory.norm(r["text"]))


def note(found: list[dict], about: str) -> str:
    """ "3 lessons about src/x.py: ..." for the agent or reviewer, or nothing."""
    if not found:
        return ""
    n = f"{len(found)} lesson{'s' * (len(found) != 1)}"
    return f"{n} about {about}: " + " | ".join(f"[{r['id']}] {clip(r['text'])}" for r in found)


def claim_note(cfg, db, task: int) -> str:
    t = db.one("SELECT title, body FROM tasks WHERE id=?", task)
    found = relevant(cfg, db, "", f"{t['title']} {t['body']}")
    show(cfg, db, task, found)
    return note(found, f"task {task}")


def submit_note(cfg, db, sub: int) -> str:
    s = db.one("SELECT files, task FROM submissions WHERE id=?", sub)
    found = relevant(cfg, db, s["files"])
    show(cfg, db, s["task"], found)
    return note(found, files_of(s["files"]))


def review_note(cfg, db, sub: int) -> str:
    s = db.one("SELECT files FROM submissions WHERE id=?", sub)
    return note(relevant(cfg, db, s["files"]), files_of(s["files"])) if s else ""


@mods.metrics
def metrics(db) -> dict:
    """Lessons by who wrote them, and whether showing a task a lesson went with a first-time merge."""
    shown = {r["task"] for r in db.q("SELECT DISTINCT task FROM lesson_shown")}
    tasks = db.q(
        "SELECT s.task, (SELECT COUNT(*) FROM submissions r WHERE r.task=s.task AND r.plant=0 "
        "AND r.status='rejected' AND r.id<s.id) AS tries FROM submissions s "
        "WHERE s.status='merged' AND s.plant=0 AND s.task>0"
    )

    def rate(group: list[dict]) -> float | None:
        return sum(1 for t in group if not t["tries"]) / len(group) if group else None

    by = {o: db.val("SELECT COUNT(*) FROM lessons WHERE origin=?", o) for o in ("agent", "auto", "project")}
    return {
        "lessons_by_agents": by["agent"],
        "lessons_automatic": by["auto"],
        "lessons_from_earlier_runs": by["project"],
        "lessons_shown": db.val("SELECT COUNT(*) FROM lesson_shown"),
        "first_time_merge_shown": rate([t for t in tasks if t["task"] in shown]),
        "first_time_merge_not_shown": rate([t for t in tasks if t["task"] not in shown]),
    }
