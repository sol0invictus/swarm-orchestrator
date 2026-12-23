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
import subprocess
import threading
import tomllib
import urllib.error
import urllib.request
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

from fastapi import Body, Depends, FastAPI, Header, HTTPException
from fastapi.responses import HTMLResponse, JSONResponse

from . import fork, hubconfig, lock, private
from .config import NAME, Config, load, parse_override
from .controller import Controller
from .db import DB, OPERATOR_FILE, TOTALS, check_version
from .live import LINK_SECONDS, Links
from .mergeq import git
from .runproc import Children, forward, local_only
from .server import create_app

PAGE = Path(__file__).with_name("hub.html")


def key_of(path: Path) -> str:
    return hashlib.sha1(str(path.resolve()).encode()).hexdigest()[:10]


@dataclass
class Live:
    cfg: Config
    db: DB
    ctl: Controller
    app: FastAPI


def _summary(data_dir: Path) -> dict:
    con = sqlite3.connect(data_dir / "swarm.db", timeout=5)
    try:
        check_version(con.execute("PRAGMA user_version").fetchone()[0])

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


def run_dirs(folder: Path) -> list[tuple[Path, str]]:
    """(data dir, study name or '') for every run in the project."""
    root = folder / ".swarm"
    found = [(db.parent, "") for db in root.glob("*/swarm.db")]
    found += [(db.parent, db.parent.parent.name) for db in root.glob("studies/*/*/swarm.db")]
    return found


class Hub:
    def __init__(self, home: Path, url: str):
        self.file, self.url = private.folder(home) / "hub.json", url
        private.tighten(self.file, home / "hub.log")
        saved = json.loads(self.file.read_text()) if self.file.exists() else {}
        self.token: str = saved.get("token") or secrets.token_urlsafe(24)
        found = (str(Path(f).expanduser().resolve()) for f in saved.get("projects", []))
        self.folders: list[str] = list(dict.fromkeys(found))  # one entry per folder, however it was written
        self.live: dict[str, Live] = {}  # runs opened for viewing
        self.children = Children()  # runs this hub drives, each in a process of its own
        self.studies: dict[tuple[str, str], subprocess.Popen] = {}  # (project, study) started here
        self._cache: dict[str, tuple[float, dict]] = {}
        self._lock = threading.Lock()
        # One-time link codes: under "" those for the hub's page, under a run's key those for that run.
        self.links: dict[str, Links] = {"": Links()}
        self._save()

    def _save(self) -> None:
        saved = {
            "token": self.token,
            "projects": self.folders,
            "url": self.url,
        }  # url: where `swarm mcp` finds us
        private.write(self.file, json.dumps(saved, indent=1))

    def rotate(self) -> None:
        """A new token: the old one opens nothing from now on."""
        self.token = secrets.token_urlsafe(24)
        self._save()

    def link(self, run: str = "") -> str:
        """A one-time code for the hub's page, or for one run's dashboard only."""
        if run and not self._find(run):
            raise ValueError("no such run")
        return self.links.setdefault(run, Links()).make()

    def exchange(self, code: str, run: str = "") -> str:
        """The token a one-time code stands for: the hub's, or the operator's token of its one run."""
        links = self.links.get(run)
        if not (links and links.take(code)):
            raise PermissionError("this link was used or has expired")
        if run and not (token := self.run_token(run)):
            raise ValueError("this run has no operator token yet: start it first")
        return token if run else self.token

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

    def _run(self, data_dir: Path, study: str) -> dict | None:
        key = key_of(data_dir)
        files = [data_dir / "swarm.db", data_dir / "swarm.db-wal"]
        changed = max(f.stat().st_mtime for f in files if f.exists())
        cached = self._cache.get(key)
        if not cached or cached[0] != changed:
            try:
                cached = self._cache[key] = (changed, _summary(data_dir))
            except (sqlite3.Error, ValueError):
                return None  # not a run database, or one that a newer agent-swarm wrote
        run = {**cached[1], "key": key, "study": study, "path": str(data_dir)}
        here = self.children.alive(key)
        if run["finished_at"]:
            run["state"] = "finished"
        elif here:
            run["state"] = "running"
        else:  # not ours: either another process is driving it, or nothing is
            run["state"] = "external" if lock.holder(data_dir) else "stopped"
        run["here"] = here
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
                        "running": self._studying(key_of(folder), name),
                    })  # fmt: skip
                elif "agents" in raw:
                    configs.append({
                        "file": file.name, "name": raw.get("run", {}).get("name", "swarm"),
                        "agents": sum(a.get("count", 1) for a in raw["agents"]),
                    })  # fmt: skip
            runs = [r for d, s in run_dirs(folder) if (r := self._run(d, s))]
            runs.sort(key=lambda r: -r["started_at"])
            out.append({
                "id": key_of(folder), "name": folder.name, "path": str(folder), "missing": not folder.is_dir(),
                "configs": configs, "studies": studies, "runs": runs,
            })  # fmt: skip
        return out

    def _studying(self, project: str, name: str) -> bool:
        if proc := self.studies.get((project, name)):
            return proc.poll() is None  # ours: reaped here, so a finished one is not mistaken for a live pid
        return hubconfig.study_alive(self._folder(project), name)

    def file_text(self, project: str, file: str) -> str:
        path = hubconfig.path_of(self._folder(project), file)
        if not path.is_file():
            raise ValueError(f"no {file} in this project")
        return path.read_text()

    async def save_file(self, project: str, file: str, text: str, new: bool = False, goal: str = "",
                        harness: str = "claude", model: str = "") -> str:  # fmt: skip
        """Write a config or study of the project, checked first. A new one comes from `text`, or from
        the planner when there is a `goal`, or is the starter config. Returns "config" or "study"."""
        folder = self._folder(project)
        if goal:
            if not new:
                raise ValueError("a goal makes a new config; it does not change one")
            await asyncio.to_thread(hubconfig.plan, folder, file, goal, harness, model)
            path = hubconfig.path_of(folder, file)
            try:
                return hubconfig.check(folder, path.read_text())
            except ValueError:
                path.unlink()  # a refusal writes nothing
                raise
        if not (text or new):
            raise ValueError("an edit needs the new text")
        return await asyncio.to_thread(hubconfig.save, folder, file, text or hubconfig.STARTER, new)

    def start_study(self, project: str, file: str) -> None:
        folder = self._folder(project)
        text = self.file_text(project, file)
        if hubconfig.check(folder, text) != "study":
            raise ValueError(f"{file} is a run config: start it as a run")
        name = tomllib.loads(text)["study"]["name"]
        if self._studying(project, name):
            raise ValueError(f"study {name} is already running")
        self.studies[(project, name)] = hubconfig.spawn_study(folder, file, name)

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
            for data_dir, _ in run_dirs(Path(f)):
                if key_of(data_dir) == key:
                    return data_dir
        return None

    def driving(self, key: str) -> bool:
        data_dir = self._find(key)
        run = data_dir and self._run(data_dir, "")
        return bool(run and run["here"])

    def run_token(self, key: str) -> str:
        """The operator's token of a run this hub drives, once the run has made one."""
        file = (self._find(key) or Path()) / OPERATOR_FILE
        return file.read_text().strip() if file.is_file() else ""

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
            self.live[key] = Live(cfg, db, ctl, create_app(cfg, db, ctl))
            return self.live[key]

    async def _drive(self, key: str, data_dir: Path, *args: str) -> None:
        if view := self.live.pop(key, None):
            view.db.close()
        self.children.spawn(key, data_dir, *args)
        await self.children.ready(key)

    async def start(self, project: str, config: str, name: str) -> str:
        folder = self._folder(project)
        if Path(config).name != config or not (folder / config).is_file():
            raise ValueError("no such config in this project")
        cfg = await asyncio.to_thread(load, folder / config, {"run.name": name} if name else {})
        if (cfg.data_dir / "swarm.db").exists():
            raise ValueError(
                f"this project already has a run named {cfg.run.name}: give this one another name"
            )
        cfg.data_dir.mkdir(parents=True, mode=0o700)
        DB(cfg.data_dir / "swarm.db").close()  # the run exists from now on: its name is taken
        key = key_of(cfg.data_dir)
        await self._drive(key, cfg.data_dir, str(folder / config), "--set", f"run.name={cfg.run.name}")
        return key

    async def resume(self, key: str, restart: bool = False, reopen: bool = False) -> None:
        """Take over a stopped run and carry on, or reopen a finished one. A restart first stops
        the run if it is running here: either way it continues on the code installed now."""
        data_dir = self._find(key)
        if not data_dir:
            raise ValueError("no such run")
        if not (run := self._run(data_dir, "")):
            DB(data_dir / "swarm.db").close()  # raises when a newer agent-swarm wrote it
            raise ValueError("no such run")
        if run["state"] == "external":
            raise ValueError(
                f"another process ({lock.holder(data_dir)}) is driving this run: stop it there first"
            )
        if restart and run["finished_at"] and not reopen:
            raise ValueError("this run is finished: restart it with reopen to let it continue")
        if run["here"] and not (restart or run["finished_at"]):
            raise ValueError("this run is already running here")
        await self.stop(key, quiet=True)
        if run["finished_at"]:
            db = DB(data_dir / "swarm.db")
            db.x("DELETE FROM meta WHERE key IN ('finished_at', 'finish_reason')")
            db.close()
        await self._drive(key, data_dir, str(data_dir))

    async def fork(self, key: str, at: str, name: str, changes: str) -> str:
        """Start a new run from one of this run's checkpoints. `changes` is one key=value per line."""
        data_dir = self._find(key)
        if not data_dir:
            raise ValueError("no such run")
        overrides = dict(parse_override(line) for line in changes.splitlines() if line.strip())
        new = await asyncio.to_thread(fork.fork, data_dir, at, name, overrides)
        await self._drive(key_of(new), new, str(new))
        return key_of(new)

    async def stop(self, key: str, quiet: bool = False) -> None:
        if not self.children.alive(key):
            if quiet:
                return
            raise ValueError("this run is not running here")
        await self.children.stop(key)
        data_dir = self._find(key)
        if data_dir:
            db = DB(data_dir / "swarm.db")
            db.x("UPDATE agents SET state='idle' WHERE state='running'")
            db.close()

    async def close(self) -> None:
        await self.children.close()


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

    @app.post("/api/hub/link", dependencies=[Depends(operator)])
    def link(body: dict = Body(default={})):
        return {"code": hub.link(str(body.get("run") or ""))}

    @app.post("/api/hub/exchange")
    def exchange(body: dict = Body(...)):
        try:
            return {"token": hub.exchange(str(body.get("code", "")), str(body.get("run") or ""))}
        except PermissionError as e:
            raise HTTPException(401, str(e)) from None

    @app.post("/api/hub/rotate", dependencies=[Depends(operator)])
    def rotate():
        hub.rotate()
        return {"ok": True}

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

    @app.get("/api/hub/projects/{project}/files/{file}", dependencies=[Depends(operator)])
    def read_file(project: str, file: str):
        return {"text": hub.file_text(project, file)}

    @app.post("/api/hub/projects/{project}/files/{file}", dependencies=[Depends(operator)])
    async def write_file(project: str, file: str, body: dict = Body(...)):
        kind = await hub.save_file(
            project, file, str(body.get("text") or ""), bool(body.get("new")), str(body.get("goal") or ""),
            str(body.get("harness") or "claude"), str(body.get("model") or ""),
        )  # fmt: skip
        return {"kind": kind}

    @app.post("/api/hub/studies", dependencies=[Depends(operator)])
    def start_study(body: dict = Body(...)):
        hub.start_study(body["project"], body["file"])
        return {"ok": True}

    @app.post("/api/hub/runs", dependencies=[Depends(operator)])
    async def start(body: dict = Body(...)):
        return {"key": await hub.start(body["project"], body["config"], body.get("name", "").strip())}

    @app.post("/api/hub/runs/{key}/fork", dependencies=[Depends(operator)])
    async def fork_run(key: str, body: dict = Body(...)):
        at, name = str(body.get("checkpoint") or "latest"), str(body.get("name") or "").strip()
        return {"key": await hub.fork(key, at, name, str(body.get("set") or ""))}

    @app.post("/api/hub/runs/{key}/restart", dependencies=[Depends(operator)])
    async def restart(key: str, body: dict = Body(...)):
        await hub.resume(key, restart=True, reopen=bool(body.get("reopen")))
        return {"ok": True}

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
        if await asyncio.to_thread(hub.driving, key):
            return await forward(
                scope, receive, send, hub.children.urls[key], "/" + rest, hub.run_token(key), hub.token
            )
        try:
            live = hub.live.get(key) or await asyncio.to_thread(hub.view, key)
        except (ValueError, OSError, sqlite3.Error) as e:
            return await refuse(scope, receive, send, str(e), 400)
        if not live:
            return await refuse(scope, receive, send, "no such run", 404)
        if scope["method"] not in ("GET", "HEAD"):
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

    hub = Hub(home(), f"http://{host}:{port}")
    for folder in folders:
        hub.add(folder)
    print(f"projects: {len(hub.folders)}")
    print(
        f"open:     {hub.url}/#code={hub.link()}  (one use, {LINK_SECONDS}s; another: swarm link)", flush=True
    )
    uvicorn.run(local_only(create_hub(hub), host, port), host=host, port=port, log_level="warning")


def home() -> Path:
    return Path(os.environ.get("SWARM_HOME", Path.home() / ".swarm"))


def rotate() -> str:
    """Replace the hub's token, in the running hub when there is one (the old token stops working at
    once), else in hub.json. Returns what to tell the operator."""
    file = home() / "hub.json"
    saved = json.loads(file.read_text()) if file.exists() else {}
    old, url = saved.get("token", ""), saved.get("url") or "http://127.0.0.1:8700"
    req = urllib.request.Request(
        f"{url}/api/hub/rotate", method="POST", headers={"Authorization": f"Bearer {old}"}
    )
    try:
        urllib.request.urlopen(req, timeout=10).close()
        where = f"the hub at {url} uses the new token now"
    except urllib.error.HTTPError as e:
        raise ValueError(f"the hub at {url} refused: {e.reason}") from None
    except OSError:
        Hub(home(), url).rotate()
        where = "the hub is not running; it uses the new token when it starts"
    lines = [f"rotated: {where}. Open its page again with `swarm link`."]
    log = home() / "hub.log"
    if old and log.is_file() and old in log.read_text(errors="replace"):
        lines.append(f"{log} holds the old token in clear (an older agent-swarm printed it there): it opens "
                     "nothing now, but delete the file if others may have read it.")  # fmt: skip
    return "\n".join(lines)
