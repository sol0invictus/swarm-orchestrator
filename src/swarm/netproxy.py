"""A forward proxy that lets sandboxed agents reach only the hosts the operator named (`sandbox.network = "model"`).

The OS sandbox lets an agent connect to the swarm API and to this proxy and to nothing else, so a
connection to any other host fails, whatever the agent runs. Only CONNECT (https) is served. A tunnel
that carries nothing either way for IDLE_SECONDS is closed, and at most MAX_TUNNELS are open at once,
so stuck or runaway agents cannot hold the driver's sockets."""

import asyncio
import time

IDLE_SECONDS = 600.0  # a model's answer can stream for minutes, but not with nothing sent at all
HEAD_SECONDS = 10.0  # the CONNECT line and its headers must arrive within this
MAX_TUNNELS = 64


def allowed(host: str, allow: list[str]) -> bool:
    """`host` is one of the names, or a subdomain of one."""
    host = host.lower().rstrip(".")
    return any(host == a or host.endswith("." + a) for a in (n.lower() for n in allow))


async def _pipe(src: asyncio.StreamReader, dst: asyncio.StreamWriter, last: list[float]) -> None:
    """Copy until either end closes or the tunnel has been idle (`last` is shared by both directions)."""
    try:
        while (left := last[0] + IDLE_SECONDS - time.monotonic()) > 0:
            try:
                data = await asyncio.wait_for(src.read(65536), left)
            except TimeoutError:
                continue  # the other direction may have moved meanwhile
            if not data:
                break
            last[0] = time.monotonic()
            dst.write(data)
            await dst.drain()
    except OSError:
        pass
    finally:
        dst.close()


def _answer(w: asyncio.StreamWriter, status: str) -> None:
    w.write(f"HTTP/1.1 {status}\r\nContent-Length: 0\r\n\r\n".encode())
    w.close()


async def _handle(allow: list[str], r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
    try:
        async with asyncio.timeout(HEAD_SECONDS):
            line = (await r.readline()).decode(errors="replace").split()
            while (await r.readline()).strip():  # the rest of the request's headers
                pass
    except (TimeoutError, ValueError, OSError):
        return w.close()
    host, _, port = (line[1] if len(line) > 1 else "").rpartition(":")
    if line[:1] != ["CONNECT"] or not port.isdigit() or not allowed(host, allow):
        return _answer(w, "403 Forbidden")
    try:
        up_r, up_w = await asyncio.open_connection(host, int(port))
    except OSError:
        return _answer(w, "502 Bad Gateway")
    w.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
    last = [time.monotonic()]
    await asyncio.gather(_pipe(r, up_w, last), _pipe(up_r, w, last))


async def serve(allow: list[str]) -> asyncio.Server:
    """Listen on a free port of this machine's loopback address."""
    open_now = 0

    async def handle(r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        nonlocal open_now
        if open_now >= MAX_TUNNELS:
            return _answer(w, "503 Service Unavailable")
        open_now += 1
        try:
            await _handle(allow, r, w)
        finally:
            open_now -= 1

    return await asyncio.start_server(handle, "127.0.0.1", 0)
