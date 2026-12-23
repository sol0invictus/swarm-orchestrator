"""What the `swarm` command shares: the agent API client, message printing, and starting or reading a run."""

import json
import logging
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path


def api(method: str, path: str, body: dict | None = None, raw: bool = False):
    try:
        url, token = os.environ["SWARM_URL"] + path, os.environ["SWARM_TOKEN"]
    except KeyError as e:
        sys.exit(f"swarm: {e.args[0]} is not set")
    req = urllib.request.Request(
        url, method=method, data=None if body is None else json.dumps(body).encode(),
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
    )  # fmt: skip
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.read().decode() if raw else json.load(r)
    except urllib.error.HTTPError as e:
        try:
            detail = json.load(e).get("detail")
        except ValueError:
            detail = e.reason
        sys.exit(f"swarm: {detail}")
    except urllib.error.URLError as e:
        sys.exit(f"swarm: cannot reach the controller at {url}: {e.reason}")


def show(messages: list[dict]) -> None:
    for m in messages:
        thread = f" (thread {m['thread']})" if m["thread"] else ""
        ask = (
            f" ({m['kind']}{(', answered' if m['answered'] else ', open') if m.get('ask') else ''})"
            if m["kind"]
            else ""
        )
        print(f"[{m['id']}]{thread}{ask}{' (pinned)' if m['pinned'] else ''} {m['author']}: {m['body']}")
    if not messages:
        print("(no messages)")


# ---- operator commands -----------------------------------------------------------------


def _load(a):
    """(config, database) for `serve` and `run`: from a config file, or from an existing run's folder."""
    from . import fork
    from .config import load, parse_override
    from .db import DB

    overrides = dict(parse_override(s) for s in a.set or [])
    if (Path(a.config) / "swarm.db").exists():  # a run's data directory, e.g. a fork: carry on with it
        if a.data_dir:
            raise ValueError("--data-dir applies to a config file, not to an existing run")
        return fork.reload(Path(a.config).resolve(), overrides)
    cfg = load(a.config, overrides, a.data_dir)
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    return cfg, DB(cfg.data_dir / "swarm.db")


def open_run(target: str):
    """A run's database, given its data directory or its config file."""
    from .config import load
    from .db import DB, SchemaError

    path = Path(target)
    data_dir = path if (path / "swarm.db").exists() else load(path).data_dir
    if not (data_dir / "swarm.db").exists():
        sys.exit(f"swarm: no run found at {data_dir}")
    try:
        return DB(data_dir / "swarm.db"), data_dir
    except SchemaError as e:
        sys.exit(f"swarm: {e}")


def serve(a, headless: bool) -> None:
    import uvicorn

    from .controller import Controller
    from .metrics import write_report
    from .server import create_app

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        cfg, db = _load(a)
        cfg.run.stop_when = cfg.run.stop_when or (
            "quiescent" if headless or getattr(a, "end_when_quiet", False) else "never"
        )
        ctl = Controller(cfg, db)
        ctl.setup()
    except (ValueError, OSError) as e:
        sys.exit(f"swarm: {e}")
    server = uvicorn.Server(
        uvicorn.Config(create_app(cfg, db, ctl), host=cfg.run.host, port=cfg.run.port, log_level="warning")
    )
    if headless:
        ctl.on_finish = lambda: setattr(server, "should_exit", True)
    print(f"run:       {cfg.run.name} ({len(ctl.specs)} agents)")
    print(f"data:      {cfg.data_dir}")
    print(f"merges to: {cfg.integration_branch} in {cfg.run.repo}")
    print(f"dashboard: {ctl.url}/#token={db.operator_token()}", flush=True)
    server.run()
    if headless:
        s = write_report(db, cfg.data_dir)["summary"]
        print(
            f"finished ({s['finish_reason'] or 'interrupted'}): {s['merged']} merged, {s['rejected']} rejected, "
            f"{s['turns']} turns, {s['tokens_in'] + s['tokens_out']:,} tokens, eval {s['eval_final']}"
        )
        print(f"report:    {cfg.data_dir / 'report.html'}")


def status(target: str) -> None:
    db, data_dir = open_run(target)
    from .metrics import compute

    s = compute(db)["summary"]
    state = f"finished ({s['finish_reason']})" if s["finish_reason"] else "not finished"
    print(f"{db.meta('run_name')}: {state}, {s['duration_minutes']:.1f} min, data in {data_dir}")
    for key in ("agents", "turns", "tokens_in", "tokens_out", "usd", "submissions", "merged", "rejected",
                "tasks", "tasks_done", "messages", "eval_first", "eval_final", "incidents"):  # fmt: skip
        print(
            f"  {key:<14} {s[key]}"
            + (f" (estimated: {s['usd_estimated']:.4f})" if key == "usd" and s["usd_estimated"] else "")
        )
    for e in compute(db)["verify_evidence"][:5]:
        print(f"  verify run     exit {e['rc']} on {e['sha'][:10]} by {e['agent']}: {e['cmd']}")
    for r in db.q(
        "SELECT CASE WHEN hold!='' THEN hold ELSE state END AS st, COUNT(*) AS n FROM agents GROUP BY st"
    ):
        print(f"  agents {r['st']:<10} {r['n']}")


# ---- entry point -----------------------------------------------------------------------
