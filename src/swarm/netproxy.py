"""A forward proxy that lets sandboxed agents reach only the hosts the operator named (`sandbox.network = "model"`).

The OS sandbox lets an agent connect to the swarm API and to this proxy and to nothing else, so a
connection to any other host fails, whatever the agent runs. Only CONNECT (https) is served."""

import asyncio


def allowed(host: str, allow: list[str]) -> bool:
    """`host` is one of the names, or a subdomain of one."""
    host = host.lower().rstrip(".")
    return any(host == a or host.endswith("." + a) for a in (n.lower() for n in allow))


async def _pipe(src: asyncio.StreamReader, dst: asyncio.StreamWriter) -> None:
    try:
        while data := await src.read(65536):
            dst.write(data)
            await dst.drain()
    except OSError:
        pass
    finally:
        dst.close()


async def _handle(allow: list[str], r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
    line = (await r.readline()).decode(errors="replace").split()
    while (await r.readline()).strip():  # the rest of the request's headers
        pass
    host, _, port = (line[1] if len(line) > 1 else "").rpartition(":")
    if line[:1] != ["CONNECT"] or not port.isdigit() or not allowed(host, allow):
        w.write(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
        return w.close()
    try:
        up_r, up_w = await asyncio.open_connection(host, int(port))
    except OSError:
        w.write(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\n\r\n")
        return w.close()
    w.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
    await asyncio.gather(_pipe(r, up_w), _pipe(up_r, w))


async def serve(allow: list[str]) -> asyncio.Server:
    """Listen on a free port of this machine's loopback address."""
    return await asyncio.start_server(lambda r, w: _handle(allow, r, w), "127.0.0.1", 0)
