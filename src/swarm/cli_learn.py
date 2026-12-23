"""`swarm learn`: what a project's runs taught it, for the operator to see and undo."""

import json
import sys
from contextlib import closing
from pathlib import Path

from . import learn, lessons, tuning


def add(sub) -> None:
    p = sub.add_parser(
        "learn", help="what the project's runs changed: show [config], record <run>, undo <id>, reset"
    )
    p.add_argument("action", nargs="?", default="show", choices=["show", "record", "undo", "reset"])
    p.add_argument("arg", nargs="?", help="a config (show), a finished run (record) or a change's id (undo)")
    p.add_argument("--project", default=".", help="the project folder (default: here)")


def run(a) -> None:
    where = Path(a.project) / ".swarm"
    try:
        if a.action == "show":
            show(Path(a.arg) if a.arg else Path(a.project) / "swarm.toml")
        elif a.action == "record":
            record(a.arg)
        else:
            with closing(learn.store(where, create=False)) as conn, conn:
                forget(conn, a)
    except (lessons.StoreError, OSError) as e:
        sys.exit(f"swarm: {e}")


def record(target: str | None) -> None:
    from .cliutil import open_run

    if not target:
        sys.exit("swarm: learn record needs a run")
    db, data_dir = open_run(target)
    settings = json.loads(db.meta("manifest") or "{}").get("config", {}).get("learn", {})
    got = learn.record(data_dir.parent, db, tuning.Learn(**settings))
    if not got:
        sys.exit("swarm: only a finished run that is not a fork or another run's child can be recorded")
    print(f"recorded {db.meta('run_name')}: {line(got)}")


def forget(conn, a) -> None:
    if a.action == "reset":
        conn.execute("DELETE FROM outcomes")
        conn.execute("DELETE FROM changes")
        print("forgotten: every outcome and change. Lessons and facts are kept.")
        return
    if not (a.arg or "").isdigit():
        sys.exit("swarm: learn undo needs a change's id (a number from `swarm learn`)")
    n = conn.execute(
        "UPDATE changes SET state='reverted', note='undone by the operator' WHERE id=?", (int(a.arg),)
    ).rowcount
    print(f"undone: new runs start without change {a.arg}" if n else f"no change {a.arg}")


def line(r: dict) -> str:
    s, work = r["signals"], max(r["work"], 1)
    score = "" if r["score"] is None else f", score {r['score']:.2f}"
    return (
        f"{'reached its goal' if r['ok'] else 'did NOT reach its goal'}, {sum(r['team'].values())} agents, "
        f"{r['work']} tasks, {r['turns']} turns; per task {r['minutes'] / work:.2f} min, "
        f"{r['tokens'] / work:,.0f} tokens, ${r['usd'] / work:.4f}{score}; idle agents {sum(s['idle'].values())}, "
        f"courtesy posts {s['courtesies']}, refused commands {s['refused']}"
    )


def show(config: Path) -> None:
    from .config import read

    cfg = read(config)
    with closing(learn.store(cfg.project_dir, create=False)) as conn:
        runs, known = learn.outcomes(conn), learn.changes(conn)
        _, new, told = learn.plan(cfg, conn)
    print(f"mode: {cfg.learn.mode}" + ("" if learn.on(cfg) else " (nothing is learned)"))
    print("runs:" if runs else "runs: none recorded yet")
    for r in runs[-10:]:
        print(f"  {r['run'].partition('@')[0]}: {line(r)}")
    if known:
        print("changes:")
    for c in known:
        print(f"  {c['id']}. {learn.describe(c)}" + (f" [{c['note']}]" if c["note"] else ""))
    if new:
        print(f"next, on trial: {learn.describe(new)}")
        if cfg.learn.mode != "apply":
            print('  [learn] mode = "apply" lets the next run try it')
    if told:
        print("agents of the next run are told:" if cfg.learn.mode == "apply" else "agents could be told:")
    for t in told:
        print(f"  - {t}")
