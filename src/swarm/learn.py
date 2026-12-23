"""How a project's runs improve its next ones: measure each run, try one change at a time, and keep a
change only if the runs with it were no worse (the rules are in tuning.py).

Each finished run leaves an outcome in the project's store (`<project>/.swarm/memory.db`, with the
lessons). With `[learn] mode = "apply"` a new run starts with the changes that were kept, plus one on
trial; its agents are told what went wrong in the last run. After `trial_runs` runs a change is kept,
or taken back for good. What a run was given is stored in it, so a resume or a fork has the same. A
study's runs, forks and the runs that runs start teach nothing: they are not the project's usual work."""

import json
import logging
import sqlite3
import time
from contextlib import closing
from pathlib import Path

from . import etiquette, lessons, mods, tuning

log = logging.getLogger(__name__)
SCHEMA = """
CREATE TABLE IF NOT EXISTS outcomes(run TEXT PRIMARY KEY, ts REAL, body TEXT);
CREATE TABLE IF NOT EXISTS changes(
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, key TEXT, was TEXT, now TEXT, why TEXT,
  state TEXT DEFAULT 'trial',  -- trial | kept | reverted
  note TEXT DEFAULT '');
"""


def store(directory: Path, create: bool = True) -> sqlite3.Connection:
    conn = lessons.open_store(directory, create)
    conn.executescript(SCHEMA)
    return conn


def on(cfg) -> bool:
    return cfg.learn.mode != "off" and cfg.run.memory == "project"


def outcomes(conn) -> list[dict]:
    return [
        {"run": r["run"], "ts": r["ts"], **json.loads(r["body"])}
        for r in conn.execute("SELECT * FROM outcomes ORDER BY ts")
    ]


def changes(conn) -> list[dict]:
    rows = [dict(r) for r in conn.execute("SELECT * FROM changes ORDER BY id")]
    return [{**r, "was": json.loads(r["was"]), "now": json.loads(r["now"])} for r in rows]


# ---- measuring a run -----------------------------------------------------------------------------


def measure(db) -> dict:
    """The outcome of a finished run, from its database (see tuning.py for the fields)."""
    n = lambda sql, *args: db.val(sql, *args) or 0
    agents = db.q("SELECT name, template, tokens_in, tokens_out, usd FROM agents")
    done = {r["owner"]: r["n"] for r in db.q("SELECT owner, COUNT(*) AS n FROM tasks WHERE status='done' GROUP BY owner")}  # fmt: skip
    merged = {r["agent"] for r in db.q("SELECT agent FROM submissions WHERE status='merged' AND plant=0")}
    team: dict[str, int] = {}
    idle: dict[str, int] = {}
    for a in agents:
        team[a["template"]] = team.get(a["template"], 0) + 1
        if a["name"] not in merged and not done.get(a["name"]):
            idle[a["template"]] = idle.get(a["template"], 0) + 1
    tasks, finished = sum(done.values()), n("SELECT COUNT(*) FROM tasks WHERE status!='done'") == 0
    posts = [r["body"] for r in db.q("SELECT body FROM messages WHERE author IN (SELECT name FROM agents)")]
    turns = n("SELECT COUNT(*) FROM turns")
    merges = n("SELECT COUNT(*) FROM submissions WHERE status='merged' AND plant=0")
    rejected = {r["reason"]: r["n"] for r in db.q(
        "SELECT reason, COUNT(*) AS n FROM submissions WHERE status='rejected' AND plant=0 GROUP BY reason")}  # fmt: skip
    signals = {
        "idle": idle,
        # hoarding needs others who could have taken the work: enough agents and enough tasks
        "top_share": max(done.values()) / tasks if len(agents) >= 3 and tasks >= len(agents) else 0,
        "empty_turns": n("SELECT COUNT(*) FROM turns WHERE COALESCE(tools, 0)=0") / turns if turns else 0,
        "posts": len(posts),
        "courtesies": sum(map(etiquette.courtesy, posts)),
        "refused": n("SELECT COUNT(*) FROM incidents WHERE rule='guard'"),
        "submissions": n("SELECT COUNT(*) FROM submissions WHERE plant=0"),
        "failed_gate": rejected.get("tests", 0),
        "conflicts": rejected.get("conflict", 0),
    }
    learned = json.loads(db.meta("learned") or "{}")
    return {
        "ok": db.meta("finish_reason") in ("tasks_done", "verified", "quiescent") and finished,
        "work": tasks or merges,
        "minutes": (float(db.meta("finished_at")) - float(db.meta("started_at"))) / 60,
        "tokens": sum(a["tokens_in"] + a["tokens_out"] for a in agents),
        "usd": sum(a["usd"] or 0 for a in agents),
        "score": db.val("SELECT score FROM evals ORDER BY id DESC LIMIT 1"),
        "team": team,
        "turns": turns,
        "changes": [c["id"] for c in learned.get("changes", [])],
        "signals": signals,
    }


def record(directory: Path, db, learn: tuning.Learn) -> dict | None:
    """Keep a finished run's outcome and decide the change on trial. A run recorded again (it was
    reopened) replaces its outcome. None for a run that teaches nothing."""
    if db.meta("finished_at") is None or db.meta("parent") or db.meta("forked_from"):
        return None
    got = measure(db)
    with closing(store(directory)) as conn, conn:
        conn.execute(
            "INSERT OR REPLACE INTO outcomes(run, ts, body) VALUES(?,?,?)",
            (f"{db.meta('run_name')}@{db.meta('started_at')}", float(db.meta("started_at")), json.dumps(got)),
        )
        settle(conn, learn)
    return got


def settle(conn, learn: tuning.Learn) -> None:
    runs = outcomes(conn)
    for c in changes(conn):
        if c["state"] != "trial":
            continue
        trial = [r for r in runs if c["id"] in r["changes"]]
        before = [r for r in runs if c["id"] not in r["changes"] and r["ts"] < c["ts"]][-learn.min_runs :]
        state, note = tuning.verdict(learn, before, trial)
        if state:
            conn.execute("UPDATE changes SET state=?, note=? WHERE id=?", (state, note, c["id"]))
            log.info("learned change %s = %s is %s: %s", c["key"], c["now"], state, note)


@mods.on("run_end")
def ended(ctl, reason: str) -> None:
    if on(ctl.cfg):
        record(ctl.cfg.project_dir, ctl.db, ctl.cfg.learn)


# ---- setting up the next one -----------------------------------------------------------------------


def fits(cfg, change: dict) -> bool:
    """Whether a learned change still speaks about this config. What the operator writes down wins: a
    setting given in the config, or a team whose size was changed since, is left as it is."""
    section, *rest = change["key"].split(".")
    if section == "agents":
        t = cfg.templates.get(rest[0])
        return bool(t) and t.count == change["was"]
    return rest[0] not in cfg.effective.get(section, {})


def apply(cfg, change: dict) -> None:
    section, *rest = change["key"].split(".")
    if section == "agents":
        cfg.templates[rest[0]].count = change["now"]
    else:
        setattr(getattr(cfg, section), rest[0], change["now"])


def plan(cfg, conn) -> tuple[list[dict], dict | None, list[str]]:
    """(the changes in force, the next one worth a trial, what to tell the agents)."""
    runs, known = outcomes(conn), changes(conn)
    force = [c for c in known if c["state"] != "reverted" and fits(cfg, c)]
    if any(c["state"] == "trial" for c in force):
        return force, None, tuning.habits(cfg, runs)
    ids = {c["id"] for c in force}
    was = {(c["key"], str(c["now"])) for c in known if c["state"] == "reverted"}
    for c in force:  # the next change starts from the settings with these in force
        apply(cfg, c)
    new = tuning.propose(cfg, [r for r in runs if set(r["changes"]) == ids], was)
    for c in force:
        apply(cfg, {**c, "now": c["was"]})
    return force, new, tuning.habits(cfg, runs)


def begin(ctl) -> None:
    """Before a run's agents are made: a new run is given what the project has learned; a run that is
    started again keeps what it was given."""
    cfg, db = ctl.cfg, ctl.db
    if (
        db.meta("operator_hash") is None
        and db.meta("learned") is None
        and on(cfg)
        and cfg.learn.mode == "apply"
    ):
        with closing(store(cfg.project_dir)) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")  # of two runs that start at once, one starts the trial
            force, new, told = plan(cfg, conn)
            if new:
                values = (time.time(), new["key"], json.dumps(new["was"]), json.dumps(new["now"]), new["why"])
                cur = conn.execute("INSERT INTO changes(ts, key, was, now, why) VALUES(?,?,?,?,?)", values)
                force = [*force, {**new, "id": cur.lastrowid, "state": "trial"}]
        keep = ("id", "key", "was", "now", "why", "state")
        given = {"changes": [{k: c[k] for k in keep} for c in force], "habits": told}
        db.set_meta("learned", json.dumps(given))
    for c in json.loads(db.meta("learned") or "{}").get("changes", []):
        if fits(cfg, c):
            apply(cfg, c)
            log.info("learned: %s", describe(c))


@mods.kickoff
def told(ctl, spec) -> str:
    """What the last run got wrong, in every agent's first prompt."""
    return "\n".join(f"- {h}" for h in json.loads(ctl.db.meta("learned") or "{}").get("habits", []))


@mods.metrics
def metrics(db) -> dict:
    return {"learned_changes": len(json.loads(db.meta("learned") or "{}").get("changes", []))}


def describe(c: dict) -> str:
    state = f" ({c['state']})" if c.get("state") else ""
    return f"{c['key']} {c['was']} -> {c['now']}{state}: {c['why']}"
