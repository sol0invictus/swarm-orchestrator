"""What the swarm is still waiting on, and how a run with a goal (`stop_when = "tasks_done"` or
`"verified"`) ends: one decision, with a reason.

`pending` is the one answer to "is the swarm still busy": each Blocker names who it waits on. The
swarm is quiet when only a reviewer, the operator or a held agent could move it. A goal run then does
not end while work waits on the operator (unless every agent is spent) or on agents held by failures that may clear, nor while an
open task could still be taken by an agent with budget (that agent is offered it again instead). When
it ends without the goal, the reason names the cause and goes to the operator as a blocker."""

from collections import defaultdict
from dataclasses import dataclass, field

from . import board, family, mods, protocols
from .mergeq import PENDING

WAKES = 3  # how often one agent is offered work it has not taken up, before the tasks count as stuck
GOALS = ("tasks_done", "verified", "quiescent")


@dataclass(frozen=True)
class Blocker:
    """Something the run waits on. kind: turn | message | retry | vote | merge | run | mod (the swarm is
    busy with it) or review | operator | failure (nothing moves until someone acts)."""

    kind: str
    who: str  # an agent's name (or several, comma separated), "agents", "operator" or "merge queue"
    what: str


WAITING = ("review", "operator", "failure")  # the swarm is quiet while only these are left


def pending(ctl) -> list[Blocker]:
    db, out = ctl.db, []
    for name, rt in list(ctl.runtime.items()):  # a request thread may ask while agents are added
        if rt.busy:
            doing = "is running a turn" if rt.proc else "is about to run a turn"
            out.append(Blocker("turn", name, f"{name} {doing}"))
    if ctl.mq.busy:
        out.append(Blocker("merge", "merge queue", "a merge is in progress"))
    if ctl.mq.evaluating:
        out.append(Blocker("merge", "merge queue", "the eval is scoring the merged work"))
    out += [
        Blocker("run", name, f"run {name}, started from this one, is working") for name in family.working(ctl)
    ]
    if protocols.pending(db):
        out.append(Blocker("vote", "agents", "a decision or a task auction is open"))
    if any(fn(ctl) for fn in mods.busy.each(ctl.cfg.mods, ctl.mod_failed)):
        out.append(Blocker("mod", "agents", "a mod says the run is busy"))
    for r in db.q(f"SELECT name FROM agents WHERE {board.ABLE} AND retry=1"):
        out.append(
            Blocker("retry", r["name"], f"{r['name']} will try again after a turn that did not end well")
        )
    for r in db.q(
        f"SELECT DISTINCT i.agent FROM inbox i JOIN agents a ON a.name=i.agent WHERE i.rank<3 AND a.{board.ABLE}"
    ):
        out.append(Blocker("message", r["agent"], f"{r['agent']} has messages to read"))
    able = {r["name"] for r in db.q(f"SELECT name FROM agents WHERE {board.ABLE}")}
    marks = ",".join("?" * len(PENDING))
    for s in db.q(
        f"SELECT id, status, reviewers FROM submissions WHERE status IN ({marks}) ORDER BY id", *PENDING
    ):
        sub = f"submission #{s['id']}"
        if s["status"] in ("queued", "testing"):
            out.append(Blocker("merge", "merge queue", f"{sub} is in the merge queue"))
            continue
        done = {r["reviewer"] for r in db.q("SELECT reviewer FROM reviews WHERE sub=?", s["id"])}
        asked = sorted((set(s["reviewers"].strip(",").split(",")) - {""} - done) & able)
        if s["status"] == "in_review" and asked:
            out.append(
                Blocker("review", ",".join(asked), f"{sub} waits for a review from {', '.join(asked)}")
            )
        else:
            out.append(
                Blocker("operator", "operator", f"{sub} waits for the operator to approve or review it")
            )
    for r in db.q(
        "SELECT name, note FROM agents WHERE hold='paused' AND held_by IN ('failure', 'login') "
        "AND state!='exhausted'"
    ):
        out.append(Blocker("failure", r["name"], f"{r['name']} is paused: {r['note']}"))
    return out


@dataclass(frozen=True)
class Verdict:
    """What the run-end rule decided: end with a reason, close finished tasks, or offer tasks again;
    all empty while the run goes on."""

    end: str = ""
    close: list[dict] = field(default_factory=list)
    wake: list[str] = field(default_factory=list)


def decide(ctl, goal: str) -> Verdict:
    """The run's next step towards its end. Changes nothing; `finish_when` carries it out."""
    idle = ctl.idle_seconds()
    if idle is None:
        return Verdict()
    db, quiet = ctl.db, ctl.cfg.run.quiet_seconds
    total, left = db.val("SELECT COUNT(*) FROM tasks"), db.q("SELECT * FROM tasks WHERE status!='done'")
    if total and not left and (goal != "verified" or ctl.verified()):
        return Verdict(goal)
    blockers = pending(ctl)
    held = any(b.kind in ("operator", "failure") for b in blockers) and not stranded(db)
    if held or idle < quiet:
        return Verdict()  # waiting: for the operator, or for agents held by something that may clear
    if not total:
        return Verdict("unverified" if goal == "verified" else "quiescent")
    if not left:
        return Verdict("unverified")
    able = {r["name"] for r in db.q(f"SELECT name FROM agents WHERE {board.ABLE}")}
    if close := [t for t in left if t["owner"] not in able and board.finished_unowned(db, t["id"])]:
        return Verdict(close=close)
    count = offers(ctl, left)
    if wake := [n for n in ctl.idle_with_work() if count[n] < WAKES]:
        return Verdict(wake=wake)
    declined = [n for n, c in sorted(count.items()) if c >= WAKES and n in able]
    return Verdict(cause(ctl, left, blockers, declined))


def stranded(db) -> bool:
    """Every agent is out of budget or time, and no submission is the operator's to approve: a review
    that still waits will not come, so the run ends and says so instead of waiting for ever."""
    return not db.val(
        "SELECT COUNT(*) FROM agents WHERE state!='exhausted' AND hold!='retired'"
    ) and not db.val("SELECT COUNT(*) FROM submissions WHERE status='awaiting_approval'")


def offers(ctl, left: list[dict]) -> defaultdict:
    """How often each agent was offered the open tasks as they are now; when they change, it starts again."""
    if ctl.state.get("run_end_open") != frozenset(t["id"] for t in left):
        return defaultdict(int)
    return ctl.state["run_end_wakes"]


def finish_when(ctl, goal: str) -> str:
    """The stop rule of a goal run: decide, then do what was decided. Asked once a second."""
    v = decide(ctl, goal)
    for t in v.close:  # its work is finished and its owner is gone: nobody else would close it
        board.close_task(ctl.db, t["id"], "swarm", "closed by the swarm: its work is finished")
    if v.wake:
        left = ctl.db.q("SELECT id FROM tasks WHERE status!='done'")
        count = offers(ctl, left)
        ctl.state["run_end_open"], ctl.state["run_end_wakes"] = frozenset(t["id"] for t in left), count
        for n in v.wake:
            count[n] += 1
            ctl.runtime[n].offered = frozenset()  # its next look at the open tasks is an offer again
        ctl.quiet_since = None
    return v.end


def cause(ctl, left: list[dict], blockers: list[Blocker], declined: list[str]) -> str:
    spent = ctl.db.q("SELECT note FROM agents WHERE state='exhausted' AND hold!='retired'")
    able = ctl.db.val(f"SELECT COUNT(*) FROM agents WHERE {board.ABLE}")
    if spent and not able:
        return "out of time" if any("time" in r["note"] for r in spent) else "out of budget"
    ids = ", ".join(str(t["id"]) for t in left[:10]) + (", ..." if len(left) > 10 else "")
    if declined:
        return f"stuck: {', '.join(declined)} did not take tasks {ids}, offered {WAKES} times"
    if reviews := [b.what for b in blockers if b.kind == "review"]:
        return f"stuck: tasks {ids} are open and {reviews[0]}"
    return f"stuck: tasks {ids} have no one who can close them"


def announce(ctl, reason: str) -> None:
    """A run that finished without its goal tells the operator why."""
    if reason not in GOALS:
        board.post(
            ctl.db, "swarm", "general", f"@human the run finished without its goal: {reason}", kind="blocker"
        )


for goal in ("tasks_done", "verified"):
    mods.stop_when(goal)(lambda ctl, goal=goal: finish_when(ctl, goal))
