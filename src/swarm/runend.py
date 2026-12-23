"""How a run with a goal (`stop_when = "tasks_done"` or `"verified"`) ends: one decision, with a reason.

It does not end while an open task could still be taken by an agent with budget (that agent is woken
instead), or while agents are only held by failures that may clear. When it ends without the goal,
the reason names the cause and goes to the operator as a blocker."""

import time
from collections import defaultdict

from . import board, mods

WAKES = 3  # how often one agent is woken for work it has not taken up, before the tasks count as stuck
GOALS = ("tasks_done", "verified", "quiescent")


def held_by_failure(ctl) -> bool:
    """Agents are waiting out something that may clear: an expired login, a rate limit or outage, a retry."""
    now = time.time()
    able = {r["name"] for r in ctl.db.q("SELECT name FROM agents WHERE hold='' AND state!='exhausted'")}
    return ctl.failure_paused_now() or any(t > now for t in ctl.not_before.values()) or bool(ctl.retry & able)


def decide(ctl, goal: str) -> str:
    """The run's finish reason, or "" while it should go on. Asked once a second."""
    idle = ctl.idle_seconds()
    if idle is None:
        return ""
    db, quiet = ctl.db, ctl.cfg.run.quiet_seconds
    total, left = db.val("SELECT COUNT(*) FROM tasks"), db.q("SELECT * FROM tasks WHERE status!='done'")
    if total and not left and (goal != "verified" or ctl.verified()):
        return goal
    if held_by_failure(ctl) or idle < quiet:
        return ""
    if not total:
        return "unverified" if goal == "verified" else "quiescent"
    if not left:
        return "unverified"
    if close_finished(ctl, left) or wake(ctl, left):
        return ""
    return cause(ctl, left)


def close_finished(ctl, left: list[dict]) -> bool:
    """Close a task whose work is finished (its subtasks are done, or a merged submission names it)
    when its owner is gone, so a parent task nobody can close does not hold the run open."""
    able = {r["name"] for r in ctl.db.q("SELECT name FROM agents WHERE hold='' AND state!='exhausted'")}
    mine = [t for t in left if t["owner"] not in able and board.finished_unowned(ctl.db, t["id"])]
    for t in mine:
        board.close_task(ctl.db, t["id"], "swarm", "closed by the swarm: its work is finished")
    return bool(mine)


def wake(ctl, left: list[dict]) -> bool:
    """Give each idle agent that could take an open task another offer of it, a few times per set of
    open tasks: when a task is claimed, closed or added, the counts start again. True if any."""
    open_ids = frozenset(t["id"] for t in left)
    if ctl.state.get("run_end_open") != open_ids:
        ctl.state["run_end_open"], ctl.state["run_end_wakes"] = open_ids, defaultdict(int)
    count = ctl.state["run_end_wakes"]
    names = [n for n in ctl.idle_with_work() if count[n] < WAKES]
    for n in names:
        count[n] += 1
        ctl.offered.pop(n, None)
    ctl.quiet_since = None
    return bool(names)


def cause(ctl, left: list[dict]) -> str:
    spent = ctl.db.q("SELECT note FROM agents WHERE state='exhausted' AND hold!='retired'")
    able = ctl.db.val("SELECT COUNT(*) FROM agents WHERE hold='' AND state!='exhausted'")
    if spent and not able:
        return "out of time" if any("time" in r["note"] for r in spent) else "out of budget"
    ids = ", ".join(str(t["id"]) for t in left[:10]) + (", ..." if len(left) > 10 else "")
    return f"stuck: tasks {ids} have no one who can close them"


def announce(ctl, reason: str) -> None:
    """A run that finished without its goal tells the operator why."""
    if reason not in GOALS:
        board.post(
            ctl.db, "swarm", "general", f"@human the run finished without its goal: {reason}", kind="blocker"
        )


for goal in ("tasks_done", "verified"):
    mods.stop_when(goal)(lambda ctl, goal=goal: decide(ctl, goal))
