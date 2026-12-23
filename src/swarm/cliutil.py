"""What the `swarm` command shares: the agent API client, message printing, and starting or reading a run."""

import json
import os
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from .errors import SwarmError

INTERRUPTED = 130  # the exit code of `swarm run` stopped by Ctrl-C, as a shell reports SIGINT
EXIT_CODES = """exit codes:
  0    done; for `swarm run`, the run reached its goal (quiescent, tasks_done or verified)
  1    refused or failed, with one line saying why; for `swarm run`, finished without its goal
  2    wrong usage; for `swarm wait`, it timed out
  3    `swarm wait`: the event cannot happen, the run is stopped or finished
  70   a bug in the swarm: run again with SWARM_DEBUG=1 for the traceback
  130  interrupted (Ctrl-C)

logging goes to stderr at INFO; -v or SWARM_LOG=DEBUG for more, SWARM_LOG=WARNING for less."""


def api(method: str, path: str, body: dict | None = None, raw: bool = False, slow: bool = False):
    """One call to the run's API as the agent of this environment. `slow` is for a call the server
    answers only after a bounded command (a submit's preflight, `verify --run`): the client waits for
    that bound, SWARM_GATE_SECONDS, and a minute more. Every failure is a SwarmError of one line."""
    try:
        url, token = os.environ["SWARM_URL"] + path, os.environ["SWARM_TOKEN"]
    except KeyError as e:
        raise SwarmError(f"{e.args[0]} is not set: this command is for an agent in a run") from None
    req = urllib.request.Request(
        url, method=method, data=None if body is None else json.dumps(body).encode(),
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
    )  # fmt: skip
    gate = float(os.environ.get("SWARM_GATE_SECONDS") or 15 * 60)
    unsure = SwarmError(
        f"the controller at {url} did not answer in time; the {method} may still have gone through. "
        "Check with `swarm submissions` or `swarm tasks` before you try again"
    )
    try:
        with urllib.request.urlopen(req, timeout=(gate + 60 if gate else None) if slow else 60) as r:
            return r.read().decode() if raw else json.load(r)
    except urllib.error.HTTPError as e:
        try:
            detail = json.load(e).get("detail")
        except ValueError:
            detail = e.reason
        raise SwarmError(str(detail)) from None
    except urllib.error.URLError as e:
        if isinstance(e.reason, TimeoutError):
            raise unsure from None
        raise SwarmError(f"cannot reach the controller at {url}: {e.reason}") from None
    except TimeoutError:
        raise unsure from None
    except OSError as e:  # the connection broke after the request was sent
        raise SwarmError(f"{unsure} ({e})") from None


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
            raise SwarmError("--data-dir applies to a config file, not to an existing run")
        return fork.reload(Path(a.config).resolve(), overrides)
    from . import private

    cfg = load(a.config, overrides, a.data_dir)
    return cfg, DB(private.folder(cfg.data_dir) / "swarm.db")


def open_run(target: str):
    """A run's database, given anything that names a run (see runref)."""
    from . import runref
    from .db import DB

    found = runref.data_dir(target) or runref.local(target)
    return DB(found / "swarm.db"), found


def serve(a, headless: bool) -> int:
    """Run the swarm with its dashboard until it finishes (headless) or is stopped. The exit code: 0
    when a headless run reached a goal (quiescent, tasks_done, verified), 130 when it was interrupted,
    else 1."""
    import uvicorn

    from .controller import Controller
    from .live import LINK_SECONDS
    from .metrics import write_report
    from .runend import GOALS
    from .runproc import local_only
    from .server import create_app

    cfg, db = _load(a)
    cfg.run.stop_when = cfg.run.stop_when or (
        "quiescent" if headless or getattr(a, "end_when_quiet", False) else "never"
    )
    ctl = Controller(cfg, db)
    ctl.setup()
    app = create_app(cfg, db, ctl)
    guarded = local_only(app, cfg.run.host, cfg.run.port, cfg.sandbox.host)  # containers use sandbox.host
    server = uvicorn.Server(
        uvicorn.Config(guarded, host=cfg.run.host, port=cfg.run.port, log_level="warning")
    )
    if headless:
        ctl.on_finish = lambda: setattr(server, "should_exit", True)
    print(f"run:       {cfg.run.name} ({len(ctl.specs)} agents)")
    print(f"data:      {cfg.data_dir}")
    print(f"merges to: {cfg.integration_branch} in {cfg.run.repo}")
    print(
        f"dashboard: {ctl.url}/#code={app.state.links.make()}  "
        f"(one use, {LINK_SECONDS}s; another: swarm link {cfg.data_dir})",
        flush=True,
    )
    try:
        server.run()
        interrupted = False
    except KeyboardInterrupt:  # uvicorn shuts down cleanly, then passes the Ctrl-C on
        interrupted = True
    if not headless:
        return INTERRUPTED if interrupted else 0
    s = write_report(db, cfg.data_dir)["summary"]
    reason = s["finish_reason"] or "interrupted"
    print(
        f"finished ({reason}): {s['merged']} merged, {s['rejected']} rejected, {s['turns']} turns, "
        f"{s['tokens_in'] + s['tokens_out']:,} tokens, eval {s['eval_final']}"
    )
    print(f"report:    {cfg.data_dir / 'report.html'}")
    return 0 if reason in GOALS else INTERRUPTED if interrupted else 1


def status(target: str) -> None:
    from .metrics import NotStarted, compute

    db, data_dir = open_run(target)
    try:
        m = compute(db)
    except NotStarted as e:
        print(f"{e}, data in {data_dir}")
        return
    s = m["summary"]
    state = f"finished ({s['finish_reason']})" if s["finish_reason"] else "not finished"
    print(f"{db.meta('run_name')}: {state}, {s['duration_minutes']:.1f} min, data in {data_dir}")
    for key in ("agents", "turns", "tokens_in", "tokens_out", "usd", "submissions", "merged", "rejected",
                "tasks", "tasks_done", "messages", "eval_first", "eval_final", "incidents"):  # fmt: skip
        value = (
            "unknown (no price for a model whose harness reports no cost)"
            if s[key] is None and key == "usd"
            else s[key]
        )
        print(
            f"  {key:<14} {value}"
            + (f" (estimated: {s['usd_estimated']:.4f})" if key == "usd" and s["usd_estimated"] else "")
        )
    for c in json.loads(db.meta("learned") or "{}").get("changes", []):
        print(f"  learned        {c['key']} {c['was']} -> {c['now']} ({c['state']})")
    for e in m["verify_evidence"][:5]:
        print(f"  verify run     exit {e['rc']} on {e['sha'][:10]} by {e['agent']}: {e['cmd']}")
    for r in db.q(
        "SELECT CASE WHEN hold!='' THEN hold ELSE state END AS st, COUNT(*) AS n FROM agents GROUP BY st"
    ):
        print(f"  agents {r['st']:<10} {r['n']}")


def resume(a) -> None:
    """`swarm resume <run> [agent|all]`: held agents work again. A stopped or finished run is started
    again only with --reopen, since that makes every agent work and spend again."""
    from . import mcp_server

    _, _, run = mcp_server.find(a.run)
    if run["state"] not in ("running", "external"):
        if not a.reopen:
            raise SwarmError(f"{a.run} is {run['state']}: `swarm resume {a.run} --reopen` starts it again")
        print(mcp_server.call("control_run", a.run, "resume"))
    print(mcp_server.call("control_agent", a.run, a.agent, "resume"))
