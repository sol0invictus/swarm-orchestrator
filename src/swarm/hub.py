"""One server for every project. It lists projects and their runs, starts and stops runs, and serves
each run's dashboard under /r/<key>/.

A project is a folder: its `*.toml` files are run configs or studies, and its runs live in `.swarm/`.
A run that this server did not start is opened for viewing only: nothing is written to it and none of
its agents are started, so it is safe to look at a run that another process is driving."""

import asyncio
import hashlib
import json
import os
import secrets
import sqlite3
import threading
import time
import tomllib
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

from fastapi import Body, Depends, FastAPI, Header, HTTPException
from fastapi.responses import HTMLResponse, JSONResponse

from . import fork
from .config import NAME, Config, load, parse_override
from .controller import Controller
from .db import DB, TOTALS
from .live import Links
from .mergeq import git
from .server import create_app

PAGE = Path(__file__).with_name("hub.html")
ACTIVE_SECONDS = 20  # a run whose database changed this recently is being driven by some process


def key_of(path: Path) -> str:
    return hashlib.sha1(str(path.resolve()).encode()).hexdigest()[:10]


@dataclass
class Live:
    cfg: Config
    db: DB
    ctl: Controller
    app: FastAPI
    active: bool  # False: opened for viewing only


def _summary(data_dir: Path) -> dict:
    con = sqlite3.connect(data_dir / "swarm.db", timeout=5)
    try:

        def val(sql: str):
            row = con.execute(sql).fetchone()
            return row[0] if row else None

        meta = dict(con.execute("SELECT key, value FROM meta"))
        cur = con.execute(TOTALS)
        totals = dict(zip([c[0] for c in cur.description], cur.fetchone()))
        return {
            "name": meta.get("run_name", data_dir.name),
            "started_at": float(meta.get("started_at", 0)),
            "finished_at": float(meta.get("finished_at", 0)),
            "finish_reason": meta.get("finish_reason", ""),
            "agents": totals["active"],
            "tasks": val("SELECT COUNT(*) FROM tasks"),
            "tasks_done": val("SELECT COUNT(*) FROM tasks WHERE status='done'"),
            "merged": val("SELECT COUNT(*) FROM submissions WHERE status='merged'"),
            "rejected": val("SELECT COUNT(*) FROM submissions WHERE status='rejected'"),
            "agents_ever": totals["agents"],
            "turns": totals["turns"],
            "tokens": totals["tokens"],
            "usd": totals["usd"],
            "eval": val("SELECT score FROM evals WHERE score IS NOT NULL ORDER BY id DESC LIMIT 1"),
            "last_turn": val("SELECT MAX(ended) FROM turns") or 0,
            "forked_from": json.loads(meta.get("forked_from", "null")),
        }
    finally:
        con.close()


class Hub:
    def __init__(self, home: Path, url: str):
        self.file, self.url = home / "hub.json", url
        home.mkdir(parents=True, exist_ok=True)
        saved = json.loads(self.file.read_text()) if self.file.exists() else {}
        self.token: str = saved.get("token") or secrets.token_urlsafe(24)
        self.folders: list[str] = saved.get("projects", [])
        self.live: dict[str, Live] = {}
        self._cache: dict[str, tuple[float, dict]] = {}
        self._starting: set[str] = set()  # runs being set up here: worktrees take a few seconds
        self._touched: dict[str, float] = {}  # when this server last wrote to a run it is not driving
        self._lock = threading.Lock()
        self._save()

    def _save(self) -> None:
        saved = {
            "token": self.token,
            "projects": self.folders,
            "url": self.url,
        }  # url: where `swarm mcp` finds us
        self.file.write_text(json.dumps(saved, indent=1))

    # ---- projects ----------------------------------------------------------------------

    def add(self, folder: str) -> str:
        path = Path(folder).expanduser().resolve()
        if not path.is_dir():
            raise ValueError(f"{path} is not a folder")
        if not any(path.glob("*.toml")) and not (path / ".swarm").is_dir():
            raise ValueError(f"{path} has no swarm config (*.toml) and no runs (.swarm/)")
        if str(path) not in self.folders:
            self.folders.append(str(path))
            self._save()
        return key_of(path)

    def remove(self, project: str) -> None:
        self.folders = [f for f in self.folders if key_of(Path(f)) != project]
        self._save()

    def _folder(self, project: str) -> Path:
        for f in self.folders:
            if key_of(Path(f)) == project:
                return Path(f)
        raise ValueError("no such project")

    def _run_dirs(self, folder: Path) -> list[tuple[Path, str]]:
        """(data dir, study name or '') for every run in the project."""
        root = folder / ".swarm"
        found = [(db.parent, "") for db in root.glob("*/swarm.db")]
        found += [(db.parent, db.parent.parent.name) for db in root.glob("studies/*/*/swarm.db")]
        return found

    def _run(self, data_dir: Path, study: str) -> dict | None:
        key = key_of(data_dir)
        files = [data_dir / "swarm.db", data_dir / "swarm.db-wal"]
        changed = max(f.stat().st_mtime for f in files if f.exists())
        cached = self._cache.get(key)
        if not cached or cached[0] != changed:
            try:
                cached = self._cache[key] = (changed, _summary(data_dir))
            except (sqlite3.Error, ValueError):
                return None  # not a run database, or one from a version too old to read
        run, live = {**cached[1], "key": key, "study": study, "path": str(data_dir)}, self.live.get(key)
        if run["finished_at"]:
            run["state"] = "finished"
        elif key in self._starting or (live and live.active):
            run["state"] = "running"
        else:  # not ours: either another process is driving it, or nothing is
            theirs = changed > self._touched.get(key, 0) and time.time() - changed < ACTIVE_SECONDS
            run["state"] = "external" if theirs else "stopped"
        run["here"] = key in self._starting or bool(live and live.active)
        run["checkpoints"] = [
            {k: c[k] for k in ("id", "minute", "label", "merged", "tasks_done")}
            for c in fork.checkpoints(data_dir)
        ]
        return run

    def projects(self) -> list[dict]:
        out = []
        for f in self.folders:
            folder = Path(f)
            configs, studies = [], []
            for file in sorted(folder.glob("*.toml")):
                try:
                    raw = tomllib.loads(file.read_text())
                except (OSError, tomllib.TOMLDecodeError):
                    continue
                if "study" in raw:
                    name = raw["study"].get("name", file.stem)
                    done = folder / ".swarm" / "studies" / name
                    studies.append({
                        "name": name, "file": file.name,
                        "variants": [v.get("name", "") for v in raw.get("variants", [])],
                        "repeats": raw["study"].get("repeats", 1),
                        "report": (done / "report.html").exists(),
                    })  # fmt: skip
                elif "agents" in raw:
                    configs.append({
                        "file": file.name, "name": raw.get("run", {}).get("name", "swarm"),
                        "agents": sum(a.get("count", 1) for a in raw["agents"]),
                    })  # fmt: skip
            runs = [r for d, s in self._run_dirs(folder) if (r := self._run(d, s))]
            runs.sort(key=lambda r: -r["started_at"])
            out.append({
                "id": key_of(folder), "name": folder.name, "path": str(folder), "missing": not folder.is_dir(),
                "configs": configs, "studies": studies, "runs": runs,
            })  # fmt: skip
        return out

    def study_report(self, project: str, name: str) -> str:
        if not NAME.match(name):
            raise ValueError("no such study")
        file = self._folder(project) / ".swarm" / "studies" / name / "report.html"
        if not file.exists():
            raise ValueError("that study has no report yet")
        return file.read_text()

    # ---- runs --------------------------------------------------------------------------

    def _find(self, key: str) -> Path | None:
        for f in self.folders:
            for data_dir, _ in self._run_dirs(Path(f)):
                if key_of(data_dir) == key:
                    return data_dir
        return None

    def view(self, key: str) -> Live | None:
        """Open a run for viewing: no setup and no agents, so nothing in the run changes."""
        with self._lock:
            if key in self.live:
                return self.live[key]
            data_dir = self._find(key)
            if not data_dir:
                return None
            cfg, db = fork.reload(data_dir)
            ctl = Controller(cfg, db)
            ctl.mq.head = git(cfg.run.repo, "rev-parse", cfg.integration_branch, check=False)
            self.live[key] = Live(cfg, db, ctl, create_app(cfg, db, ctl), active=False)
            self._touched[key] = time.time()  # opening the database can touch the file
            return self.live[key]

    async def _drive(self, key: str, cfg: Config, db: DB, reopen: bool = False) -> None:
        cfg.run.stop_when = cfg.run.stop_when or "quiescent"
        ctl = Controller(cfg, db)
        ctl.url = f"{self.url}/r/{key}"  # where this run's agents reach the board
        self._starting.add(key)
        try:
            await asyncio.to_thread(ctl.setup)
        finally:
            self._starting.discard(key)
        if reopen:
            ctl.reopen()
        self.live[key] = Live(cfg, db, ctl, create_app(cfg, db, ctl), active=True)
        await ctl.start()

    async def start(self, project: str, config: str, name: str) -> str:
        folder = self._folder(project)
        if Path(config).name != config or not (folder / config).is_file():
            raise ValueError("no such config in this project")
        cfg = await asyncio.to_thread(load, folder / config, {"run.name": name} if name else {})
        if (cfg.data_dir / "swarm.db").exists():
            raise ValueError(
                f"this project already has a run named {cfg.run.name}: give this one another name"
            )
        cfg.data_dir.mkdir(parents=True)
        key = key_of(cfg.data_dir)
        await self._drive(key, cfg, DB(cfg.data_dir / "swarm.db"))
        return key

    async def resume(self, key: str) -> None:
        """Take over a stopped run and carry on, or reopen a finished one."""
        data_dir = self._find(key)
        run = data_dir and self._run(data_dir, "")
        if not run:
            raise ValueError("no such run")
        if run["here"] and run["state"] != "finished":
            raise ValueError("this run is already running here")
        if run["state"] == "external":
            raise ValueError("another process is driving this run: stop it there first")
        if old := self.live.pop(key, None):
            await old.ctl.stop()
            old.db.close()
        cfg, db = await asyncio.to_thread(fork.reload, data_dir)
        await self._drive(key, cfg, db, reopen=bool(run["finished_at"]))

    async def fork(self, key: str, at: str, name: str, changes: str) -> str:
        """Start a new run from one of this run's checkpoints. `changes` is one key=value per line."""
        data_dir = self._find(key)
        if not data_dir:
            raise ValueError("no such run")
        overrides = dict(parse_override(line) for line in changes.splitlines() if line.strip())
        new = await asyncio.to_thread(fork.fork, data_dir, at, name, overrides)
        cfg, db = await asyncio.to_thread(fork.reload, new)
        await self._drive(key_of(new), cfg, db)
        return key_of(new)

    async def stop(self, key: str) -> None:
        live = self.live.get(key)
        if not live or not live.active:
            raise ValueError("this run is not running here")
        await live.ctl.stop()
        live.db.x("UPDATE agents SET state='idle' WHERE state='running'")
        live.active = False
        self._touched[key] = time.time()

    async def close(self) -> None:
        for live in self.live.values():
            if live.active:
                await live.ctl.stop()


def create_hub(hub: Hub):
    """The ASGI app: the projects page and its API, with every opened run mounted under /r/<key>/."""

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        yield
        await hub.close()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None)

    @app.exception_handler(ValueError)
    async def bad_request(_, exc: ValueError):
        return JSONResponse({"detail": str(exc)}, status_code=400)

    def operator(authorization: str = Header("")) -> None:
        if not secrets.compare_digest(authorization.removeprefix("Bearer ").strip(), hub.token):
            raise HTTPException(401, "missing or invalid token")

    links = Links()

    @app.post("/api/hub/link", dependencies=[Depends(operator)])
    def link():
        return {"code": links.make()}

    @app.post("/api/hub/exchange")
    def exchange(body: dict = Body(...)):
        if not links.take(str(body.get("code", ""))):
            raise HTTPException(401, "this link was used or has expired")
        return {"token": hub.token}

    @app.get("/", response_class=HTMLResponse)
    async def page():
        return PAGE.read_text()

    @app.get("/api/hub/projects", dependencies=[Depends(operator)])
    def projects():
        return hub.projects()

    @app.post("/api/hub/projects", dependencies=[Depends(operator)])
    def add(body: dict = Body(...)):
        return {"id": hub.add(body["path"])}

    @app.post("/api/hub/projects/{project}/remove", dependencies=[Depends(operator)])
    def remove(project: str):
        hub.remove(project)
        return {"ok": True}

    @app.get("/api/hub/projects/{project}/studies/{name}", dependencies=[Depends(operator)])
    def study(project: str, name: str):
        return HTMLResponse(hub.study_report(project, name))

    @app.post("/api/hub/runs", dependencies=[Depends(operator)])
    async def start(body: dict = Body(...)):
        return {"key": await hub.start(body["project"], body["config"], body.get("name", "").strip())}

    @app.post("/api/hub/runs/{key}/fork", dependencies=[Depends(operator)])
    async def fork_run(key: str, body: dict = Body(...)):
        at, name = str(body.get("checkpoint") or "latest"), str(body.get("name") or "").strip()
        return {"key": await hub.fork(key, at, name, str(body.get("set") or ""))}

    @app.post("/api/hub/runs/{key}/{action}", dependencies=[Depends(operator)])
    async def act(key: str, action: str):
        if action not in ("resume", "stop"):
            raise HTTPException(404)
        await (hub.resume(key) if action == "resume" else hub.stop(key))
        return {"ok": True}

    async def refuse(scope, receive, send, detail: str, status: int):
        """Answer without passing the request on. Its body is read first: closing the connection
        with a body unread resets it, and the client then fails reading the answer."""
        while (await receive()).get("more_body"):
            pass
        return await JSONResponse({"detail": detail}, status_code=status)(scope, receive, send)

    async def dispatch(scope, receive, send):
        if scope["type"] != "http" or not scope["path"].startswith("/r/"):
            return await app(scope, receive, send)
        key, _, rest = scope["path"][3:].partition("/")
        try:
            live = hub.live.get(key) or await asyncio.to_thread(hub.view, key)
        except (ValueError, OSError, sqlite3.Error) as e:
            return await refuse(scope, receive, send, str(e), 400)
        if not live:
            return await refuse(scope, receive, send, "no such run", 404)
        if not live.active and scope["method"] not in ("GET", "HEAD"):
            return await refuse(
                scope, receive, send, "This run is open for viewing only: resume it to change it.", 409
            )
        # The hub's operator is the operator of every run it serves.
        mine, run = f"Bearer {hub.token}".encode(), f"Bearer {live.db.operator_token()}".encode()
        headers = [(k, run if k == b"authorization" and v == mine else v) for k, v in scope["headers"]]
        path = "/" + rest
        await live.app({**scope, "path": path, "raw_path": path.encode(), "headers": headers}, receive, send)

    return dispatch


def serve(folders: list[str], host: str, port: int) -> None:
    import uvicorn

    hub = Hub(Path(os.environ.get("SWARM_HOME", Path.home() / ".swarm")), f"http://{host}:{port}")
    for folder in folders:
        hub.add(folder)
    print(f"projects: {len(hub.folders)}")
    print(f"open:     {hub.url}/#token={hub.token}", flush=True)
    uvicorn.run(create_hub(hub), host=host, port=port, log_level="warning")
