"""Checkpoints of a run, and forks from them.

A checkpoint is a snapshot of the run's database and notes, plus where the integration branch and
every agent's branch stood. A fork is a new run that starts from a checkpoint, optionally with config
changes: the same state, continued under a different organization, model or rule.

What a fork does not carry over: uncommitted changes in the agents' worktrees, and the agents'
conversation memory (their harness sessions belong to the old worktrees). Agents in a fork start a
fresh session and are pointed at their notes and the git log."""

import copy
import json
import secrets
import shutil
import sqlite3
import time
from pathlib import Path
from typing import Any

from . import mods
from .config import NAME, Config, apply_overrides, parse, prepare
from .controller import Controller
from .db import DB
from .errors import SwarmError
from .mergeq import INTEGRATION, git

# Every timestamp in the database. A fork moves them all forward by the time that passed since the
# checkpoint, so its clock carries on from the checkpoint instead of showing a gap.
TIMES = {
    "agents": ["created", "retired"], "messages": ["ts", "answered", "pinned", "escalated"], "tasks": ["created", "claimed", "done"],
    "submissions": ["ts", "finished"], "reviews": ["ts"], "turns": ["started", "ended"], "events": ["ts"],
    "samples": ["ts"], "evals": ["ts"], "incidents": ["ts"], "org_changes": ["ts"], "judgments": ["ts"],
    "decisions": ["ts", "round_started", "closed"], "ballots": ["ts"], "bids": ["ts"], "facts": ["ts"], "lessons": ["ts"], "responses": ["ts"], "verifications": ["ts"],
}  # fmt: skip


def reload(data_dir: Path, overrides: dict[str, Any] | None = None) -> tuple[Config, DB]:
    """A run's config as it was started, from the manifest in its database. `overrides` apply to
    this session only, for example another port."""
    db = DB(data_dir / "swarm.db")
    try:
        raw = copy.deepcopy(json.loads(db.meta("manifest"))["config"])
        raw.get("run", {}).pop("tasks_file", None)  # its tasks are already in the database
        apply_overrides(raw, overrides or {})
        return prepare(parse(raw, data_dir, data_dir)), db
    except (TypeError, KeyError, ValueError) as e:
        db.close()
        raise ValueError(f"cannot read the config of the run in {data_dir}: {e}") from None


def checkpoints(data_dir: Path) -> list[dict]:
    files = sorted((data_dir / "checkpoints").glob("*/checkpoint.json"))
    return [json.loads(f.read_text()) for f in files]


def fork(src: Path, at: str, name: str, overrides: dict[str, Any] | None = None) -> Path:
    """Create run `name` next to `src` from checkpoint `at` (an id, or "latest"). Returns its data dir."""
    overrides = overrides or {}
    have = checkpoints(src)
    point = next((c for c in reversed(have) if at == "latest" or str(c["id"]) == str(at)), None)
    if not point:
        raise SwarmError(f"no checkpoint {at} in {src}" if have else f"{src} has no checkpoints")
    src = src.resolve()
    dst = src.parent / name
    if not NAME.match(name) or dst.exists():
        raise SwarmError(f"{name!r} is not a usable run name, or a run with that name already exists")
    saved = src / "checkpoints" / f"{point['id']:03d}"
    dst.mkdir()
    made: list[str] = []
    try:
        shutil.copy(saved / "swarm.db", dst / "swarm.db")
        _restore_logs(dst / "swarm.db", src / "swarm.db", point.get("marks", {}))
        shutil.copytree(saved / "notes", dst / "notes")
        db = DB(dst / "swarm.db")
        old = json.loads(db.meta("manifest"))
        raw = copy.deepcopy(old["config"])
        raw.get("run", {}).pop("tasks_file", None)
        apply_overrides(raw, {**overrides, "run.name": name})
        cfg = prepare(parse(raw, dst, dst))
        _rewrite(db, cfg, old, point, src, overrides)
        for agent, sha in point["refs"].items():
            branch = cfg.integration_branch if agent == INTEGRATION else cfg.branch(agent)
            git(cfg.run.repo, "branch", branch, sha)
            made.append(branch)
        ctl = Controller(cfg, db)
        ctl.setup()  # worktrees on the new branches; agents the new config adds are registered here
        _reorganize(ctl, old["config"], raw)
        ctl.release()
        db.close()
    except Exception:
        shutil.rmtree(dst, ignore_errors=True)
        if made:  # leave no half-made fork behind in the repository
            git(cfg.run.repo, "worktree", "prune", check=False)
            git(cfg.run.repo, "branch", "-D", *made, check=False)
        raise
    return dst


def _restore_logs(copy: Path, live: Path, marks: dict[str, int]) -> None:
    """Put the log tables' rows back, as far as the checkpoint saw them, from the run's own database."""
    con = sqlite3.connect(copy)
    try:
        con.execute("ATTACH ? AS live", (str(live),))
        for table, mark in marks.items():
            cols = ", ".join(r[1] for r in con.execute(f"PRAGMA main.table_info({table})"))
            con.execute(
                f"INSERT INTO main.{table}({cols}) SELECT {cols} FROM live.{table} WHERE rowid<=?", (mark,)
            )
        con.commit()
    finally:
        con.close()


def _rewrite(db: DB, cfg: Config, old: dict, point: dict, src: Path, overrides: dict) -> None:
    was, delta = old["config"]["run"]["name"], time.time() - point["ts"]
    theirs = {t["name"]: t["times"] for t in mods.tables(cfg.mods) if t["times"]}
    for table, columns in {**TIMES, **theirs}.items():
        db.x(f"UPDATE {table} SET " + ", ".join(f"{c}={c}+{delta}" for c in columns))
    db.x("UPDATE meta SET value=CAST(value AS REAL)+? WHERE key='started_at' OR key LIKE 'wave:%'", delta)
    db.x("DELETE FROM meta WHERE key IN ('finished_at', 'finish_reason', 'checkpoints')")
    db.x(
        "UPDATE agents SET session_id='', session_turns=0, sess_in=0, sess_out=0, sess_usd=0, sess_cached=0, state='idle'"
    )
    db.x("UPDATE submissions SET branch=replace(branch, ?, ?)", f"swarm/{was}/", f"swarm/{cfg.run.name}/")
    db.set_meta("run_name", cfg.run.name)
    db.set_operator_token(secrets.token_urlsafe(24))
    db.x("UPDATE agents SET token=''")
    db.x("DELETE FROM runs")  # the source run's children and parent are its own (family.py)
    db.x("DELETE FROM meta WHERE key IN ('parent', 'depth', 'spawned_by')")
    db.x("DELETE FROM procs")  # the source run's live processes: the fork's setup must not end them
    db.set_meta("manifest", json.dumps({**old, "config": cfg.effective}))
    origin = {"run": was, "data_dir": str(src), "checkpoint": point["id"], "minute": point["minute"]}
    db.set_meta("forked_from", json.dumps({**origin, "overrides": overrides}))


def _reorganize(ctl: Controller, old: dict, new: dict) -> None:
    """Make the agents match a changed config: retire those beyond a template's new count, and give
    everyone the manager the new reporting lines call for."""

    def shape(raw: dict) -> dict:
        return {a["name"]: (a.get("count", 1), a.get("reports_to", "")) for a in raw.get("agents", [])}

    if shape(old) == shape(new):
        return
    db, cfg = ctl.db, ctl.cfg
    wanted = {spec.name for _, spec in cfg.initial_agents()}
    shrunk = {t for t, (count, _) in shape(new).items() if count < shape(old).get(t, (0, ""))[0]}
    for row in db.q("SELECT name, template FROM agents WHERE hold!='retired'"):
        if row["template"] in shrunk and row["name"] not in wanted:
            db.x("UPDATE agents SET hold='retired' WHERE name=?", row["name"])
            db.x(
                "UPDATE tasks SET status='open', owner='', assigned_by='' WHERE status='claimed' AND owner=?",
                row["name"],
            )
    db.x("UPDATE agents SET boss='' WHERE hold!='retired'")
    rows = db.q("SELECT name, template FROM agents WHERE hold!='retired'")
    for row in sorted(rows, key=lambda r: cfg.level(r["template"]) if r["template"] in cfg.templates else 0):
        boss = ctl.manager_for(cfg.templates[row["template"]]) if row["template"] in cfg.templates else ""
        db.x("UPDATE agents SET boss=? WHERE name=?", boss, row["name"])
        ctl._org_change(row["name"], boss, "fork")
    db.x("UPDATE agents SET also=''")
    ctl.link_dotted([r["name"] for r in rows])
