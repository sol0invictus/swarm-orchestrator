"""What the swarm does on its own while a run is live, about once a second: close decision rounds
and hand out tasks, take unanswered blockers to a manager, remove an agent for a resilience study,
warn that time is running out, report stalled agents, and ask for the merged work to be verified.

Each is a handler of the `tick` event, registered like a mod's and run before them. What a job
remembers between ticks is in `ctl.state`. Each has a setting that switches it off."""

import time

from . import board, mods, protocols


@mods.on("tick")
def coordinate(ctl) -> None:
    protocols.tick(ctl.db, ctl.cfg)
    board.escalate(ctl.db, ctl.cfg.notify.escalate_minutes)


@mods.on("tick")
def deaths(ctl) -> None:
    """`[chaos] death_every_minutes`: retire an agent picked at random, never the last one."""
    every, now = ctl.cfg.chaos.death_every_minutes, time.time()
    if not every or now - ctl.state.setdefault("last_death", now) < every * 60:
        return
    ctl.state["last_death"] = now
    alive = [r["name"] for r in ctl.db.q("SELECT name FROM agents WHERE hold='' ORDER BY name")]
    if len(alive) > 1:
        ctl.retire(ctl.rng.choice(alive), "chaos", "removed by chaos injection")


@mods.on("tick")
def wind_down(ctl) -> None:
    """Shortly before a timed run ends, tell everyone to land what they have."""
    lim, db, now = ctl.cfg.limits, ctl.db, time.time()
    left = lim.max_run_minutes - (now - float(db.meta("started_at"))) / 60
    if lim.max_run_minutes and 0 < left <= lim.warn_minutes and db.meta("time_warned") is None:
        db.set_meta("time_warned", str(now))
        text = ctl.text("time-warning", minutes=f"{left:.0f}")
        if text:
            board.post(db, "swarm", "general", text)


@mods.on("tick")
def stalls(ctl) -> None:
    """Report an agent that holds tasks and has had no turn for `stall_minutes`: to its manager,
    or on the board for the operator. Once per stall; what to do about it is theirs to decide."""
    minutes, now, reported = ctl.cfg.limits.stall_minutes, time.time(), ctl.state.setdefault("stalled", {})
    if not minutes or now - ctl.state.get("stalls_checked", 0) < 15:
        return
    ctl.state["stalls_checked"] = now
    rows = ctl.db.q(
        "SELECT a.name, a.boss, a.created, (SELECT MAX(ended) FROM turns t WHERE t.agent=a.name) AS turn, "
        "(SELECT MAX(claimed) FROM tasks k WHERE k.owner=a.name AND k.status='claimed') AS claimed, "
        "(SELECT group_concat('#' || k.id || ' ' || k.title, '; ') FROM tasks k "
        "WHERE k.owner=a.name AND k.status='claimed') AS tasks "
        "FROM agents a WHERE a.hold='' AND a.state!='running'"
    )
    for r in rows:
        since = max(r["turn"] or r["created"] or now, r["claimed"] or 0)
        if (
            not r["tasks"] or now - since < minutes * 60 or reported.get(r["name"]) == since
            or r["name"] in ctl.procs or r["name"] in ctl.waiting
        ):  # fmt: skip
            continue
        reported[r["name"]] = since
        ctl.incident(r["name"], 0, "stall", r["tasks"])
        text = ctl.text("stall", name=r["name"], tasks=r["tasks"], minutes=f"{(now - since) / 60:.0f}")
        if text and r["boss"]:
            board.tell(ctl.db, r["boss"], text)
        elif text:
            board.post(ctl.db, "swarm", "general", text)


@mods.on("tick")
def ask_verifiers(ctl) -> None:
    """Once every task is done and nothing is in the queue, ask the verifiers to check the merged
    work. Once per state of the integration branch."""
    db, head = ctl.db, ctl.mq.head
    if ctl.cfg.run.stop_when != "verified" or db.meta("verify_asked") == head or ctl.mq.busy:
        return
    if db.val("SELECT COUNT(*) FROM verifications WHERE cmd='' AND sha=?", head):
        return
    tasks = db.one("SELECT COUNT(*) AS n, SUM(status!='done') AS left FROM tasks")
    waiting = db.val("SELECT COUNT(*) FROM submissions WHERE status IN ('in_review', 'queued', 'testing')")
    if not tasks["n"] or tasks["left"] or waiting:
        return
    db.set_meta("verify_asked", head)
    text = ctl.text("verify-request", sha=head[:10])
    for name, spec in ctl.specs.items():
        if spec.can_verify and text and not db.agent(name)["hold"]:
            board.tell(db, name, text)
