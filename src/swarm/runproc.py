"""A run the hub drives is a child process: `swarm serve` of the code installed now. Stopping it and
starting it again (`restart`) therefore moves the run onto new code without touching the hub or any
other run. The hub reaches the run's dashboard and API through `forward`. Both servers answer only
requests addressed to them by name (`local_only`)."""

import asyncio
import socket
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

from fastapi.responses import JSONResponse, Response

from . import private
from .db import DB
from .errors import SwarmError
from .lock import hold
from .proc import reap

START_SECONDS = 120  # a run sets up its worktrees before it answers
STOP_SECONDS = 30  # a run asked to stop gets this long to cut its agents off before it is killed
PASSED = ("content-type", "accept")  # the request headers worth passing on, besides the token
LOOPBACK = ("127.0.0.1", "localhost", "::1")
EVERYWHERE = ("0.0.0.0", "::", "")  # a server bound to every address is reached by names it cannot know


def reap_after(data_dir: Path) -> None:
    """End what a killed run left running (proc.reap), unless another driver has taken the run on."""
    try:
        lock = hold(data_dir)
    except SwarmError:
        return
    db = DB(data_dir / "swarm.db")
    try:
        reap(db)
    finally:
        db.close()
        lock.close()


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Children:
    def __init__(self):
        self.procs: dict[str, subprocess.Popen] = {}
        self.urls: dict[str, str] = {}
        self.dirs: dict[str, Path] = {}  # each run's data directory

    def alive(self, key: str) -> bool:
        return key in self.procs and self.procs[key].poll() is None

    def spawn(self, key: str, data_dir: Path, *args: str) -> None:
        """Start `swarm serve <args>` on a free port; its output goes to serve.log in the run's folder."""
        port = free_port()
        cmd = [
            sys.executable,
            "-m",
            "swarm.cli",
            "serve",
            "--end-when-quiet",
            *args,
            "--set",
            f"run.port={port}",
        ]
        with private.log(data_dir / "serve.log") as log:
            self.procs[key] = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=log, stderr=log)
        self.urls[key] = f"http://127.0.0.1:{port}"
        self.dirs[key] = data_dir

    async def ready(self, key: str) -> None:
        """Return when the run's server answers, or say why it did not start."""
        port = int(self.urls[key].rpartition(":")[2])
        for _ in range(START_SECONDS * 20):
            if not self.alive(key):
                raise ValueError("the run did not start: see serve.log in its folder")
            try:
                socket.create_connection(("127.0.0.1", port), timeout=1).close()
                return
            except OSError:
                await asyncio.sleep(0.05)
        raise ValueError("the run is not answering yet: see serve.log in its folder")

    async def stop(self, key: str) -> None:
        if not self.alive(key):
            return
        proc = self.procs[key]
        proc.terminate()
        try:
            await asyncio.wait_for(asyncio.to_thread(proc.wait), STOP_SECONDS)
        except TimeoutError:  # killed, it could not end its agents' turns: end them here
            proc.kill()
            await asyncio.to_thread(proc.wait)
            await asyncio.to_thread(reap_after, self.dirs[key])

    async def close(self) -> None:
        await asyncio.gather(*(self.stop(key) for key in list(self.procs)))


async def forward(scope, receive, send, base: str, path: str, token: str, hub_token: str) -> None:
    """Pass a request to the run's own server, as the run's operator when it came from the hub's."""
    body = b""
    while True:
        message = await receive()
        body += message.get("body", b"")
        if not message.get("more_body"):
            break
    headers = {
        k.decode(): v.decode() for k, v in scope["headers"] if k.decode() in (*PASSED, "authorization")
    }
    if headers.get("authorization") == f"Bearer {hub_token}":
        headers["authorization"] = f"Bearer {token}"
    query = scope["query_string"].decode()
    req = urllib.request.Request(
        f"{base}{path}" + (f"?{query}" if query else ""),
        method=scope["method"], data=body or None, headers=headers,
    )  # fmt: skip

    def call() -> Response:
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                return Response(r.read(), r.status, media_type=r.headers.get("content-type"))
        except urllib.error.HTTPError as e:
            return Response(e.read(), e.code, media_type=e.headers.get("content-type"))
        except OSError:
            return JSONResponse({"detail": "this run is starting or has just stopped: try again"}, 503)

    await (await asyncio.to_thread(call))(scope, receive, send)


def local_only(app, host: str, port: int, *names: str):
    """`app`, refusing (421) a request whose Host header is not this server: a loopback name, the address
    it is bound to, or one of `names`, with its port. A web page on another site that has pointed its
    own name at 127.0.0.1 (DNS rebinding) is thus refused. A server bound to every address answers all."""
    if host in EVERYWHERE:
        return app
    known = {f"[{h}]:{port}" if ":" in h else f"{h}:{port}" for h in (*LOOPBACK, host.lower(), *names)}

    async def guarded(scope, receive, send):
        if scope["type"] == "http" and dict(scope["headers"]).get(b"host", b"").decode().lower() not in known:
            while (await receive()).get("more_body"):
                pass  # read first: a connection closed with its body unread is reset
            return await JSONResponse({"detail": "this server does not answer to that name"}, 421)(
                scope, receive, send
            )
        return await app(scope, receive, send)

    return guarded
