"""The `swarm` command.

Operator:  plan, go, serve, run, hub, mcp, wait, set, link, mods, status, report, export, checkpoints, fork,
           study, judge
Agents:    read, post, dm, reply, accept, decline, digest, recall, remember, fact, facts, search, agents, record,
           org, report-to, hire, fire, tasks, task-add, assign, claim, done, submit, withdraw, reviews, diff,
           approve, reject, verify   (through SWARM_URL and SWARM_TOKEN, which the controller sets)
"""

import argparse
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


def _open(target: str):
    """A run's database, given its data directory or its config file."""
    from .config import load
    from .db import DB

    path = Path(target)
    data_dir = path if (path / "swarm.db").exists() else load(path).data_dir
    if not (data_dir / "swarm.db").exists():
        sys.exit(f"swarm: no run found at {data_dir}")
    return DB(data_dir / "swarm.db"), data_dir


def serve(a, headless: bool) -> None:
    import uvicorn

    from .controller import Controller
    from .metrics import write_report
    from .server import create_app

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        cfg, db = _load(a)
        cfg.run.stop_when = cfg.run.stop_when or ("quiescent" if headless else "never")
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
    db, data_dir = _open(target)
    from .metrics import compute

    s = compute(db)["summary"]
    state = f"finished ({s['finish_reason']})" if s["finish_reason"] else "not finished"
    print(f"{db.meta('run_name')}: {state}, {s['duration_minutes']:.1f} min, data in {data_dir}")
    for key in ("agents", "turns", "tokens_in", "tokens_out", "usd", "submissions", "merged", "rejected",
                "tasks", "tasks_done", "messages", "eval_first", "eval_final", "incidents"):  # fmt: skip
        print(f"  {key:<14} {s[key]}")
    for e in compute(db)["verify_evidence"][:5]:
        print(f"  verify run     exit {e['rc']} on {e['sha'][:10]} by {e['agent']}: {e['cmd']}")
    for r in db.q(
        "SELECT CASE WHEN hold!='' THEN hold ELSE state END AS st, COUNT(*) AS n FROM agents GROUP BY st"
    ):
        print(f"  agents {r['st']:<10} {r['n']}")


# ---- entry point -----------------------------------------------------------------------


def main() -> None:
    ap = argparse.ArgumentParser(prog="swarm")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name, text in (
        ("serve", "run with the dashboard until you stop it"),
        ("run", "run headless until the swarm is finished, then write a report"),
    ):
        p = sub.add_parser(name, help=text)
        p.add_argument("config", help="a config file, or the data directory of an existing run")
        p.add_argument(
            "--set",
            action="append",
            metavar="KEY=VALUE",
            help="override a config value, e.g. limits.max_turns=5",
        )
        p.add_argument(
            "--data-dir", help="where the run's state lives (default: .swarm/<run name> next to the config)"
        )
    for name, text in (
        ("status", "summary of a run"),
        ("report", "write metrics.json and report.html"),
        ("export", "write the run as JSONL files"),
    ):
        p = sub.add_parser(name, help=text)
        p.add_argument("target", help="the run's data directory or config file")
        if name == "export":
            p.add_argument("--out", help="output directory (default: <data dir>/export)")
    p = sub.add_parser("checkpoints", help="the points a run can be forked from")
    p.add_argument("target", help="the run's data directory or config file")
    p = sub.add_parser("fork", help="start a new run from a checkpoint of another, optionally changed")
    p.add_argument("target", help="the run's data directory or config file")
    p.add_argument("name", help="the new run's name")
    p.add_argument("--at", default="latest", help="checkpoint id (default: the latest)")
    p.add_argument("--set", action="append", metavar="KEY=VALUE", help="change the config for the fork")
    p = sub.add_parser("hub", help="one page for all your projects: browse, start and stop their runs")
    p.add_argument("folders", nargs="*", help="project folders to add (they are remembered)")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8700)
    sub.add_parser("mcp", help="the operator's controls as an MCP server, for Claude Code and Codex")
    p = sub.add_parser(
        "wait", help="block until something happens in a run (the operator's, through the hub)"
    )
    p.add_argument("run", help="the run's name, project/name, or key")
    p.add_argument(
        "--until", default="any", choices=["finished", "needs-operator", "paused", "merged", "any"]
    )
    p.add_argument("--timeout", type=float, default=30, metavar="MINUTES")
    p = sub.add_parser("set", help="change a limit of a running run, e.g. limits.max_run_minutes=720")
    p.add_argument("run")
    p.add_argument("setting", metavar="KEY=VALUE")
    sub.add_parser("link", help="a one-time dashboard link (one use, 60 seconds)").add_argument(
        "run", nargs="?", default=""
    )
    p = sub.add_parser("mods", help="every extension point and what provides it, with these mods loaded")
    p.add_argument("files", nargs="*", help="mod files or modules, as in `[run] mods`")
    p = sub.add_parser("study", help="run or report a study (variants x repeats)")
    p.add_argument("action", choices=["run", "report"])
    p.add_argument("study")
    for name, text in (
        ("plan", "propose a team and tasks for a goal, as a config to read and then start"),
        ("go", "plan for a goal, show the team, tasks and limits, and on a yes serve it"),
    ):
        p = sub.add_parser(name, help=text)
        p.add_argument("goal")
        p.add_argument("--out", default="swarm.toml", help="where to write the config (default: swarm.toml)")
        p.add_argument(
            "--repo", default=".", help="the workspace, relative to the config (default: its folder)"
        )
        p.add_argument(
            "--harness", default="claude", choices=["claude", "codex"], help="plans, and runs the agents"
        )
        p.add_argument("--model", default="")
        p.add_argument("--agents", type=int, default=6, help="the most agents to propose")
        p.add_argument("--max-turns", type=int, default=20, help="each agent's turn budget")
    sub.choices["go"].add_argument("--yes", action="store_true", help="start without asking")
    p = sub.add_parser("judge", help="label a finished run's traces with an LLM judge")
    p.add_argument("target")
    p.add_argument("--rubric", default="mast", help="mast, approaches, or a path to a rubric TOML")
    p.add_argument("--harness", default="claude", choices=["claude", "codex"])
    p.add_argument("--model", default="")
    p.add_argument("--sample", type=int, default=20, help="how many agents or submissions to judge")

    p = sub.add_parser("read", help="recent messages in a channel")
    p.add_argument("channel")
    p.add_argument("-n", type=int, default=20)
    p = sub.add_parser("post", help="post to a channel")
    p.add_argument("channel")
    p.add_argument("text")
    p.add_argument("--thread", type=int)
    dm = sub.add_parser("dm", help="send a direct message")
    dm.add_argument("to")
    dm.add_argument("text")
    for q in (p, dm):
        kind = q.add_mutually_exclusive_group()
        kind.add_argument("--question", dest="kind", action="store_const", const="question", default="")
        for name in ("blocker", "proposal", "working", "finding", "handoff"):
            kind.add_argument(f"--{name}", dest="kind", action="store_const", const=name)
        kind.add_argument("--kind", dest="kind", help="a kind of note that one of the run's mods adds")
    p = sub.add_parser("reply", help="answer a message, in its thread")
    p.add_argument("id", type=int)
    p.add_argument("text")
    sub.add_parser("accept", help="accept a proposal that was put to you").add_argument("id", type=int)
    p = sub.add_parser("decline", help="decline a proposal that was put to you")
    p.add_argument("id", type=int)
    p.add_argument("why")
    sub.add_parser("digest", help="the board in a few lines")
    sub.add_parser("recall", help="what the swarm already knows about something").add_argument("text")
    p = sub.add_parser("remember", help="store a durable lesson for the swarm to find with recall")
    p.add_argument("text")
    p.add_argument("--about", default="", help="a topic or path it is about")
    p = sub.add_parser("fact", help="record what was agreed, under a short key; an empty text removes it")
    p.add_argument("key")
    p.add_argument("text")
    sub.add_parser("facts", help="the agreed facts")
    sub.add_parser("record", help="track records").add_argument("agent", nargs="?", default="")
    sub.add_parser("asks", help="open questions, blockers and proposals: those waiting on you, and yours")
    sub.add_parser("resolve", help="withdraw a question or blocker of yours").add_argument("id", type=int)
    sub.add_parser("pin", help="keep a message at the top of its channel").add_argument("id", type=int)
    sub.add_parser("unpin", help="remove a pin").add_argument("id", type=int)
    sub.add_parser("pins", help="pinned messages").add_argument("channel", nargs="?", default="")
    sub.add_parser("search", help="search the board").add_argument("text")
    sub.add_parser("agents", help="who is in the swarm")
    sub.add_parser("overlaps", help="files that more than one agent has changed")
    sub.add_parser("tasks", help="list tasks")
    p = sub.add_parser("task-add", help="add a task (if you are allowed to)")
    p.add_argument("title")
    p.add_argument("--body", default="")
    p.add_argument("--lane", default="")
    p.add_argument("--after", default="", help="comma-separated ids of tasks that must be done first")
    p.add_argument("--parent", type=int)
    sub.add_parser("claim", help="claim an open task").add_argument("id", type=int)
    p = sub.add_parser("done", help="close your task")
    p.add_argument("id", type=int)
    p.add_argument("--result", default="", help="what you did and where it is, or the answer")
    p = sub.add_parser("assign", help="hand a task to an agent you manage")
    p.add_argument("id", type=int)
    p.add_argument("to")
    p = sub.add_parser("bid", help="offer to do an open task, in runs where tasks are auctioned")
    p.add_argument("id", type=int)
    p.add_argument("turns", type=int, help="how many turns you expect to need")
    p.add_argument("--why", default="")
    sub.add_parser("decisions", help="group decisions: open ones, and what was settled")
    p = sub.add_parser("propose", help="put a choice to the group")
    p.add_argument("question")
    p.add_argument("--option", action="append", required=True, help="give it once per option")
    p.add_argument("--rounds", type=int, default=0)
    p = sub.add_parser("vote", help="vote in a group decision")
    p.add_argument("id", type=int)
    p.add_argument("choice", type=int, help="the option's number")
    p.add_argument("--why", default="", help="your reason; the others see it in the next round")
    sub.add_parser("org", help="who reports to whom")
    sub.add_parser("report-to", help="choose your manager (or none)").add_argument("boss")
    p = sub.add_parser("hire", help="add agents who report to you")
    p.add_argument("template")
    p.add_argument("--count", type=int, default=1)
    p = sub.add_parser("fire", help="retire an agent, where the run lets you")
    p.add_argument("agent")
    p.add_argument("why")
    p = sub.add_parser("submit", help="send your branch to the merge queue")
    p.add_argument("title")
    p.add_argument("--task", type=int, default=0, help="the task this is for")
    p.add_argument("--from", dest="ref", default="", help="a branch or commit with only that task's work")
    sub.add_parser("withdraw", help="take back your submission while it waits").add_argument("id", type=int)
    sub.add_parser("submissions", help="where your own submissions stand")
    sub.add_parser("reviews", help="submissions waiting for review")
    sub.add_parser("diff", help="show a submission's changes").add_argument("id", type=int)
    for name in ("approve", "reject"):
        p = sub.add_parser(name, help=f"{name} a submission you reviewed")
        p.add_argument("id", type=int)
        p.add_argument("comment")
    p = sub.add_parser("verify", help="pass or fail the swarm's merged work, if you are a verifier")
    verdict = p.add_mutually_exclusive_group(required=True)
    verdict.add_argument("--pass", dest="ok", action="store_true")
    verdict.add_argument("--fail", dest="ok", action="store_false")
    verdict.add_argument(
        "--run", metavar="COMMAND", help="run a command on the merged work and keep the result as evidence"
    )
    p.add_argument("text", nargs="?", default="", help="what you ran and what it showed, or what is wrong")
    sub.add_parser("guard", help="(run by an agent's harness) refuse a tool call that leaves the worktree")
    name = sys.argv[1] if sys.argv[1:] else "-"
    if name not in sub.choices and not name.startswith("-") and "SWARM_URL" in os.environ:
        # Not a built-in command: one of the run's mods may provide it.
        print(api("POST", f"/api/commands/{urllib.parse.quote(name)}", {"args": sys.argv[2:]})["text"])
        return
    a = ap.parse_args()

    if a.cmd in ("serve", "run"):
        serve(a, headless=a.cmd == "run")
    elif a.cmd == "checkpoints":
        from .fork import checkpoints

        db, data_dir = _open(a.target)
        for c in checkpoints(data_dir):
            print(
                f"{c['id']:>3}  minute {c['minute']:<6} {c['merged']} merged, {c['tasks_done']} tasks done, "
                f"{c['agents']} agents  ({c['label']})"
            )
        if not checkpoints(data_dir):
            print("(no checkpoints; they are saved every [run] checkpoint_minutes while a run is going)")
    elif a.cmd == "fork":
        from .config import parse_override
        from .fork import fork

        db, data_dir = _open(a.target)
        db.close()
        try:
            new = fork(data_dir, a.at, a.name, dict(parse_override(s) for s in a.set or []))
        except ValueError as e:
            sys.exit(f"swarm: {e}")
        print(f"forked into {new}")
        print(f"next: swarm serve {new}")
    elif a.cmd in ("wait", "set", "link"):
        from . import mcp_server

        try:
            if a.cmd == "wait":
                r = mcp_server.wait(a.run, a.until, a.timeout)
                print(f"{r['event']}: {r['why']}")
            else:
                print(mcp_server.set_limit(a.run, a.setting) if a.cmd == "set" else mcp_server.link(a.run))
        except ValueError as e:
            sys.exit(f"swarm: {e}")
    elif a.cmd == "hub":
        from . import hub

        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
        try:
            hub.serve(a.folders, a.host, a.port)
        except ValueError as e:
            sys.exit(f"swarm: {e}")
    elif a.cmd == "mcp":
        from .mcp_server import server

        server().run()
    elif a.cmd == "mods":
        from . import mods

        try:
            print(mods.describe(mods.activate(a.files, Path.cwd())[0]))
        except mods.ModError as e:
            sys.exit(f"swarm: {e}")
        print("\nHow to write each part: the top of src/swarm/mods.py")
    elif a.cmd == "status":
        status(a.target)
    elif a.cmd == "report":
        from .metrics import write_report

        db, data_dir = _open(a.target)
        write_report(db, data_dir)
        print(data_dir / "report.html")
    elif a.cmd == "export":
        from .metrics import export

        db, data_dir = _open(a.target)
        print(export(db, Path(a.out) if a.out else data_dir / "export"))
    elif a.cmd == "study":
        from .study import report_study, run_study

        try:
            run_study(a.study) if a.action == "run" else print(report_study(a.study))
        except ValueError as e:
            sys.exit(f"swarm: {e}")
    elif a.cmd in ("plan", "go"):
        from .plan import propose

        try:
            print(propose(a.goal, Path(a.out), a.repo, a.harness, a.model, a.agents, a.max_turns))
        except (ValueError, OSError) as e:
            sys.exit(f"swarm: {e}")
        if a.cmd == "go":
            print(Path(a.out).read_text())
            if not a.yes and input("Start this? [y/N] ").strip().lower() not in ("y", "yes"):
                sys.exit(f"swarm: not started. Change {a.out} if you like, then: swarm serve {a.out}")
            serve(argparse.Namespace(config=a.out, set=None, data_dir=None), headless=False)
    elif a.cmd == "verify":
        if a.run:
            r = api("POST", "/api/verify", {"run": a.run})
            print(f"exit {r['rc']} on {r['sha']}. Last output:\n{r['out']}")
            return
        r = api("POST", "/api/verify", {"ok": a.ok, "text": a.text})
        print(f"merged work at {r['sha']}: {'passed' if a.ok else 'failed; the swarm has been told'}")
    elif a.cmd == "guard":
        from . import guard

        try:
            call = json.load(sys.stdin)
        except ValueError:
            return
        extra = [d for d in os.environ.get("SWARM_GUARD_DIRS", "").split(os.pathsep) if d]
        rules = [r for r in os.environ.get("SWARM_GUARD_RULES", "").split(",") if r] or None
        root = guard.worktree(Path.cwd())
        why = guard.verdict(call, Path.cwd(), extra, root, rules)
        if not why and rules and "SWARM_URL" in os.environ and (mod_rules := guard.unknown(rules)):
            body = {"call": call, "cwd": str(Path.cwd()), "roots": [str(r) for r in guard.roots(root, extra)]}
            why = api("POST", "/api/guard/rules", {**body, "rules": mod_rules})["why"]
        if why:
            if "SWARM_URL" in os.environ:
                api("POST", "/api/guard", {"why": why, "call": call.get("tool_input")})
            print(f"swarm guard: {why}", file=sys.stderr)
            sys.exit(2)  # Claude Code refuses the call and shows the agent this reason
    elif a.cmd == "judge":
        from .judge import judge

        db, data_dir = _open(a.target)
        judge(db, data_dir, a.rubric, a.harness, a.model, a.sample)
    elif a.cmd == "read":
        show(api("GET", f"/api/messages?channel={urllib.parse.quote(a.channel.lstrip('#'))}&limit={a.n}"))
    elif a.cmd == "post":
        r = api(
            "POST",
            "/api/messages",
            {"channel": a.channel.lstrip("#"), "body": a.text, "thread": a.thread, "kind": a.kind},
        )
        print(f"posted as message {r['id']}")
    elif a.cmd == "dm":
        r = api("POST", "/api/dm", {"to": a.to.lstrip("@"), "body": a.text, "kind": a.kind})
        print(f"sent as message {r['id']}")
    elif a.cmd == "reply":
        print(f"posted as message {api('POST', f'/api/messages/{a.id}/reply', {'body': a.text})['id']}")
    elif a.cmd in ("accept", "decline"):
        body = {"accept": a.cmd == "accept", "why": getattr(a, "why", "")}
        print(f"proposal {a.id}: {api('POST', f'/api/messages/{a.id}/respond', body)['result']}")
    elif a.cmd == "digest":
        print(api("GET", "/api/digest", raw=True))
    elif a.cmd == "recall":
        rows = api("GET", f"/api/recall?q={urllib.parse.quote(a.text)}")
        for r in rows:
            print(f"[{r['what']}, {r['ref']}{', ' + r['by'] if r['by'] else ''}] {r['text'][:600]}")
        if not rows:
            print("(nothing found)")
    elif a.cmd == "remember":
        got = api("POST", "/api/lessons", {"text": a.text, "about": a.about})
        print(f"lesson {got['id']}: {'stored' if got['new'] else 'already known'}")
    elif a.cmd == "fact":
        api("POST", "/api/facts", {"key": a.key, "body": a.text})
        print(f"fact {a.key}: {'recorded' if a.text.strip() else 'removed'}")
    elif a.cmd == "facts":
        rows = api("GET", "/api/facts")
        for f in rows:
            print(f"{f['key']}: {f['body']}  (by {f['by']})")
        if not rows:
            print("(no facts)")
    elif a.cmd == "record":
        rows = [r for r in api("GET", "/api/records") if a.agent.lstrip("@") in ("", r["name"])]
        for r in rows:
            print(
                f"{r['name']} ({r['status']}): {r['turns']} turns, {r['merged']} merged, {r['rejected']} rejected, "
                f"{r['tasks_done']} tasks done, {r['reviews']} reviews ({r['bad_approvals']} bad approvals), "
                f"{r['asks_answered']} asks answered, score {r['score']:.2f}"
            )
        if not rows:
            print(f"(no agent {a.agent})")
    elif a.cmd == "asks":
        for title, rows in api("GET", "/api/asks").items():
            print(title.replace("_", " ").capitalize() + ":")
            show(rows)
    elif a.cmd == "resolve":
        api("POST", f"/api/messages/{a.id}/resolve")
        print(f"message {a.id} no longer needs a reply")
    elif a.cmd in ("pin", "unpin"):
        api("POST", f"/api/messages/{a.id}/pin", {"pinned": a.cmd == "pin"})
        print(f"message {a.id} {a.cmd}ned")
    elif a.cmd == "pins":
        show(api("GET", f"/api/pins?channel={urllib.parse.quote(a.channel.lstrip('#'))}"))
    elif a.cmd == "search":
        for m in api("GET", f"/api/search?q={urllib.parse.quote(a.text)}"):
            print(f"#{m['channel']} [{m['id']}] {m['author']}: {m['body']}")
    elif a.cmd == "agents":
        for r in api("GET", "/api/agents"):
            print(
                f"{r['name']}  {r['status']}  {r['harness']}"
                + (f"  lane {r['lane']}" if r["lane"] else "")
                + (f"  reports to {r['boss']}" if r["boss"] else "")
            )
    elif a.cmd == "overlaps":
        found = api("GET", "/api/overlaps")
        for o in found:
            print(f"{o['path']}  {', '.join(o['agents'])}")
        if not found:
            print("no file is being changed by two agents")
    elif a.cmd == "org":
        rows = api("GET", "/api/agents")

        def show_team(boss: str, indent: int) -> None:
            for r in rows:
                if r["boss"] == boss:
                    you = "  (you)" if r["name"] == os.environ.get("SWARM_AGENT") else ""
                    print(f"{'  ' * indent}{r['name']}  {r['status']}{you}")
                    show_team(r["name"], indent + 1)

        show_team("", 0)
    elif a.cmd == "bid":
        api("POST", f"/api/tasks/{a.id}/bid", {"turns": a.turns, "why": a.why})
        print(f"task {a.id}: you bid {a.turns} turn(s); you will be told if you win it")
    elif a.cmd == "propose":
        r = api("POST", "/api/decisions", {"question": a.question, "options": a.option, "rounds": a.rounds})
        print(f"opened decision {r['id']}; the voters have been asked. Cast your own vote too.")
    elif a.cmd == "vote":
        r = api("POST", f"/api/decisions/{a.id}/vote", {"choice": a.choice, "why": a.why})
        print(
            f"decision {a.id}: your vote is in" + (" and it is settled" if r["status"] == "decided" else "")
        )
    elif a.cmd == "decisions":
        rows = api("GET", "/api/decisions")
        for d in rows:
            state = (
                f"settled: {d['options'][d['outcome'] - 1]} ({d['detail']})" if d["status"] == "decided"
                else f"no decision ({d['detail']})" if d["status"] == "failed"
                else f"open, round {d['round']} of {d['rounds']}, {d['rule']}"
            )  # fmt: skip
            print(f"#{d['id']} {d['question']} - {state}")
            if d["status"] == "open":
                for i, o in enumerate(d["options"], 1):
                    n = sum(1 for b in d["ballots"] if b["round"] == d["round"] and b["choice"] == i)
                    print(f"    {i}. {o}  ({n} so far)")
        if not rows:
            print("(no decisions)")
    elif a.cmd == "report-to":
        api("POST", "/api/org/boss", {"boss": a.boss.lstrip("@")})
        print(f"you now report to {a.boss}")
    elif a.cmd == "hire":
        r = api("POST", "/api/hire", {"template": a.template, "count": a.count})
        if "decision" in r:
            print(f"the swarm is voting on it (decision {r['decision']}). Cast your own vote too.")
        else:
            print(f"hired, reporting to you: {', '.join(r['added'])}")
    elif a.cmd == "fire":
        r = api("POST", "/api/fire", {"agent": a.agent.lstrip("@"), "why": a.why})
        if "decision" in r:
            print(f"the swarm is voting on it (decision {r['decision']}). Cast your own vote too.")
        else:
            print(f"{r['retired']} has left the swarm; its tasks are open again")
    elif a.cmd == "assign":
        api("POST", f"/api/tasks/{a.id}/assign", {"to": a.to.lstrip("@")})
        print(f"task {a.id}: assigned to {a.to}")
    elif a.cmd == "tasks":
        rows = api("GET", "/api/tasks")
        done = {t["id"] for t in rows if t["status"] == "done"}
        for t in rows:
            owner = f" ({t['owner']})" if t["owner"] else ""
            lane = f" [{t['lane']}]" if t["lane"] else ""
            waits = [d for d in t["deps"].split(",") if d and int(d) not in done]
            blocked = f" blocked by {','.join(waits)}" if waits and t["status"] == "open" else ""
            print(
                f"#{t['id']} {t['status']}{owner}{lane}{blocked}: {t['title']}"
                + (f"\n    {t['body']}" if t["body"] else "")
                + (f"\n    result: {t['result']}" if t["result"] else "")
            )
        if not rows:
            print("(no tasks)")
    elif a.cmd == "task-add":
        deps = [int(d) for d in a.after.split(",") if d.strip()]
        r = api(
            "POST",
            "/api/tasks",
            {"title": a.title, "body": a.body, "lane": a.lane, "deps": deps, "parent": a.parent},
        )
        print(f"added task {r['id']}")
    elif a.cmd == "claim":
        api("POST", f"/api/tasks/{a.id}/claim")
        print(f"task {a.id}: claimed")
    elif a.cmd == "done":
        api("POST", f"/api/tasks/{a.id}/done", {"result": a.result})
        print(f"task {a.id}: done")
    elif a.cmd == "submit":
        r = api("POST", "/api/submit", {"title": a.title, "task": a.task, "ref": a.ref})
        print(
            f"submission {r['id']} is {r['status'].replace('_', ' ')}: commit {r['sha'][:10]}, no later commits. "
            "You will be told the result."
        )
        if r["warning"]:
            print(f"warning: {r['warning']}")
    elif a.cmd == "withdraw":
        api("POST", f"/api/submissions/{a.id}/withdraw")
        print(f"submission {a.id} withdrawn")
    elif a.cmd == "submissions":
        rows = api("GET", f"/api/submissions?agent={os.environ.get('SWARM_AGENT', '')}")
        for s in rows:
            votes = ", ".join(f"{v['reviewer']}: {v['verdict']}" for v in s["reviews"])
            why = s["reason"] or s["detail"]
            print(
                f"{s['id']} {s['status'].replace('_', ' ')}: {s['title']}"
                + (f" (task #{s['task']})" if s["task"] else "")
                + (f" | reviews {votes}" if votes else "")
                + (f" | {why}" if why else "")
            )
        if not rows:
            print("(no submissions)")
    elif a.cmd == "reviews":
        rows = api("GET", "/api/submissions?status=in_review")
        for s in rows:
            print(f"{s['id']} by {s['agent']}: {s['title']}")
        if not rows:
            print("(nothing is waiting for review)")
    elif a.cmd == "diff":
        print(api("GET", f"/api/submissions/{a.id}/diff", raw=True))
    elif a.cmd in ("approve", "reject"):
        r = api("POST", f"/api/submissions/{a.id}/{a.cmd}", {"reason": a.comment})
        print(f"submission {a.id}: {r['result']}")


if __name__ == "__main__":
    main()
