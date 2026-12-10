"""`swarm serve <config>` for the operator; every other command is used by agents (and works for
the operator too) through SWARM_URL and SWARM_TOKEN."""

import argparse
import json
import logging
import os
import sys
import urllib.error
import urllib.parse
import urllib.request


def api(method: str, path: str, body: dict | None = None):
    try:
        url, token = os.environ["SWARM_URL"] + path, os.environ["SWARM_TOKEN"]
    except KeyError as e:
        sys.exit(f"swarm: {e.args[0]} is not set")
    req = urllib.request.Request(
        url,
        method=method,
        data=None if body is None else json.dumps(body).encode(),
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        try:
            detail = json.load(e).get("detail")
        except ValueError:
            detail = e.reason
        sys.exit(f"swarm: {detail}")
    except urllib.error.URLError as e:
        sys.exit(f"swarm: cannot reach the board at {url}: {e.reason}")


def show(messages: list[dict]) -> None:
    for m in messages:
        thread = f" (thread {m['thread']})" if m["thread"] else ""
        print(f"[{m['id']}]{thread} {m['author']}: {m['body']}")
    if not messages:
        print("(no messages)")


def serve(path: str) -> None:
    import uvicorn

    from .config import ConfigError, load
    from .controller import Controller, SwarmError
    from .db import DB
    from .server import create_app

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        cfg = load(path)
        cfg.data_dir.mkdir(parents=True, exist_ok=True)
        db = DB(cfg.data_dir / "swarm.db")
        ctl = Controller(cfg, db)
        ctl.setup()
    except (ConfigError, SwarmError, OSError) as e:
        sys.exit(f"swarm: {e}")
    print(f"run:       {cfg.run.name} ({len(cfg.agents)} agents)")
    print(f"data:      {cfg.data_dir}")
    print(f"merges to: {cfg.integration_branch} in {cfg.run.repo}")
    print(f"dashboard: {ctl.url}/#token={db.meta('operator_token')}", flush=True)
    uvicorn.run(create_app(cfg, db, ctl), host=cfg.run.host, port=cfg.run.port, log_level="warning")


def main() -> None:
    ap = argparse.ArgumentParser(prog="swarm")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("serve", help="start the controller, board and dashboard").add_argument("config")
    p = sub.add_parser("read", help="recent messages in a channel")
    p.add_argument("channel")
    p.add_argument("-n", type=int, default=20)
    p = sub.add_parser("post", help="post to a channel")
    p.add_argument("channel")
    p.add_argument("text")
    p.add_argument("--thread", type=int)
    p = sub.add_parser("dm", help="send a direct message")
    p.add_argument("to")
    p.add_argument("text")
    sub.add_parser("search", help="search the board").add_argument("text")
    sub.add_parser("tasks", help="list tasks")
    sub.add_parser("claim", help="claim an open task").add_argument("id", type=int)
    sub.add_parser("done", help="mark your task done").add_argument("id", type=int)
    sub.add_parser("submit", help="send your branch to the merge queue").add_argument("title")
    a = ap.parse_args()

    if a.cmd == "serve":
        serve(a.config)
    elif a.cmd == "read":
        show(api("GET", f"/api/messages?channel={urllib.parse.quote(a.channel.lstrip('#'))}&limit={a.n}"))
    elif a.cmd == "post":
        r = api(
            "POST", "/api/messages", {"channel": a.channel.lstrip("#"), "body": a.text, "thread": a.thread}
        )
        print(f"posted as message {r['id']}")
    elif a.cmd == "dm":
        r = api("POST", "/api/dm", {"to": a.to.lstrip("@"), "body": a.text})
        print(f"sent as message {r['id']}")
    elif a.cmd == "search":
        for m in api("GET", f"/api/search?q={urllib.parse.quote(a.text)}"):
            print(f"#{m['channel']} [{m['id']}] {m['author']}: {m['body']}")
    elif a.cmd == "tasks":
        for t in api("GET", "/api/tasks"):
            owner = f" ({t['owner']})" if t["owner"] else ""
            lane = f" [{t['lane']}]" if t["lane"] else ""
            print(
                f"#{t['id']} {t['status']}{owner}{lane}: {t['title']}"
                + (f"\n    {t['body']}" if t["body"] else "")
            )
    elif a.cmd in ("claim", "done"):
        api("POST", f"/api/tasks/{a.id}/{a.cmd}")
        print(f"task {a.id}: {'claimed' if a.cmd == 'claim' else 'done'}")
    elif a.cmd == "submit":
        r = api("POST", "/api/submit", {"title": a.title})
        print(f"submission {r['id']} is {r['status'].replace('_', ' ')}. You will be told the result.")
        if r["warning"]:
            print(f"warning: {r['warning']}")


if __name__ == "__main__":
    main()
