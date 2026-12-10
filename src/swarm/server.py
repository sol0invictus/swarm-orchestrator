"""HTTP API for agents (board, tasks, submit) and the operator (dashboard and controls)."""

import secrets
from contextlib import asynccontextmanager
from dataclasses import asdict
from pathlib import Path

from fastapi import Body, Depends, FastAPI, Header, HTTPException
from fastapi.responses import HTMLResponse, JSONResponse

from . import board
from .config import Config
from .controller import Controller, SwarmError, git
from .db import DB

UI = Path(__file__).with_name("ui.html")


def create_app(cfg: Config, db: DB, ctl: Controller) -> FastAPI:
    @asynccontextmanager
    async def lifespan(_: FastAPI):
        await ctl.start()
        yield
        await ctl.stop()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None)
    agent_names = {a.name for a in cfg.agents}

    @app.exception_handler(ValueError)  # BoardError and SwarmError are messages meant for the caller
    async def bad_request(_, exc: ValueError):
        return JSONResponse({"detail": str(exc)}, status_code=400)

    def who(authorization: str = Header("")) -> str:
        token = authorization.removeprefix("Bearer ").strip()
        if token and secrets.compare_digest(token, db.meta("operator_token")):
            return "human"
        row = db.one("SELECT name FROM agents WHERE token=?", token) if token else None
        if not row:
            raise HTTPException(401, "missing or invalid token")
        return row["name"]

    def operator(me: str = Depends(who)) -> str:
        if me != "human":
            raise HTTPException(403, "operator only")
        return me

    @app.get("/", response_class=HTMLResponse)
    async def ui():
        return UI.read_text()

    # ---- board -------------------------------------------------------------------------

    @app.get("/api/messages")
    async def messages(channel: str, after: int | None = None, limit: int = 30, me: str = Depends(who)):
        if not board.can_access(me, channel):
            raise HTTPException(403, "that DM is not yours")
        limit = max(1, min(limit, 500))
        if after is not None:
            return db.q(
                "SELECT * FROM messages WHERE channel=? AND id>? ORDER BY id LIMIT ?", channel, after, limit
            )
        return db.q("SELECT * FROM messages WHERE channel=? ORDER BY id DESC LIMIT ?", channel, limit)[::-1]

    @app.post("/api/messages")
    async def post(body: dict = Body(...), me: str = Depends(who)):
        cap = 0 if me == "human" else cfg.limits.max_post_chars
        return {"id": board.post(db, me, body["channel"], body["body"], body.get("thread"), cap)}

    @app.post("/api/dm")
    async def dm(body: dict = Body(...), me: str = Depends(who)):
        to = body["to"]
        if to == me or to not in agent_names | {"human"}:
            raise board.BoardError(f"no such recipient {to!r}")
        cap = 0 if me == "human" else cfg.limits.max_post_chars
        return {"id": board.post(db, me, board.dm_channel(me, to), body["body"], None, cap)}

    @app.get("/api/search")
    async def search(q: str, me: str = Depends(who)):
        rows = db.q("SELECT * FROM messages WHERE body LIKE ? ORDER BY id DESC LIMIT 200", f"%{q}%")
        return [m for m in rows if board.can_access(me, m["channel"])][:20]

    # ---- tasks -------------------------------------------------------------------------

    @app.get("/api/tasks")
    async def tasks(_: str = Depends(who)):
        return db.q("SELECT * FROM tasks ORDER BY id")

    @app.post("/api/tasks")
    async def add_task(body: dict = Body(...), _: str = Depends(operator)):
        return {
            "id": db.x(
                "INSERT INTO tasks(title, body, lane) VALUES(?,?,?)",
                body["title"],
                body.get("body", ""),
                body.get("lane", ""),
            )[0]
        }

    @app.post("/api/tasks/{task_id}/claim")
    async def claim(task_id: int, me: str = Depends(who)):
        if db.x("UPDATE tasks SET status='claimed', owner=? WHERE id=? AND status='open'", me, task_id)[1]:
            return {"ok": True}
        t = db.one("SELECT * FROM tasks WHERE id=?", task_id)
        raise SwarmError(
            f"task {task_id} is {t['status']} (owner: {t['owner'] or 'none'})" if t else f"no task {task_id}"
        )

    @app.post("/api/tasks/{task_id}/done")
    async def done(task_id: int, me: str = Depends(who)):
        if db.x("UPDATE tasks SET status='done' WHERE id=? AND (owner=? OR ?='human')", task_id, me, me)[1]:
            return {"ok": True}
        raise SwarmError(f"task {task_id} is not yours to close")

    # ---- merge queue -------------------------------------------------------------------

    @app.post("/api/submit")
    async def submit(body: dict = Body(...), me: str = Depends(who)):
        if me == "human":
            raise SwarmError("only agents submit branches")
        return ctl.submit(me, body.get("title", ""))

    @app.post("/api/submissions/{sub_id}/{action}")
    async def review(sub_id: int, action: str, body: dict = Body(default={}), _: str = Depends(operator)):
        if action not in ("approve", "reject"):
            raise HTTPException(404)
        ctl.review(sub_id, action == "approve", body.get("reason", ""))
        return {"ok": True}

    # ---- operator ----------------------------------------------------------------------

    @app.get("/api/state")
    async def state(_: str = Depends(operator)):
        agents = db.q("SELECT * FROM agents ORDER BY name")
        for a in agents:
            del a["token"]
        last = {
            r["channel"]: r["last"]
            for r in db.q("SELECT channel, MAX(id) AS last FROM messages GROUP BY channel")
        }
        names = ["general", *cfg.lanes, *(a.lane for a in cfg.agents if a.lane), "merges"]
        names += [board.dm_channel("human", a.name) for a in cfg.agents] + sorted(last)
        return {
            "run": {
                **asdict(cfg.run),
                "integration_branch": cfg.integration_branch,
                "head": git(cfg.run.repo, "rev-parse", "--short", cfg.integration_branch, check=False),
                "started_at": float(db.meta("started_at")),
            },
            "limits": asdict(cfg.limits),
            "agents": agents,
            "channels": [{"name": n, "last": last.get(n, 0)} for n in dict.fromkeys(names)],
            "tasks": db.q("SELECT * FROM tasks ORDER BY id"),
            "submissions": db.q("SELECT * FROM submissions ORDER BY id DESC LIMIT 50"),
        }

    @app.post("/api/agents/{name}/grant")
    async def grant(name: str, body: dict = Body(...), _: str = Depends(operator)):
        db.x("UPDATE agents SET extra_turns=extra_turns+? WHERE name=?", int(body["turns"]), name)
        return {"ok": True}

    @app.post("/api/agents/{name}/{action}")
    async def control(name: str, action: str, _: str = Depends(operator)):
        for target in agent_names if name == "all" else [name]:
            ctl.control(target, action)
        return {"ok": True}

    @app.get("/api/agents/{name}/events")
    async def events(name: str, after: int = 0, _: str = Depends(operator)):
        if after:
            return db.q("SELECT * FROM events WHERE agent=? AND id>? ORDER BY id LIMIT 500", name, after)
        return db.q("SELECT * FROM events WHERE agent=? ORDER BY id DESC LIMIT 300", name)[::-1]

    return app
