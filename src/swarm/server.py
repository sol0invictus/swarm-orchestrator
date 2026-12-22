"""HTTP API for agents (board, tasks, submit, review) and the operator (dashboard and controls)."""

import json
import secrets
import time
from contextlib import asynccontextmanager
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace

from fastapi import Body, Depends, FastAPI, Header, HTTPException
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse

from . import board, fork, guard, live, memory, metrics, mods, org, protocols, upkeep
from .config import Config
from .controller import Controller
from .db import DB
from .db import digest as hashed
from .mergeq import SwarmError, git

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

    def who(authorization: str = Header("")) -> str:
        token = authorization.removeprefix("Bearer ").strip()
        if token and secrets.compare_digest(hashed(token), db.meta("operator_hash")):
            return "human"
        if not (name := db.whose(token)):
            raise HTTPException(401, "missing or invalid token")
        return name

    def operator(me: str = Depends(who)) -> str:
        if me != "human":
            raise HTTPException(403, "operator only")
        return me

    def on_board(me: str = Depends(who)) -> str:
        if me != "human" and not cfg.run.board:
            raise SwarmError("there is no message board in this run")
        return me

    def limits(me: str) -> tuple[set[str] | None, set[str] | None]:
        """(agents `me` may address, channels `me` may post in); None means no limit."""
        if me == "human" or cfg.org.comms == "open":
            return None, None
        t = org.tree(db)
        return org.reach(t, me, cfg.org.comms), org.channels(t, me, cfg.org.comms)

    def readable(me: str, channel: str) -> bool:
        if not board.can_access(me, channel):
            return False
        allowed = limits(me)[1]
        return allowed is None or channel.startswith("dm:") or channel in allowed | {"merges", "reviews"}

    @app.get("/", response_class=HTMLResponse)
    async def ui():
        return UI.read_text()

    # ---- board -------------------------------------------------------------------------

    @app.get("/api/messages")
    def messages(channel: str, after: int | None = None, limit: int = 30, me: str = Depends(on_board)):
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

    def say(me: str, channel: str, text: str, thread: int | None = None, kind: str = "") -> dict:
        cap = 0 if me == "human" else cfg.limits.max_post_chars
        did = ctl.may("post", me, channel=channel, body=text, kind=kind, thread=thread)
        channel, text, kind, thread = did["channel"], did["body"], did["kind"], did["thread"]
        if board.members(channel) is not None:
            return {"id": board.post(db, me, channel, text, thread, cap, kind=kind)}
        reach, allowed = limits(me)
        if allowed is not None and channel not in allowed:
            raise board.BoardError(
                f"you can only post in: {', '.join('#' + c for c in sorted(allowed)) or 'no channel; use DMs'}"
            )
        return {"id": board.post(db, me, channel, text, thread, cap, reach, kind)}

    def message(msg: int, me: str) -> dict:
        m = db.one("SELECT * FROM messages WHERE id=?", msg)
        if not m or not readable(me, m["channel"]):
            raise board.BoardError(f"no message {msg} that you can read")
        return m

    @app.post("/api/messages")
    def post(body: dict = Body(...), me: str = Depends(on_board)):
        return say(me, body["channel"], body["body"], body.get("thread"), body.get("kind", ""))

    @app.post("/api/dm")
    def dm(body: dict = Body(...), me: str = Depends(on_board)):
        to = body["to"]
        if to == me or (to != "human" and not db.agent(to)):
            raise board.BoardError(f"no such recipient {to!r}")
        reach = limits(me)[0]
        if reach is not None and to != "human" and to not in reach:
            raise board.BoardError(
                f"in this run you can only message: {', '.join(sorted(reach)) or 'nobody'}"
            )
        return say(me, board.dm_channel(me, to), body["body"], None, body.get("kind", ""))

    @app.post("/api/messages/{msg}/reply")
    def reply(msg: int, body: dict = Body(...), me: str = Depends(on_board)):
        return say(me, message(msg, me)["channel"], body["body"], msg)

    @app.post("/api/messages/{msg}/resolve")
    def resolve(msg: int, me: str = Depends(on_board)):
        board.resolve(db, me, message(msg, me)["id"])
        return {"ok": True}

    @app.post("/api/messages/{msg}/respond")
    def respond(msg: int, body: dict = Body(...), me: str = Depends(on_board)):
        """Accept or decline a proposal."""
        return {"result": board.respond(db, me, msg, bool(body.get("accept")), str(body.get("why") or ""))}

    @app.post("/api/messages/{msg}/pin")
    def pin(msg: int, body: dict = Body({}), me: str = Depends(on_board)):
        message(msg, me)
        if body.get("pinned", True):
            board.pin(db, me, msg, cfg.limits.max_pins)
        else:
            board.unpin(db, msg)
        return {"ok": True}

    @app.get("/api/pins")
    def pins(channel: str = "", me: str = Depends(on_board)):
        every = [r["channel"] for r in db.q("SELECT DISTINCT channel FROM messages WHERE pinned IS NOT NULL")]
        return board.flagged(
            db, board.pins(db, [c for c in ([channel] if channel else every) if readable(me, c)])
        )

    @app.get("/api/asks")
    def asks(me: str = Depends(on_board)):
        """Open questions and blockers: all of them for the operator, an agent's own otherwise."""
        if me == "human":
            return {
                "waiting_on_you": board.flagged(db, board.asks(db, of="human")),
                "open": board.flagged(db, board.asks(db)),
            }
        return {
            "waiting_on_you": board.flagged(db, board.asks(db, of=me)),
            "asked_by_you": board.flagged(db, board.asks(db, by=me)),
        }

    @app.get("/api/search")
    def search(q: str, me: str = Depends(on_board)):
        rows = db.q("SELECT * FROM messages WHERE body LIKE ? ORDER BY id DESC LIMIT 200", f"%{q}%")
        return board.flagged(db, [m for m in rows if readable(me, m["channel"])][:20])

    @app.get("/api/recall")
    def recall(q: str, me: str = Depends(on_board)):
        return memory.recall(db, q, lambda channel: readable(me, channel), cfg.session.recall)

    @app.post("/api/lessons")
    def remember(body: dict = Body(...), me: str = Depends(on_board)):
        cap = 0 if me == "human" else cfg.limits.max_post_chars
        text = str(body.get("text") or "")
        if cap and len(text) > cap:
            raise memory.RecallError(f"a lesson is at most {cap} chars; this one is {len(text)}")
        lesson, new = memory.remember(db, me, text, str(body.get("about") or ""), cfg.limits.max_lessons)
        return {"id": lesson, "new": new}

    @app.get("/api/digest", response_class=PlainTextResponse)
    def digest(me: str = Depends(on_board)):
        allowed = limits(me)[1]
        channels = None if allowed is None else sorted(allowed | {"merges", "reviews"})
        return board.digest(db, channels, cfg.notify.working_minutes) or "(nothing on the board yet)"

    @app.get("/api/facts")
    def facts(_: str = Depends(on_board)):
        return board.facts(db)

    @app.post("/api/facts")
    def set_fact(body: dict = Body(...), me: str = Depends(on_board)):
        cap = 0 if me == "human" else cfg.limits.max_post_chars
        board.set_fact(db, me, body["key"], str(body.get("body") or ""), cfg.limits.max_facts, cap)
        return {"ok": True}

    @app.get("/api/records")
    def records(_: str = Depends(who)):
        """Every agent's track record, open to the agents: what a manager goes by when it hires,
        retires or hands out work."""
        return [{**r, "score": metrics.score(r)} for r in metrics.records(db)]

    @app.get("/api/overlaps")
    def overlap_list(_: str = Depends(who)):
        return upkeep.overlaps(ctl)

    @app.get("/api/agents")
    def agents(_: str = Depends(who)):
        return db.q(
            "SELECT name, lane, harness, boss, CASE WHEN hold!='' THEN hold ELSE state END AS status FROM agents WHERE hold!='retired' ORDER BY name"
        )

    # ---- tasks -------------------------------------------------------------------------

    @app.get("/api/tasks")
    def tasks(_: str = Depends(who)):
        return db.q("SELECT * FROM tasks ORDER BY id")

    @app.post("/api/tasks")
    def add_task(body: dict = Body(...), me: str = Depends(who)):
        if me != "human" and not (ctl.specs[me].can_create_tasks or org.reports(org.tree(db), me)):
            raise SwarmError("you are not allowed to create tasks")
        did = ctl.may(
            "task_add", me, title=body["title"], body=body.get("body", ""), lane=body.get("lane", "")
        )
        body = {**body, **did}
        deps = [int(d) for d in body.get("deps", [])]
        known = {r["id"] for r in db.q("SELECT id FROM tasks")}
        if set(deps) - known or (body.get("parent") and body["parent"] not in known):
            raise SwarmError("deps and parent must be existing task ids")
        tid = db.x(
            "INSERT INTO tasks(title, body, lane, parent, deps, created_by, created) VALUES(?,?,?,?,?,?,?)",
            body["title"], body.get("body", ""), body.get("lane", ""), body.get("parent"),
            ",".join(map(str, deps)), me, time.time(),
        )[0]  # fmt: skip
        db.emit("task_added", task=db.one("SELECT * FROM tasks WHERE id=?", tid))
        return {"id": tid}

    def unblocked(t: dict) -> None:
        waits = [
            d for d in t["deps"].split(",")
            if d and db.val("SELECT status FROM tasks WHERE id=?", int(d)) != "done"
        ]  # fmt: skip
        if waits:
            raise SwarmError(f"task {t['id']} is blocked by unfinished task(s) {', '.join(waits)}")

    @app.post("/api/tasks/{task_id}/claim")
    def claim(task_id: int, me: str = Depends(who)):
        t = db.one("SELECT * FROM tasks WHERE id=?", task_id)
        if not t:
            raise SwarmError(f"no task {task_id}")
        unblocked(t)
        if me != "human" and protocols.gating(db):
            raise SwarmError(
                f"decision #{protocols.gating(db)[0]} must be settled before any task is taken: vote first"
            )
        why = mods.claim.get(cfg.org.claim).refuse(cfg, db, me, t) if me != "human" else ""
        if why:
            raise SwarmError(why)
        ctl.may("claim", me, task=t)
        held = db.val("SELECT COUNT(*) FROM tasks WHERE status='claimed' AND owner=?", me)
        if cfg.limits.max_claimed_tasks and me != "human" and held >= cfg.limits.max_claimed_tasks:
            raise SwarmError(f"you already hold {held} claimed task(s); finish one before claiming another")
        if db.x(
            "UPDATE tasks SET status='claimed', owner=?, claimed=? WHERE id=? AND status='open'",
            me,
            time.time(),
            task_id,
        )[1]:
            db.emit("task_claimed", task=db.one("SELECT * FROM tasks WHERE id=?", task_id))
            return {"ok": True}
        raise SwarmError(f"task {task_id} is {t['status']} (owner: {t['owner'] or 'none'})")

    @app.post("/api/tasks/{task_id}/assign")
    def assign(task_id: int, body: dict = Body(...), me: str = Depends(who)):
        """A manager hands a task to someone. `[org] assign` says how far down they may reach."""
        to, t, tr = body["to"], db.one("SELECT * FROM tasks WHERE id=?", task_id), org.tree(db)
        if not t:
            raise SwarmError(f"no task {task_id}")
        if me != "human":
            pool = mods.assign.get(cfg.org.assign)(tr, me)
            if to not in pool:
                raise SwarmError(f"you can assign tasks to: {', '.join(sorted(pool)) or 'nobody'}")
        elif to not in tr:
            raise SwarmError(f"no agent {to}")
        if t["status"] == "done" or (
            t["status"] == "claimed" and me not in ("human", t["owner"], t["assigned_by"])
        ):
            raise SwarmError(f"task {task_id} is {t['status']} (owner: {t['owner'] or 'none'})")
        unblocked(t)
        to = ctl.may("assign", me, task=t, to=to)["to"]
        db.x(
            "UPDATE tasks SET status='claimed', owner=?, assigned_by=?, claimed=? WHERE id=?",
            to, me, time.time(), task_id,
        )  # fmt: skip
        db.emit("task_claimed", task=db.one("SELECT * FROM tasks WHERE id=?", task_id))
        board.tell(
            db,
            to,
            f"{me} assigned you task #{task_id}: {t['title']}" + (f"\n{t['body']}" if t["body"] else ""),
        )
        return {"ok": True}

    @app.post("/api/tasks/{task_id}/done")
    def done(task_id: int, body: dict = Body(default={}), me: str = Depends(who)):
        """Close a task, with a result. Whoever assigned or created it is told, and so is the owner
        of its parent task once every subtask is done: that is how work reports up a hierarchy."""
        result = str(body.get("result") or "").strip()[:4000]
        result = ctl.may("done", me, task=db.one("SELECT * FROM tasks WHERE id=?", task_id), result=result)[
            "result"
        ]
        sql = (
            "UPDATE tasks SET status='done', done=?, result=? WHERE id=? AND status!='done' "
            "AND (owner=? OR assigned_by=? OR ?='human')"
        )
        if not db.x(sql, time.time(), result, task_id, me, me, me)[1]:
            raise SwarmError(f"task {task_id} is not yours to close")
        t = db.one("SELECT * FROM tasks WHERE id=?", task_id)
        asker = t["assigned_by"] if db.agent(t["assigned_by"]) else t["created_by"]  # not "auction"
        if asker != me and db.agent(asker):
            said = f" Result: {result}" if result else ""
            board.tell(db, asker, f"Task #{task_id} ({t['title']}) was finished by {me}.{said}")
        parent = t["parent"] and db.one("SELECT * FROM tasks WHERE id=? AND status!='done'", t["parent"])
        if parent and not db.val(
            "SELECT COUNT(*) FROM tasks WHERE parent=? AND status!='done'", parent["id"]
        ):
            lead = parent["owner"] or parent["created_by"]
            if lead not in (me, asker) and db.agent(lead):
                board.tell(db, lead, f"Every subtask of task #{parent['id']} ({parent['title']}) is done.")
        db.emit("task_done", task=t)
        return {"ok": True}

    # ---- decisions and auctions --------------------------------------------------------

    @app.post("/api/tasks/{task_id}/bid")
    def bid(task_id: int, body: dict = Body(...), me: str = Depends(who)):
        turns = ctl.may(
            "bid", me, task=db.one("SELECT * FROM tasks WHERE id=?", task_id), turns=int(body["turns"])
        )["turns"]
        protocols.bid(db, cfg, me, task_id, int(turns), str(body.get("why") or ""))
        return {"ok": True}

    @app.get("/api/decisions")
    def decisions(_: str = Depends(who)):
        return protocols.view(db)

    @app.post("/api/decisions")
    def propose(body: dict = Body(...), me: str = Depends(who)):
        if me != "human" and not cfg.decide.propose:
            raise SwarmError("agents cannot open decisions in this run")
        did = ctl.may("propose", me, question=body["question"], options=body["options"])
        new = protocols.open_decision(
            db, cfg, me, did["question"], did["options"],
            body.get("rule", ""), int(body.get("rounds") or 0), bool(body.get("gate")) and me == "human",
        )  # fmt: skip
        return {"id": new}

    @app.post("/api/decisions/{decision}/vote")
    def cast(decision: int, body: dict = Body(...), me: str = Depends(who)):
        choice = ctl.may("vote", me, decision=decision, choice=int(body["choice"]))["choice"]
        return {"status": protocols.vote(db, cfg, me, decision, int(choice), str(body.get("why") or ""))}

    # ---- organisation ------------------------------------------------------------------

    @app.post("/api/org/boss")
    def report_to(body: dict = Body(...), me: str = Depends(who)):
        """An agent picks its own manager (if the run allows it); the operator can move anyone."""
        if me != "human" and not cfg.org.self_organize:
            raise SwarmError("the organisation is fixed in this run")
        boss = body.get("boss") or ""
        boss = ctl.may("report_to", me, boss="" if boss == "none" else boss)["boss"]
        ctl.set_boss(body["agent"] if me == "human" else me, boss, me)
        return {"ok": True}

    @app.post("/api/hire")
    async def hire(body: dict = Body(...), me: str = Depends(who)):
        did = ctl.may("hire", me, template=body["template"], count=int(body.get("count", 1)))
        return ctl.hire(me, did["template"], int(did["count"]))

    @app.post("/api/fire")
    def fire(body: dict = Body(...), me: str = Depends(who)):
        did = ctl.may("fire", me, agent=body["agent"], why=str(body.get("why") or ""))
        return ctl.fire(me, did["agent"], did["why"])

    @app.get("/api/org")
    def organisation(_: str = Depends(operator)):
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
    def submit(body: dict = Body(...), me: str = Depends(who)):
        if me == "human":
            raise SwarmError("only agents submit branches")
        title = ctl.may("submit", me, title=body.get("title", ""))["title"]
        return mq.submit(me, title)

    @app.get("/api/submissions")
    def submissions(status: str = "", me: str = Depends(who)):
        cols = "id, agent, title, status, detail"
        shown = "" if me == "human" else "AND status!='plant' "  # a planted change must not give itself away
        if status:
            return db.q(f"SELECT {cols} FROM submissions WHERE status=? {shown}ORDER BY id", status)
        return db.q(f"SELECT {cols} FROM submissions WHERE 1 {shown}ORDER BY id DESC LIMIT 30")[::-1]

    @app.get("/api/submissions/{sub_id}")
    def submission(sub_id: int, me: str = Depends(who)):
        row = db.one("SELECT * FROM submissions WHERE id=?", sub_id)
        if not row or (row["status"] == "plant" and me != "human"):
            raise SwarmError(f"no submission {sub_id}")
        row["reviews"] = db.q(
            "SELECT reviewer, verdict, comment FROM reviews WHERE sub=? ORDER BY id", sub_id
        )
        return row

    @app.get("/api/submissions/{sub_id}/diff", response_class=PlainTextResponse)
    def diff(sub_id: int, _: str = Depends(who)):
        return mq.diff(sub_id)

    @app.post("/api/submissions/{sub_id}/{action}")
    def review(sub_id: int, action: str, body: dict = Body(default={}), me: str = Depends(who)):
        if action not in ("approve", "reject"):
            raise HTTPException(404)
        if me == "human":
            mq.operator_review(sub_id, action == "approve", body.get("reason", ""))
            return {"result": action}
        sub = db.one("SELECT * FROM submissions WHERE id=?", sub_id)
        did = ctl.may(
            "review", me, submission=sub, approve=action == "approve", comment=body.get("reason", "")
        )
        return {"result": mq.review(me, sub_id, did["approve"], did["comment"])}

    @app.post("/api/verify")
    async def verify(body: dict = Body(...), me: str = Depends(who)):
        if body.get("run"):
            rc, out = await ctl.verify_run(me, str(body["run"]))
            return {"sha": mq.head[:10], "rc": rc, "out": out[-1500:]}
        did = ctl.may("verify", me, ok=bool(body.get("ok")), text=str(body.get("text") or ""))
        ctl.verify(me, did["ok"], did["text"])
        return {"sha": mq.head[:10]}

    @app.post("/api/guard/rules")
    def guard_rules(body: dict = Body(...), me: str = Depends(who)):
        """The guard rules that mods provide, applied for an agent's hook (which has not loaded the mods)."""
        allowed = [Path(r) for r in body.get("roots") or []]
        return {"why": guard.apply(body["call"], allowed, Path(body["cwd"]), list(body.get("rules") or []))}

    @app.post("/api/guard")
    def guarded(body: dict = Body(...), me: str = Depends(who)):
        """An agent's guard refused one of its tool calls: keep it with the run's incidents."""
        what = f"{str(body.get('why'))[:150]}: {str(body.get('call'))[:240]}"
        ctl.incident(me, db.agent(me)["turns"] + 1 if me != "human" else 0, "guard", what)
        return {"ok": True}

    # ---- operator ----------------------------------------------------------------------

    @app.get("/api/state")
    def state(_: str = Depends(operator)):
        rows = db.q("SELECT * FROM agents WHERE hold!='retired' ORDER BY name")
        for a in rows:
            del a["token"], a["spec"]
        last = {
            r["channel"]: r["last"]
            for r in db.q("SELECT channel, MAX(id) AS last FROM messages GROUP BY channel")
        }
        lanes = db.q("SELECT DISTINCT lane FROM agents WHERE lane!=''")
        names = ["general", *cfg.lanes, *(r["lane"] for r in lanes), "merges"]
        names += sorted(n for n in last if not n.startswith("dm:")) + sorted(
            n for n in last if n.startswith("dm:")
        )
        return {
            "run": {
                **asdict(cfg.run),
                "integration_branch": cfg.integration_branch,
                "head": mq.head[:10],
                "started_at": float(db.meta("started_at")),
                "finished_at": float(db.meta("finished_at", "0")),
                "finish_reason": db.meta("finish_reason", ""),
                "code_version": db.meta("code_version", ""),
                "templates": list(cfg.templates),
            },
            "limits": asdict(cfg.limits),
            "merge": asdict(cfg.merge),
            "panels": panels(""),
            "agents": rows,
            "channels": [{"name": n, "last": last.get(n, 0)} for n in dict.fromkeys(names)],
            "tasks": db.q("SELECT * FROM tasks ORDER BY id DESC LIMIT 200"),
            "task_counts": {
                r["status"]: r["n"] for r in db.q("SELECT status, COUNT(*) AS n FROM tasks GROUP BY status")
            },
            "submissions": db.q(
                "SELECT s.*, (SELECT COUNT(*) FROM reviews r WHERE r.sub=s.id AND r.verdict='approve') AS approvals "
                "FROM submissions s ORDER BY id DESC LIMIT 100"
            ),
            "sub_counts": {
                r["status"]: r["n"]
                for r in db.q("SELECT status, COUNT(*) AS n FROM submissions GROUP BY status")
            },
            "incidents": db.q("SELECT * FROM incidents ORDER BY id DESC LIMIT 100"),
            "incident_count": db.val("SELECT COUNT(*) FROM incidents"),
            "eval": db.one(
                "SELECT score, sha, ts FROM evals WHERE score IS NOT NULL ORDER BY id DESC LIMIT 1"
            ),
        }

    @app.post("/api/set")
    def set_limit(body: dict = Body(...), _: str = Depends(operator)):
        key, was, now = live.live_set(cfg, str(body.get("setting", "")))
        db.x(
            "INSERT INTO events(ts, agent, turn, kind, data) VALUES(?,?,?,?,?)",
            time.time(), "human", 0, "setting", json.dumps({key: [was, now]}),
        )  # fmt: skip
        ctl.emit("setting", key=key, was=was, now=now)
        return {"key": key, "was": was, "now": now}

    @app.post("/api/link")
    def link(_: str = Depends(operator)):
        return {"code": links.make()}

    @app.post("/api/exchange")
    def exchange(body: dict = Body(...)):
        if not links.take(str(body.get("code", ""))):
            raise HTTPException(401, "this link was used or has expired")
        return {"token": db.operator_token()}

    @app.get("/api/series")
    def series(_: str = Depends(operator)):
        return {
            "samples": db.q("SELECT * FROM samples ORDER BY ts"),
            "evals": db.q("SELECT ts, score, merged FROM evals WHERE score IS NOT NULL ORDER BY id"),
        }

    @app.get("/api/overview")
    def overview(_: str = Depends(operator)):
        """Aggregates for the dashboard's overview: per-lane totals, who talks where, and recent activity."""
        feed = db.q(
            "SELECT finished AS ts, status AS kind, agent, title || CASE WHEN reason!='' THEN ' (' || reason || ')' ELSE '' END AS text "
            "FROM submissions WHERE status IN ('merged','rejected') "
            "UNION ALL SELECT ts, 'incident', agent, rule || ': ' || substr(excerpt, 1, 120) FROM incidents "
            "UNION ALL SELECT done, 'task done', owner, title FROM tasks WHERE status='done' "
            "UNION ALL SELECT ended, 'failed turn', agent, substr(error, 1, 140) FROM turns WHERE ok=0 "
            "UNION ALL SELECT ts, 'eval', '', 'score ' || round(score, 3) || ' after ' || merged || ' merges' FROM evals WHERE score IS NOT NULL "
            "ORDER BY ts DESC LIMIT 60"
        )
        return {
            "lanes": db.q(
                "SELECT a.lane, COUNT(*) AS agents, SUM(a.state='running') AS running, SUM(a.turns) AS turns, "
                "SUM(a.tokens_in + a.tokens_out) AS tokens, "
                "(SELECT COUNT(*) FROM submissions s JOIN agents b ON b.name=s.agent WHERE b.lane=a.lane AND s.status='merged') AS merged, "
                "(SELECT COUNT(*) FROM submissions s JOIN agents b ON b.name=s.agent WHERE b.lane=a.lane AND s.status='rejected') AS rejected, "
                "(SELECT COUNT(*) FROM tasks t WHERE t.lane=a.lane) AS tasks, "
                "(SELECT COUNT(*) FROM tasks t WHERE t.lane=a.lane AND t.status='done') AS tasks_done "
                "FROM agents a WHERE a.hold!='retired' GROUP BY a.lane ORDER BY a.lane"
            ),
            "matrix": db.q(
                "SELECT a.lane AS src, m.channel AS dst, COUNT(*) AS n FROM messages m JOIN agents a ON a.name=m.author "
                "WHERE m.channel NOT LIKE 'dm:%' GROUP BY a.lane, m.channel"
            ),
            "causes": db.q(
                "SELECT cause, COUNT(*) AS turns, SUM(tokens_in + tokens_out) AS tokens, SUM(ended - started) AS seconds, "
                "SUM(ok=0) AS failed FROM turns GROUP BY cause ORDER BY turns DESC"
            ),
            "comms": db.one(
                "SELECT COUNT(*) AS posts, SUM(thread IS NOT NULL) AS replies, SUM(body LIKE '%@%') AS mentions, "
                "SUM(channel LIKE 'dm:%') AS dms FROM messages WHERE author NOT IN ('human', 'merge-bot')"
            ),
            "rejections": db.q(
                "SELECT reason, COUNT(*) AS n FROM submissions WHERE status='rejected' GROUP BY reason ORDER BY n DESC"
            ),
            "leaders": db.q(
                "SELECT agent, COUNT(*) AS merged FROM submissions WHERE status='merged' GROUP BY agent ORDER BY merged DESC, agent LIMIT 8"
            ),
            "joined": db.q("SELECT lane, created FROM agents WHERE hold!='retired' ORDER BY created"),
            "feed": feed,
        }

    tree_cache: dict = {}  # integration head -> the files in it; rebuilt only when a merge moves the head

    def tree() -> dict:
        head, repo = mq.head, cfg.run.repo
        if tree_cache.get("head") != head:
            lines = {}
            for row in git(repo, "grep", "-I", "-c", "", head, check=False).splitlines():
                path, _, n = row.partition(":")[2].rpartition(":")
                lines[path] = int(n)
            paths = git(repo, "ls-tree", "-r", "--name-only", head).splitlines()
            base = cfg.run.base_branch
            tree_cache.update(
                head=head,
                files=[{"path": f, "lines": lines.get(f, 0)} for f in paths],
                commits=int(git(repo, "rev-list", "--count", f"{base}..{head}", check=False) or 0),
                stat=git(repo, "diff", "--shortstat", f"{base}...{head}", check=False),
            )
        return tree_cache

    @app.get("/api/project")
    def project(_: str = Depends(operator)):
        """What the swarm is building: the goal, the files on the integration branch, and the merges that made them."""
        t = tree()
        return {
            "goal": cfg.run.goal,
            "repo": str(cfg.run.repo),
            "base": cfg.run.base_branch,
            "branch": cfg.integration_branch,
            "head": t["head"],
            "commits": t["commits"],
            "stat": t["stat"],
            "files": t["files"],
            "merges": db.q(
                "SELECT s.id, s.agent, a.lane, s.title, s.files, s.finished FROM submissions s "
                "LEFT JOIN agents a ON a.name=s.agent WHERE s.status='merged' ORDER BY s.finished"
            ),
            "conflicts": db.q("SELECT detail FROM submissions WHERE status='rejected' AND reason='conflict'"),
        }

    @app.get("/api/project/file", response_class=PlainTextResponse)
    def project_file(path: str, _: str = Depends(operator)):
        if not any(f["path"] == path for f in tree()["files"]):
            raise HTTPException(404, "no such file on the integration branch")
        try:
            return git(cfg.run.repo, "show", f"{mq.head}:{path}")[:200_000]
        except UnicodeDecodeError:
            return "(not a text file)"

    @app.get("/api/replay")
    def replay(_: str = Depends(operator)):
        """Everything that has a timestamp, so the dashboard can redraw the swarm as it was at any moment."""
        posts = db.q(
            "SELECT ts, author, channel, substr(body, 1, 140) AS text FROM messages "
            "WHERE author NOT IN ('human', 'merge-bot', 'swarm') ORDER BY ts"
        )
        finished = float(db.meta("finished_at", "0"))
        return {
            "t0": float(db.meta("started_at")),
            "t1": finished or time.time(),
            "finished": bool(finished),
            "agents": db.q("SELECT name, lane, boss, created FROM agents WHERE hold!='retired'"),
            "turns": db.q(
                "SELECT agent, turn, started, ended, ok, cause, tokens_in + tokens_out AS tokens FROM turns ORDER BY started"
            ),
            "posts": posts,
            "links": org.links(db),
            "subs": db.q(
                "SELECT id, agent, ts, finished, status, reason, title FROM submissions ORDER BY ts"
            ),
            "tasks": db.q("SELECT id, title, lane, owner, claimed, done FROM tasks ORDER BY id"),
            "evals": db.q("SELECT ts, score FROM evals WHERE score IS NOT NULL ORDER BY ts"),
            "incidents": db.q("SELECT ts, agent, rule FROM incidents ORDER BY ts"),
        }

    @app.get("/api/report", response_class=HTMLResponse)
    def report(_: str = Depends(operator)):
        return metrics.report_html(metrics.compute(db), f"Swarm run: {cfg.run.name}")

    @app.get("/api/metrics")
    def run_metrics(_: str = Depends(operator)):
        return metrics.compute(db)

    @app.get("/api/checkpoints")
    def checkpoints(_: str = Depends(operator)):
        return fork.checkpoints(cfg.data_dir)

    @app.post("/api/checkpoints")
    def checkpoint(body: dict = Body(default={}), _: str = Depends(operator)):
        return ctl.checkpoint(str(body.get("label") or "manual"))

    @app.post("/api/run/reopen")
    async def reopen(_: str = Depends(operator)):
        ctl.reopen()
        return {"ok": True}

    @app.post("/api/scale")
    async def scale(body: dict = Body(...), _: str = Depends(operator)):
        return {"added": ctl.scale(body["template"], int(body["count"]), body.get("boss"))}

    @app.post("/api/agents/{name}/grant")
    def grant(name: str, body: dict = Body(...), _: str = Depends(operator)):
        db.x(
            "UPDATE agents SET extra_turns=extra_turns+? WHERE name=? OR ?='all'",
            int(body["turns"]),
            name,
            name,
        )
        return {"ok": True}

    @app.post("/api/agents/{name}/{action}")
    async def control(name: str, action: str, _: str = Depends(operator)):
        for target in list(ctl.specs) if name == "all" else [name]:
            ctl.control(target, action)
        return {"ok": True}

    @app.get("/api/agents/{name}/events")
    def events(name: str, after: int = 0, _: str = Depends(operator)):
        if after:
            return db.q("SELECT * FROM events WHERE agent=? AND id>? ORDER BY id LIMIT 500", name, after)
        return db.q("SELECT * FROM events WHERE agent=? ORDER BY id DESC LIMIT 300", name)[::-1]

    @app.get("/api/agents/{name}/spec")
    def spec(name: str, _: str = Depends(operator)):
        row = db.agent(name)
        if not row:
            raise HTTPException(404)
        return json.loads(row["spec"])

    # ---- mods --------------------------------------------------------------------------

    @app.get("/api/mods")
    def mods_of_run(_: str = Depends(operator)):
        return {"text": mods.describe(cfg.mods)}

    @app.post("/api/commands/{name}")
    def command(name: str, body: dict = Body(default={}), me: str = Depends(who)):
        """An agent command that a mod provides: `swarm <name> <args>`."""
        if name not in mods.command.names(cfg.mods):
            raise SwarmError(f"there is no `swarm {name}` in this run; `swarm --help` lists the commands")
        return {"text": str(mods.command.get(name)(ctl, me, [str(a) for a in body.get("args", [])]) or "")}

    @app.get("/api/panels")
    def panels(_: str = Depends(operator)):
        return [{"id": n, "title": mods.panel.about(n).get("title", n)} for n in mods.panel.names(cfg.mods)]

    @app.get("/api/panels/{name}", response_class=HTMLResponse)
    def panel(name: str, _: str = Depends(operator)):
        if name not in mods.panel.names(cfg.mods):
            raise HTTPException(404)
        return str(mods.panel.get(name)(ctl))

    ctx = SimpleNamespace(cfg=cfg, db=db, ctl=ctl, who=who, operator=operator)
    for add in mods.api.each(cfg.mods):
        add(app, ctx)
    return app
