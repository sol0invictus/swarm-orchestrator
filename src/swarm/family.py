"""Runs that start runs, and the channel between them.

An agent may start a child run (`swarm spawn`) where `[spawn] who` lets it: a team of this run's own
agent templates with its own goal, tasks and budget, working on a branch that starts at this run's
merged work. The child's folder sits next to its parent's, and its budget is taken out of the parent's.
A run's family is its parent, its children and its siblings. `swarm tell <run>` leaves a message on
that run's board, and a child that finishes tells whoever started it where its work is.

Each run keeps its own database. The parent's `runs` table lists its children; a child's meta holds
`parent` (the parent's data folder), `depth` and `spawned_by`. A message to another run is written
straight into that run's database, so it is kept while the run is stopped and read when it resumes.
"""

import copy
import json
import logging
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from . import board, lock, mods, private
from .db import DB
from .errors import SwarmError
from .schema import checked

log = logging.getLogger(__name__)
CHANNEL = "runs"  # where another run's messages appear on a run's board
GOAL_CHARS, TASKS = 2000, 40


@dataclass
class Spawn:
    """`[spawn]`: whether this run's agents may start runs of their own, and how far that goes."""

    who: str = checked("", registry="hire")  # "" nobody | anyone | managers | a hire policy from a mod
    max_runs: int = 4  # child runs this run may start in all
    max_depth: int = 1  # how many runs deep: 1 = this run's children start none
    max_agents: int = checked(4, min=1)  # agents in one child run
    max_minutes: float = 60  # a child's limits.max_run_minutes, at most
    max_usd: float = 0  # a child's limits.max_run_usd, at most; 0 = only this run's own cap bounds it


@dataclass(frozen=True)
class Kin:
    name: str
    relation: str  # parent | child | sibling
    dir: Path
    state: str  # running | stopped | finished
    goal: str
    branch: str  # where its merged work is


@contextmanager
def _open(data_dir: Path) -> Iterator[DB]:
    """Another run's database, for one read or one message."""
    if not (data_dir / "swarm.db").exists():
        raise SwarmError(f"the run in {data_dir} is gone")
    db = DB(data_dir / "swarm.db")
    try:
        yield db
    finally:
        db.close()


def _kin(relation: str, data_dir: Path) -> Kin | None:
    try:
        with _open(data_dir) as db:
            raw = json.loads(db.meta("manifest") or "{}").get("config", {}).get("run", {})
            done = db.meta("finished_at") is not None
    except (SwarmError, ValueError):
        return None  # a folder someone removed is not family any more
    state = "finished" if done else "running" if lock.holder(data_dir) else "stopped"
    return Kin(data_dir.name, relation, data_dir, state, raw.get("goal", ""), f"swarm/{data_dir.name}/main")


def kin(db: DB) -> list[Kin]:
    """This run's family: its parent, its children, and the parent's other children."""
    found = [("child", Path(r["dir"])) for r in db.q("SELECT dir FROM runs ORDER BY created")]
    if parent := db.meta("parent"):
        found.insert(0, ("parent", Path(parent)))
        try:
            with _open(Path(parent)) as up:
                mine = db.meta("run_name")
                found += [
                    ("sibling", Path(r["dir"]))
                    for r in up.q("SELECT name, dir FROM runs")
                    if r["name"] != mine
                ]
        except SwarmError:
            pass
    return [k for relation, path in found if (k := _kin(relation, path))]


def branches(db: DB) -> tuple[str, ...]:
    """Where the work of the runs this run started is: what its sandboxed agents are shown, to merge."""
    return tuple(f"swarm/{r['name']}/main" for r in db.q("SELECT name FROM runs ORDER BY created"))


def reserved(db: DB) -> float:
    """Dollars of this run's cost cap that belong to its children: what a finished child spent, and
    what an unfinished one may still spend."""
    return db.val("SELECT COALESCE(SUM(CASE WHEN finished IS NULL THEN usd ELSE spent END), 0) FROM runs")


def _budget(ctl, minutes: float, usd: float) -> tuple[float, float]:
    """The child's time and cost limits: what was asked for, held to `[spawn]` and to what this run has left."""
    lim, s, db = ctl.cfg.limits, ctl.cfg.spawn, ctl.db
    minutes = min(minutes or s.max_minutes, s.max_minutes) if s.max_minutes else minutes
    if lim.max_run_minutes:
        left = lim.max_run_minutes - (time.time() - float(db.meta("started_at"))) / 60
        if left <= 1:
            raise SwarmError("this run has no time left to give a new run")
        minutes = min(minutes or left, left)
    usd = min(usd or s.max_usd, s.max_usd) if s.max_usd else usd
    if lim.max_run_usd:
        left = lim.max_run_usd - db.totals()["usd"] - reserved(db)
        if not usd or usd > left:
            raise SwarmError(
                f"this run has ${left:.2f} of its ${lim.max_run_usd:.2f} left to give: say --usd, at most that"
            )
    return minutes, usd


def _config(ctl, name: str, goal: str, tasks: list[str], agents: dict[str, int], minutes: float, usd: float):
    """The child's config: this run's, with its own name, goal, tasks, team and limits."""
    from .config import parse  # config.py needs this module
    from .runend import GOALS

    cfg = ctl.cfg
    raw = copy.deepcopy(cfg.effective)
    run = raw.setdefault("run", {})
    run.pop("tasks_file", None)
    run.update(
        name=name, goal=goal, base_branch=cfg.integration_branch,
        stop_when=cfg.run.stop_when if cfg.run.stop_when in GOALS else "quiescent",
    )  # fmt: skip
    raw["tasks"], raw["waves"], raw["decisions"] = [{"title": t} for t in tasks], [], []
    for a in raw.get("agents", []):
        a["count"] = agents.get(a["name"], 0)
    raw.setdefault("limits", {}).update(max_run_minutes=minutes, max_run_usd=usd)
    where = cfg.data_dir.parent / name
    parse(raw, where, where)  # refused here, with the reason, rather than in the child's log
    return raw, where


def spawn(
    ctl, me: str, name: str, goal: str, tasks: list[str], agents: dict[str, int], minutes: float = 0, usd: float = 0
) -> Path:  # fmt: skip
    """Create a child run for `me` and record it. The caller starts it (`start`)."""
    from .config import NAME  # config.py needs this module

    cfg, db, s = ctl.cfg, ctl.db, ctl.cfg.spawn
    if not s.who:
        raise SwarmError("agents cannot start runs in this run")
    if mods.hire.about(s.who).get("vote"):
        raise SwarmError(f"[spawn] who = {s.who!r} puts a hire to a vote, and a run is not started by a vote")
    if me != "human" and (why := mods.hire.get(s.who)(ctl, me)):
        raise SwarmError(why)
    depth = int(db.meta("depth") or 0)
    if depth >= s.max_depth:
        raise SwarmError(f"this run is {depth} runs deep, and runs may be {s.max_depth} deep")
    goal, tasks = goal.strip()[:GOAL_CHARS], [t.strip() for t in tasks if t.strip()][:TASKS]
    if not NAME.match(name) or not goal:
        raise SwarmError(f"a run needs a goal and a name that matches {NAME.pattern}")
    agents = agents or {db.agent(me)["template"] if db.agent(me) else next(iter(cfg.templates)): 1}
    if unknown := set(agents) - set(cfg.templates):
        raise SwarmError(f"no agent template {min(unknown)!r}; there are: {', '.join(cfg.templates)}")
    if min(agents.values()) < 0 or not 1 <= sum(agents.values()) <= s.max_agents:
        raise SwarmError(f"a run you start has 1 to {s.max_agents} agents")
    with ctl.growing:  # the cap and the budget are read, then used
        if db.val("SELECT COUNT(*) FROM runs") >= s.max_runs:
            raise SwarmError(f"this run has started {s.max_runs} runs, its cap")
        minutes, usd = _budget(ctl, minutes, usd)
        raw, where = _config(ctl, name, goal, tasks, agents, minutes, usd)
        if where.exists():
            raise SwarmError(f"there is already a run named {name}: give this one another name")
        child = DB(private.folder(where) / "swarm.db")
        try:
            with child.tx():
                child.set_meta("manifest", json.dumps({"config": raw}))
                child.set_meta("parent", str(cfg.data_dir))
                child.set_meta("depth", str(depth + 1))
                child.set_meta("spawned_by", me)
        finally:
            child.close()
        db.x(
            "INSERT INTO runs(name, dir, by, goal, usd, created) VALUES(?,?,?,?,?,?)",
            name, str(where), me, goal, usd, time.time(),
        )  # fmt: skip
    return where


async def start(ctl, name: str) -> None:
    """Drive a child run from this process, and wait until it answers."""
    where = Path(ctl.db.val("SELECT dir FROM runs WHERE name=?", name))
    ctl.children.spawn(name, where, str(where))
    await ctl.children.ready(name)


def _alive(ctl, r: dict) -> bool:
    return ctl.children.alive(r["name"]) or bool(lock.holder(Path(r["dir"])))


def working(ctl) -> list[str]:
    """The child runs this run waits for."""
    return [
        r["name"] for r in ctl.db.q("SELECT name, dir FROM runs WHERE finished IS NULL") if _alive(ctl, r)
    ]


def resume(ctl) -> None:
    """When this run starts again, its unfinished children that nobody drives start again too."""
    for r in ctl.db.q("SELECT name, dir FROM runs WHERE finished IS NULL"):
        if not _alive(ctl, r) and (Path(r["dir"]) / "swarm.db").exists():
            ctl.db.x("UPDATE runs SET lost=0 WHERE name=?", r["name"])
            ctl.children.spawn(r["name"], Path(r["dir"]), r["dir"])


@mods.on("tick")
def _lost(ctl) -> None:
    """A child that stopped without finishing: whoever started it is told, once."""
    for r in ctl.db.q("SELECT name, dir, by FROM runs WHERE finished IS NULL AND lost=0"):
        if not _alive(ctl, r) and ctl.db.x("UPDATE runs SET lost=1 WHERE name=? AND lost=0", r["name"])[1]:
            text = f"Run {r['name']} stopped without finishing: see serve.log in {r['dir']}. Its work so far is on branch swarm/{r['name']}/main."
            ctl.incident("swarm", 0, "run-lost", text)
            _deliver(ctl.db, r["by"], text)


def _deliver(db: DB, to: str, text: str) -> None:
    """Leave `text` on a run's board: for one of its agents when `to` names one who has not left, else for all."""
    if db.one(f"SELECT 1 FROM agents WHERE name=? AND {board.PRESENT}", to):
        board.tell(db, to, text)
    else:
        board.post(db, "swarm", CHANNEL, f"{text} @all")


def tell(db: DB, me: str, to: str, text: str) -> None:
    """A message from `me` to another run of this run's family."""
    family = kin(db)
    target = next((k for k in family if k.name == to), None)
    if not target:
        names = ", ".join(f"{k.name} ({k.relation})" for k in family) or "none"
        raise SwarmError(f"no run {to!r} in this run's family: {names}")
    if target.state == "finished":
        raise SwarmError(f"run {to} has finished; its work is on branch {target.branch}")
    mine = db.meta("run_name")
    said = f'From {me} in run {mine}: {text}\nAnswer with `swarm tell {mine} "<text>"`.'
    with _open(target.dir) as other:
        started_me = (
            other.val("SELECT by FROM runs WHERE name=?", mine) if target.relation == "parent" else ""
        )
        _deliver(other, started_me or "", said)


def report(ctl, reason: str) -> None:
    """A child run that finished tells its parent: what came of it and where its work is."""
    db, cfg = ctl.db, ctl.cfg
    if not (parent := db.meta("parent")):
        return
    done = db.val("SELECT COUNT(*) FROM tasks WHERE status='done'")
    merged = db.val("SELECT COUNT(*) FROM submissions WHERE status='merged'")
    text = (
        f"Run {cfg.run.name} has finished ({reason}): {merged} changes merged, {done} of "
        f"{db.val('SELECT COUNT(*) FROM tasks')} tasks done. Its work is on branch {cfg.integration_branch} "
        f"of the repository: `git merge {cfg.integration_branch}` brings it into your copy."
    )
    with _open(Path(parent)) as up:
        up.x(
            "UPDATE runs SET finished=?, spent=?, lost=0 WHERE name=?",
            time.time(), db.totals()["usd"], cfg.run.name,
        )  # fmt: skip
        _deliver(up, up.val("SELECT by FROM runs WHERE name=?", cfg.run.name) or "", text)
