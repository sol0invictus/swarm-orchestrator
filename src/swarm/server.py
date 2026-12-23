"""HTTP API for agents (board, tasks, submit, review) and the operator (dashboard and controls)."""

import asyncio
import time
from contextlib import asynccontextmanager
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace

from fastapi import Body, Depends, FastAPI, HTTPException
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse

from . import (
    auth,
    board,
    change,
    closing,
    console,
    family,
    gitview,
    guard,
    lessons,
    live,
    memory,
    metrics,
    mods,
    org,
    protocols,
    sandbox,
    upkeep,
)
from .auth import Principal
from .config import Config
from .controller import Controller
from .db import DB
from .errors import SwarmError

UI = Path(__file__).with_name("ui.html")


def create_app(cfg: Config, db: DB, ctl: Controller) -> FastAPI:
    @asynccontextmanager
    async def lifespan(_: FastAPI):
        note_version()
        await ctl.start()
        yield
        await ctl.stop()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None)
    # Handlers that only touch SQLite and git are plain `def`: FastAPI runs those in a thread pool,
    # so a slow git call never stalls the agents' event loop. Handlers that start or stop asyncio
    # work (scale, control, reopen) stay `async`.
    mq = ctl.mq
    links = live.Links()

    def note_version() -> None:
        """Record which code runs this run, and say so on the board when a resume changed it."""
        now, was = live.code_version(), db.meta("code_version")
        db.set_meta("code_version", now)
        if was and was != now:
            board.post(
                db,
                "swarm",
                "general",
                f"The orchestrator resumed on different code: {was} -> {now}.",
                kind="finding",
            )

    @app.exception_handler(ValueError)  # BoardError and SwarmError are messages meant for the caller
    async def bad_request(_, exc: ValueError):
        return JSONResponse({"detail": str(exc)}, status_code=400)

    g = auth.guards(db, cfg)
    anyone, operator, on_board = Depends(g.anyone), Depends(g.operator), Depends(g.board)

    def said(me: Principal, text) -> str:
        """Text as it is stored: an agent's with every secret masked."""
        return str(text) if me.operator else ctl.mask(str(text))

    def limits(me: Principal) -> tuple[set[str] | None, set[str] | None]:
        """(agents `me` may address, channels `me` may post in); None means no limit."""
        if me.operator or cfg.org.comms == "open":
            return None, None
        t = org.tree(db)
        return org.reach(t, me.name, cfg.org.comms), org.channels(t, me.name, cfg.org.comms)

    def readable(me: Principal, channel: str) -> bool:
        if not board.can_access(me.name, channel):
            return False
        allowed = limits(me)[1]
        return allowed is None or channel.startswith("dm:") or channel in allowed | {"merges", "reviews"}

    @app.get("/", response_class=HTMLResponse)
    async def ui():
        return UI.read_text()

    # ---- board -------------------------------------------------------------------------

    @app.get("/api/messages")
    def messages(channel: str, after: int | None = None, limit: int = 30, me: Principal = on_board):
        if not readable(me, channel):
            raise HTTPException(403, "that channel is not open to you in this run")
        limit = max(1, min(limit, 500))
        if after is not None:
            rows = db.q(
                "SELECT * FROM messages WHERE channel=? AND id>? ORDER BY id LIMIT ?", channel, after, limit
            )
        else:
            rows = db.q("SELECT * FROM messages WHERE channel=? ORDER BY id DESC LIMIT ?", channel, limit)[
                ::-1
            ]
        return board.flagged(db, rows)

    def say(me: Principal, channel: str, text: str, thread: int | None = None, kind: str = "") -> dict:
        cap = 0 if me.operator else cfg.limits.max_post_chars
        did = ctl.may("post", me.name, channel=channel, body=said(me, text), kind=kind, thread=thread)
        reach, allowed = limits(me)
        return {
            "id": board.post(
                db, me.name, did["channel"], did["body"], did["thread"], cap, reach, did["kind"], allowed
            )
        }

    def message(msg: int, me: Principal) -> dict:
        m = db.one("SELECT * FROM messages WHERE id=?", msg)
        if not m or not readable(me, m["channel"]):
            raise board.BoardError(f"no message {msg} that you can read")
        return m

    @app.post("/api/messages")
    def post(body: dict = Body(...), me: Principal = on_board):
        return say(me, body["channel"], body["body"], body.get("thread"), body.get("kind", ""))

    @app.post("/api/dm")
    def dm(body: dict = Body(...), me: Principal = on_board):
        if body["to"] == me.name:
            raise board.BoardError(f"no such recipient {body['to']!r}")
        return say(me, board.dm_channel(me.name, body["to"]), body["body"], None, body.get("kind", ""))

    @app.post("/api/messages/{msg}/reply")
    def reply(msg: int, body: dict = Body(...), me: Principal = on_board):
        return say(me, message(msg, me)["channel"], body["body"], msg)

    @app.post("/api/messages/{msg}/resolve")
    def resolve(msg: int, me: Principal = on_board):
        board.resolve(db, me.name, message(msg, me)["id"])
        return {"ok": True}

    @app.post("/api/messages/{msg}/respond")
    def respond(msg: int, body: dict = Body(...), me: Principal = on_board):
        """Accept or decline a proposal."""
        why = said(me, body.get("why") or "")
        return {"result": board.respond(db, me.name, msg, bool(body.get("accept")), why)}

    @app.post("/api/messages/{msg}/pin")
    def pin(msg: int, body: dict = Body({}), me: Principal = on_board):
        message(msg, me)
        if body.get("pinned", True):
            board.pin(db, me.name, msg, cfg.limits.max_pins)
        else:
            board.unpin(db, msg)
        return {"ok": True}

    @app.get("/api/pins")
    def pins(channel: str = "", me: Principal = on_board):
        every = [r["channel"] for r in db.q("SELECT DISTINCT channel FROM messages WHERE pinned IS NOT NULL")]
        return board.flagged(
            db, board.pins(db, [c for c in ([channel] if channel else every) if readable(me, c)])
        )

    @app.get("/api/asks")
    def asks(me: Principal = on_board):
        """Open questions and blockers: all of them for the operator, an agent's own otherwise."""
        if me.operator:
            return {
                "waiting_on_you": board.flagged(db, board.asks(db, of="human")),
                "open": board.flagged(db, board.asks(db)),
            }
        return {
            "waiting_on_you": board.flagged(db, board.asks(db, of=me.name)),
            "asked_by_you": board.flagged(db, board.asks(db, by=me.name)),
        }

    @app.get("/api/search")
    def search(q: str, me: Principal = on_board):
        rows = db.q("SELECT * FROM messages WHERE body LIKE ? ORDER BY id DESC LIMIT 200", f"%{q}%")
        return board.flagged(db, [m for m in rows if readable(me, m["channel"])][:20])

    @app.get("/api/recall")
    def recall(q: str, me: Principal = on_board):
        return memory.recall(
            db, q, lambda channel: readable(me, channel), cfg.session.recall, embed=cfg.session.embed_command
        )

    @app.post("/api/lessons")
    def remember(body: dict = Body(...), me: Principal = on_board):
        cap = 0 if me.operator else cfg.limits.max_post_chars
        text = said(me, body.get("text") or "")
        if cap and len(text) > cap:
            raise memory.RecallError(f"a lesson is at most {cap} chars; this one is {len(text)}")
        lesson, new = lessons.remember(cfg, db, me.name, text, said(me, body.get("about") or ""))
        return {"id": lesson, "new": new}

    @app.get("/api/digest", response_class=PlainTextResponse)
    def digest(me: Principal = on_board):
        allowed = limits(me)[1]
        channels = None if allowed is None else sorted(allowed | {"merges", "reviews"})
        return board.digest(db, channels, cfg.notify.working_minutes) or "(nothing on the board yet)"

    @app.get("/api/facts")
    def facts(_: Principal = on_board):
        return board.facts(db)

    @app.post("/api/facts")
    def set_fact(body: dict = Body(...), me: Principal = on_board):
        cap, text = 0 if me.operator else cfg.limits.max_post_chars, said(me, body.get("body") or "")
        board.set_fact(db, me.name, body["key"], text, cfg.limits.max_facts, cap)
        lessons.keep_fact(cfg, me.name, body["key"], text)
        return {"ok": True}

    @app.get("/api/records")
    def records(me: Principal = anyone):
        """Every agent's track record, open to the agents: what a manager goes by when it hires,
        retires or hands out work. How reviewers did on planted changes is the operator's alone: the
        agents are not to know about plants."""
        hidden = set() if me.operator else {"plants_caught", "bad_approvals"}
        return [
            {**{k: v for k, v in r.items() if k not in hidden}, "score": metrics.score(r)}
            for r in metrics.records(db)
        ]

    @app.get("/api/overlaps")
    def overlap_list(_: Principal = anyone):
        return upkeep.overlaps(ctl)

    @app.get("/api/agents")
    def agents(_: Principal = anyone):
        return db.q(
            "SELECT name, lane, harness, boss, also, CASE WHEN hold!='' THEN hold ELSE state END AS status FROM agents WHERE hold!='retired' ORDER BY name"
        )

    # ---- tasks -------------------------------------------------------------------------

    @app.get("/api/tasks")
    def tasks(_: Principal = anyone):
        return db.q("SELECT * FROM tasks ORDER BY id")

    @app.post("/api/tasks")
    def add_task(body: dict = Body(...), me: Principal = anyone):
        if not me.operator and not (
            ctl.specs[me.name].can_create_tasks or org.reports(org.tree(db), me.name)
        ):
            raise SwarmError("you are not allowed to create tasks")
        title, text = said(me, body["title"]), said(me, body.get("body", ""))
        did = ctl.may("task_add", me.name, title=title, body=text, lane=body.get("lane", ""))
        body = {**body, **did}
        deps = [int(d) for d in body.get("deps", [])]
        with change.atomic(db):
            known = {r["id"] for r in db.q("SELECT id FROM tasks")}
            if set(deps) - known or (body.get("parent") and body["parent"] not in known):
                raise SwarmError("deps and parent must be existing task ids")
            tid = db.x(
                "INSERT INTO tasks(title, body, lane, parent, deps, created_by, created) VALUES(?,?,?,?,?,?,?)",
                body["title"], body["body"], body["lane"], body.get("parent"),
                ",".join(map(str, deps)), me.name, time.time(),
            )[0]  # fmt: skip
            change.later(db, "task_added", task=db.one("SELECT * FROM tasks WHERE id=?", tid))
        return {"id": tid}

    def task(task_id: int) -> dict:
        if not (t := db.one("SELECT * FROM tasks WHERE id=?", task_id)):
            raise SwarmError(f"no task {task_id}")
        return t

    @app.post("/api/tasks/{task_id}/claim")
    def claim(task_id: int, me: Principal = anyone):
        t = task(task_id)
        if not me.operator:
            if protocols.gating(db):
                raise SwarmError(
                    f"decision #{protocols.gating(db)[0]} must be settled before any task is taken: vote first"
                )
            if why := mods.claim.get(cfg.org.claim).refuse(cfg, db, me.name, t):
                raise SwarmError(why)
        ctl.may("claim", me.name, task=t)
        cap = 0 if me.operator else cfg.limits.max_claimed_tasks
        board.transition(db, task_id, "claim", me.name, cap=cap)
        return {"ok": True, "lessons": lessons.claim_note(cfg, db, task_id)}

    @app.post("/api/tasks/{task_id}/assign")
    def assign(task_id: int, body: dict = Body(...), me: Principal = anyone):
        """A manager hands a task to someone. `[org] assign` says how far down they may reach."""
        to, t, tr = body["to"], task(task_id), org.tree(db)
        if not me.operator:
            pool = mods.assign.get(cfg.org.assign)(tr, me.name) | org.dotted_assign(
                tr, me.name, t["lane"], db.agent(me.name)["lane"]
            )
            if to not in pool:
                raise SwarmError(f"you can assign tasks to: {', '.join(sorted(pool)) or 'nobody'}")
        elif to not in tr:
            raise SwarmError(f"no agent {to}")
        to = ctl.may("assign", me.name, task=t, to=to)["to"]
        cap = 0 if me.operator else cfg.limits.max_claimed_tasks
        with change.atomic(db):
            t = board.transition(db, task_id, "assign", me.name, to=to, cap=cap)
            board.tell(
                db, to,
                f"{me.name} assigned you task #{task_id}: {t['title']}" + (f"\n{t['body']}" if t["body"] else ""),
            )  # fmt: skip
        return {"ok": True}

    @app.post("/api/tasks/{task_id}/release")
    def release(task_id: int, me: Principal = anyone):
        """The owner gives its task back, open for anyone again. Whoever assigned it is told."""
        with change.atomic(db):
            was = task(task_id)
            board.transition(db, task_id, "release", me.name)
            for who in {was["assigned_by"], was["owner"]} - {me.name}:
                if db.agent(who):
                    board.tell(
                        db, who, f"{me.name} gave task #{task_id} ({was['title']}) back: it is open again."
                    )
        return {"ok": True}

    @app.post("/api/tasks/{task_id}/done")
    def done(task_id: int, body: dict = Body(default={}), me: Principal = anyone):
        """Close a task, with a result. Whoever assigned or created it is told, and so is the owner
        of its parent task once every subtask is done: that is how work reports up a hierarchy."""
        result = said(me, str(body.get("result") or "").strip()[:4000])
        task = db.one("SELECT * FROM tasks WHERE id=?", task_id)
        if not task:
            raise SwarmError(f"no task {task_id}")
        if task["status"] == "done" and (me.operator or me.name == task["owner"]):
            return {"ok": True, "already": True}  # a retry: closing twice is closing once
        result = ctl.may("done", me.name, task=task, result=result)["result"]
        if not me.operator and (
            why := mq.holds_task(task_id) or (closing.unmerged(mq, task) if task["owner"] == me.name else "")
        ):
            raise SwarmError(why)
        if not board.close_task(db, task_id, me.name, result):
            raise SwarmError(
                f"task {task_id} is not yours to close (only its owner, whoever assigned it or the operator; "
                "anyone may close an unowned task once all its subtasks are done or a merged submission names it)"
            )
        return {"ok": True}

    # ---- decisions and auctions --------------------------------------------------------

    @app.post("/api/tasks/{task_id}/bid")
    def bid(task_id: int, body: dict = Body(...), me: Principal = anyone):
        turns = ctl.may(
            "bid", me.name, task=db.one("SELECT * FROM tasks WHERE id=?", task_id), turns=int(body["turns"])
        )["turns"]
        protocols.bid(db, cfg, me.name, task_id, int(turns), said(me, body.get("why") or ""))
        return {"ok": True}

    @app.get("/api/decisions")
    def decisions(_: Principal = anyone):
        return protocols.view(db)

    @app.post("/api/decisions")
    def propose(body: dict = Body(...), me: Principal = anyone):
        if not me.operator and not cfg.decide.propose:
            raise SwarmError("agents cannot open decisions in this run")
        question, options = said(me, body["question"]), [said(me, o) for o in body["options"]]
        did = ctl.may("propose", me.name, question=question, options=options)
        new = protocols.open_decision(
            db, cfg, me.name, did["question"], did["options"],
            body.get("rule", ""), int(body.get("rounds") or 0), bool(body.get("gate")) and me.operator,
            bool(body.get("open")),
        )  # fmt: skip
        return {"id": new}

    @app.post("/api/decisions/{decision}/vote")
    def cast(decision: int, body: dict = Body(...), me: Principal = anyone):
        choice = ctl.may("vote", me.name, decision=decision, choice=int(body.get("choice") or 0))["choice"]
        why, add = said(me, body.get("why") or ""), said(me, body.get("add") or "")
        return {"status": protocols.vote(db, cfg, me.name, decision, int(choice), why, add)}

    # ---- organisation ------------------------------------------------------------------

    @app.post("/api/org/boss")
    def report_to(body: dict = Body(...), me: Principal = anyone):
        """An agent picks its own manager (if the run allows it); the operator can move anyone."""
        if not me.operator and not cfg.org.self_organize:
            raise SwarmError("the organisation is fixed in this run")
        boss = body.get("boss") or ""
        boss = ctl.may("report_to", me.name, boss="" if boss == "none" else boss)["boss"]
        ctl.set_boss(body["agent"] if me.operator else me.name, boss, me.name)
        return {"ok": True}

    @app.post("/api/hire")
    async def hire(body: dict = Body(...), me: Principal = anyone):
        did = ctl.may("hire", me.name, template=body["template"], count=int(body.get("count", 1)))
        return ctl.hire(me.name, did["template"], int(did["count"]))

    @app.get("/api/runs")
    def runs(_: Principal = anyone):
        """This run's family: its parent, its children and its siblings (family.py)."""
        return [{**asdict(k), "dir": str(k.dir)} for k in family.kin(db)]

    @app.post("/api/runs")
    async def spawn(body: dict = Body(...), me: Principal = anyone):
        """Start a child run: a team of this run's templates with its own goal, tasks and budget."""
        tasks = [said(me, t) for t in body.get("tasks") or []]
        agents = {str(k): int(v) for k, v in (body.get("agents") or {}).items()}
        budget = float(body.get("minutes") or 0), float(body.get("usd") or 0)
        where = await asyncio.to_thread(
            family.spawn,
            ctl,
            me.name,
            str(body["name"]),
            said(me, body.get("goal") or ""),
            tasks,
            agents,
            *budget,
        )
        await family.start(ctl, where.name)
        return {"name": where.name, "branch": f"swarm/{where.name}/main"}

    @app.post("/api/runs/{name}/tell")
    def tell_run(name: str, body: dict = Body(...), me: Principal = anyone):
        text = said(me, body.get("text") or "").strip()[: cfg.limits.max_post_chars or None]
        if not text:
            raise SwarmError("say what to tell it")
        family.tell(db, me.name, name, text)
        return {"ok": True}

    @app.post("/api/fire")
    def fire(body: dict = Body(...), me: Principal = anyone):
        did = ctl.may("fire", me.name, agent=body["agent"], why=said(me, body.get("why") or ""))
        return ctl.fire(me.name, did["agent"], did["why"])

    @app.get("/api/org")
    def organisation(_: Principal = operator):
        """The organisation and how it is used: who talks to whom, in which direction, and who hands work to whom."""
        t = org.tree(db)
        pairs: dict[tuple, int] = {}
        ways = dict.fromkeys(("up", "down", "lateral", "cross"), 0)
        for link in org.links(db):
            if link["kind"] == "message" and link["src"] in t and link["dst"] in t:
                key = (link["src"], link["dst"])
                pairs[key] = pairs.get(key, 0) + 1
                ways[org.direction(t, link["src"], link["dst"])] += 1
        return {
            "settings": asdict(cfg.org),
            "depth": org.depth(t),
            "dotted": [{"agent": a, "manager": m} for a, ms in t.also.items() for m in sorted(ms)],
            "talk": [{"src": a, "dst": b, "n": n} for (a, b), n in pairs.items()],
            "directions": ways,
            "handed": db.q(
                "SELECT assigned_by AS src, owner AS dst, COUNT(*) AS n, SUM(status='done') AS done "
                "FROM tasks WHERE assigned_by!='' GROUP BY assigned_by, owner"
            ),
            "work": db.q(
                "SELECT a.name, (SELECT COUNT(*) FROM tasks t WHERE t.owner=a.name AND t.status='done') AS tasks_done, "
                "(SELECT COUNT(*) FROM tasks t WHERE t.owner=a.name AND t.status='claimed') AS tasks_open, "
                "(SELECT COUNT(*) FROM tasks t WHERE t.created_by=a.name) AS tasks_created, "
                "(SELECT COUNT(*) FROM submissions s WHERE s.agent=a.name AND s.status='merged') AS merged "
                "FROM agents a WHERE a.hold!='retired'"
            ),
            "changes": db.q("SELECT * FROM org_changes WHERE by!='config' ORDER BY id DESC LIMIT 100"),
            "decide": asdict(cfg.decide),
            "decisions": protocols.view(db),
            "auctions": db.q(
                "SELECT t.id, t.title, t.status, t.owner, t.assigned_by, "
                "(SELECT json_group_array(json_object('agent', b.agent, 'turns', b.turns, 'why', b.why)) "
                "FROM bids b WHERE b.task=t.id) AS bids "
                "FROM tasks t WHERE EXISTS (SELECT 1 FROM bids b WHERE b.task=t.id) ORDER BY t.id"
            ),
        }

    # ---- merge queue -------------------------------------------------------------------

    @app.post("/api/submit")
    def submit(body: dict = Body(...), me: Principal = Depends(g.agent)):
        title = ctl.may("submit", me.name, title=said(me, body.get("title", "")))["title"]
        if sandbox.on(cfg):
            gitview.collect(cfg, me.name)  # the agent's commits are in its own repository until now
        got = mq.submit(me.name, title, int(body.get("task") or 0), str(body.get("ref") or ""))
        return {**got, "lessons": lessons.submit_note(cfg, db, got["id"])}

    @app.post("/api/submissions/{sub_id}/withdraw")
    def withdraw(sub_id: int, me: Principal = anyone):
        mq.withdraw(me.name, sub_id)
        return {"result": "withdrawn"}

    @app.get("/api/submissions")
    def submissions(status: str = "", agent: str = "", me: Principal = anyone):
        cols = "id, agent, title, status, reason, detail, task"
        rows = db.q(f"SELECT {cols}, plant FROM submissions ORDER BY id DESC LIMIT 200")[::-1]
        rows = [
            r
            for r in rows
            if status in ("", r["status"])
            and (not agent or (r["agent"] == agent and not r["plant"]))
            and (me.operator or r["status"] != "plant")  # a finished plant must not give itself away
        ]
        for r in rows:
            r["reviews"] = db.q("SELECT reviewer, verdict FROM reviews WHERE sub=? ORDER BY id", r["id"])
        return rows[-30:]

    @app.get("/api/submissions/{sub_id}")
    def submission(sub_id: int, me: Principal = anyone):
        row = db.one("SELECT * FROM submissions WHERE id=?", sub_id)
        if not row or (row["status"] == "plant" and not me.operator):
            raise SwarmError(f"no submission {sub_id}")
        row["reviews"] = db.q(
            "SELECT reviewer, verdict, comment FROM reviews WHERE sub=? ORDER BY id", sub_id
        )
        return row

    @app.get("/api/submissions/{sub_id}/diff", response_class=PlainTextResponse)
    def diff(sub_id: int, _: Principal = anyone):
        return "\n".join(x for x in (mq.diff(sub_id), lessons.review_note(cfg, db, sub_id)) if x)

    @app.post("/api/submissions/{sub_id}/{action}")
    def review(sub_id: int, action: str, body: dict = Body(default={}), me: Principal = anyone):
        if action not in ("approve", "reject"):
            raise HTTPException(404)
        if me.operator:
            mq.operator_review(sub_id, action == "approve", body.get("reason", ""))
            return {"result": action}
        sub = db.one("SELECT * FROM submissions WHERE id=?", sub_id)
        did = ctl.may(
            "review",
            me.name,
            submission=sub,
            approve=action == "approve",
            comment=said(me, body.get("reason", "")),
        )
        return {"result": mq.review(me.name, sub_id, did["approve"], did["comment"])}

    @app.post("/api/verify")
    async def verify(body: dict = Body(...), me: Principal = anyone):
        if body.get("run"):
            rc, out = await ctl.verify_run(me.name, str(body["run"]))
            return {"sha": mq.head[:10], "rc": rc, "out": out[-1500:]}
        did = ctl.may("verify", me.name, ok=bool(body.get("ok")), text=said(me, body.get("text") or ""))
        ctl.verify(me.name, did["ok"], did["text"])
        return {"sha": mq.head[:10]}

    @app.post("/api/guard/rules")
    def guard_rules(body: dict = Body(...), _: Principal = anyone):
        """The guard rules that mods provide, applied for an agent's hook (which has not loaded the mods)."""
        allowed = [Path(r) for r in body.get("roots") or []]
        return {"why": guard.apply(body["call"], allowed, Path(body["cwd"]), list(body.get("rules") or []))}

    @app.post("/api/guard")
    def guarded(body: dict = Body(...), me: Principal = anyone):
        """An agent's guard refused one of its tool calls: keep it with the run's incidents."""
        what = f"{str(body.get('why'))[:150]}: {str(body.get('call'))[:240]}"
        ctl.incident(me.name, 0 if me.operator else db.agent(me.name)["turns"] + 1, "guard", what)
        return {"ok": True}

    ctx = SimpleNamespace(cfg=cfg, db=db, ctl=ctl, who=g.anyone, operator=g.operator, mq=mq, links=links)
    console.routes(app, ctx)
    for add in mods.api.each(cfg.mods):
        add(app, ctx)
    auth.enforce(app, g)
    app.state.guards = g
    return app
