"""`swarm mcp`: the operator's controls as MCP tools, for Claude Code, Codex or any other MCP client.

A thin client of the hub (`swarm hub`), which it starts in the background when it is not running, so one
server reaches every project and run on this machine. A run that `swarm serve` is driving is reached at
that server's own address. Tokens stay inside this process: no tool returns one."""

import functools
import json
import os
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from pathlib import Path
from typing import Literal

from . import mods as ext
from . import private, runref

HOME = Path(os.environ.get("SWARM_HOME", Path.home() / ".swarm"))
DEFAULT = "http://127.0.0.1:8700"
INSTRUCTIONS = """Tools for running swarms of coding agents with agent-swarm, as their human operator.
`projects` lists what exists; `status` is the first thing to call about a run and shows what is waiting on
the operator. A run is named by its name, by project/name, or by its key. Starting or resuming a run makes
its agents work and spend tokens until it finishes, so do that only when the user asked for it."""


def http(base: str, token: str, method: str, path: str, body: dict | None = None, raw: bool = False):
    """One call to a hub or a run. A refusal is a ValueError with the server's reason."""
    req = urllib.request.Request(
        base + path, method=method, data=None if body is None else json.dumps(body).encode(),
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
    )  # fmt: skip
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            return r.read().decode() if raw else json.load(r)
    except urllib.error.HTTPError as e:
        try:
            detail = json.load(e).get("detail")
        except ValueError:
            detail = e.reason
        raise ValueError(str(detail)) from None


def _answers(base: str, token: str, path: str) -> bool:
    try:
        http(base, token, "GET", path)
        return True
    except (OSError, ValueError):
        return False


def hub() -> tuple[str, str]:
    """(address, token) of the hub, starting it first if it is not running."""

    def saved() -> tuple[str, str]:
        file = HOME / "hub.json"
        d = json.loads(file.read_text()) if file.exists() else {}
        return d.get("url") or DEFAULT, d.get("token", "")

    url, token = saved()
    if token and _answers(url, token, "/api/hub/projects"):
        return url, token
    with private.log(private.folder(HOME) / "hub.log") as log:
        subprocess.Popen(
            [sys.executable, "-m", "swarm.cli", "hub", "--port", str(urllib.parse.urlsplit(url).port)],
            stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True,
        )  # fmt: skip
    for _ in range(300):
        time.sleep(0.2)
        url, token = saved()
        if token and _answers(url, token, "/api/hub/projects"):
            return url, token
    raise ValueError(f"the hub did not start: see {HOME / 'hub.log'}")


def _projects() -> list[dict]:
    return http(*hub(), "GET", "/api/hub/projects")


def find(ref: str) -> tuple[str, str, dict]:
    """(address, token, summary) of the run `ref` names: see runref."""
    url, token = hub()
    ref = runref.as_key(ref)
    run = runref.only(
        ref,
        [
            (r["key"], r["path"], r["name"], f"{p['name']}/{r['name']}", r)
            for p in _projects()
            for r in p["runs"]
        ],
    )
    if not run["here"] and (served := _served(Path(run["path"]))):
        return *served, run  # a `swarm serve` is driving it: then that server is the one to talk to
    return f"{url}/r/{run['key']}", token, run


def _served(data_dir: Path) -> tuple[str, str] | None:
    """(address, operator token) of the server driving this run, if one answers there."""
    try:
        con = sqlite3.connect((data_dir / "swarm.db").as_uri() + "?mode=ro", uri=True)
        try:
            meta = dict(con.execute("SELECT key, value FROM meta WHERE key = 'url'"))
        finally:
            con.close()
        operator = (data_dir / "operator.token").read_text().strip()
        return (meta["url"], operator) if _answers(meta["url"], operator, "/api/agents") else None
    except (sqlite3.Error, KeyError, OSError):
        return None


def _run(ref: str, method: str, path: str, body: dict | None = None, raw: bool = False):
    base, token, _ = find(ref)
    return http(base, token, method, path, body, raw)


FINAL = ("merged", "rejected")


def _state(state: str) -> str:
    return "running (served outside the hub)" if state == "external" else state


def _message(m: dict) -> dict:
    out = {k: m[k] for k in ("id", "channel", "author", "body")}
    if m["thread"]:
        out["thread"] = m["thread"]
    if m["kind"]:
        out[m["kind"]] = "answered" if m["answered"] else "open"
    if m["pinned"]:
        out["pinned"] = True
    return out


# ---- tools: projects and runs ----------------------------------------------------------


def projects() -> list[dict]:
    """Every project folder the hub knows: its configs, its studies and its runs with their state
    (running, external = driven by a `swarm serve`, stopped, finished), progress and spend."""
    keep = (
        "name",
        "key",
        "state",
        "study",
        "agents",
        "tasks",
        "tasks_done",
        "merged",
        "rejected",
        "usd",
        "eval",
    )
    return [
        {
            "id": p["id"], "name": p["name"], "path": p["path"],
            "configs": p["configs"], "studies": [s["name"] for s in p["studies"]],
            "runs": [
                {k: r[k] for k in keep} | {"usd": round(r["usd"], 2), "checkpoints": len(r["checkpoints"])}
                for r in p["runs"]
            ],
        }
        for p in _projects()
    ]  # fmt: skip


def start_run(project: str, config: str = "swarm.toml", name: str = "") -> dict:
    """Start a run from a config file in a project. `project` is a project's name or id, or the path of
    a folder that holds the config (it is added to the hub). `name` overrides the run name in the
    config. The agents start at once and use tokens until the run finishes."""
    url, token = hub()
    ids = [p["id"] for p in _projects() if project in (p["id"], p["name"], p["path"])]
    if len(ids) > 1:
        raise ValueError(f"several projects are called {project}: give the folder's path")
    pid = ids[0] if ids else http(url, token, "POST", "/api/hub/projects", {"path": project})["id"]
    key = http(url, token, "POST", "/api/hub/runs", {"project": pid, "config": config, "name": name})["key"]
    return {"key": key, "started": True}


def control_run(run: str, action: Literal["stop", "resume"]) -> str:
    """Stop a run (turns in progress are cut off; it can be resumed), or resume one: take over a
    stopped run, or reopen a finished one. Resuming makes its agents work and use tokens again."""
    url, token = hub()
    http(url, token, "POST", f"/api/hub/runs/{find(run)[2]['key']}/{action}", {})
    return f"{run}: {'stopped' if action == 'stop' else 'running'}"


def restart_run(run: str, reopen: bool = False) -> str:
    """Stop a run and start it again on the agent-swarm code installed now, without restarting the hub
    or other runs. Agents' sessions resume and submissions that were being tested are queued again. A
    finished run stays finished unless `reopen` is true. Its agents work and use tokens again."""
    url, token = hub()
    http(url, token, "POST", f"/api/hub/runs/{find(run)[2]['key']}/restart", {"reopen": reopen})
    return f"{run}: restarted"


def fork_run(run: str, name: str, checkpoint: str = "latest", changes: list[str] | None = None) -> dict:
    """Start a new run from a checkpoint of another, optionally with config changes such as
    ["agents.director.count=0", "org.claim=auction"]. `projects` shows how many checkpoints a run has."""
    url, token = hub()
    body = {"checkpoint": checkpoint, "name": name, "set": "\n".join(changes or [])}
    return {"key": http(url, token, "POST", f"/api/hub/runs/{find(run)[2]['key']}/fork", body)["key"]}


def link(run: str = "") -> str:
    """A one-time address for a run's dashboard (or the page of all projects), valid for one use and 60
    seconds: the dashboard exchanges its code for a session, so no token is in the address. A run's
    link opens that run only."""
    if run and (data_dir := runref.data_dir(run)) and (served := _served(data_dir)):
        return f"{served[0]}/#code={http(*served, 'POST', '/api/link', {})['code']}"
    url, token = hub()
    if not run:
        return f"{url}/#code={http(url, token, 'POST', '/api/hub/link', {})['code']}"
    base, token, summary = find(run)
    if base.startswith(url + "/r/"):
        return f"{base}/#code={http(url, token, 'POST', '/api/hub/link', {'run': summary['key']})['code']}"
    return f"{base}/#code={http(base, token, 'POST', '/api/link', {})['code']}"


def open_dashboard(run: str = "") -> str:
    """Open a run's dashboard in the user's browser, or the page of all projects when no run is given."""
    webbrowser.open(link(run))
    return "opened in the browser"


def set_limit(run: str, setting: str) -> str:
    """Change a limit of a running run without a restart, e.g. "limits.max_run_minutes=720". Only
    limits can change live; the change is recorded as an event and lasts until the run is restarted."""
    r = _run(run, "POST", "/api/set", {"setting": setting})
    return f"{r['key']}: {r['was']} -> {r['now']}"


def operator_commands(run: str) -> list[dict]:
    """The commands the run's mods provide, with their usage; those marked `operator` are the operator's alone."""
    return _run(run, "GET", "/api/commands")


def run_command(run: str, name: str, args: list[str] | None = None) -> str:
    """Run one of the run's mod commands (see operator_commands) as the operator; returns its text."""
    return _run(run, "POST", f"/api/commands/{urllib.parse.quote(name)}", {"args": args or []})["text"]


# ---- tools: one run --------------------------------------------------------------------


def status(run: str) -> dict:
    """Where a run stands: state, agents (with how long a running turn has lasted), task and submission
    counts, spend, eval score, and what needs the operator: questions and blockers addressed to them,
    submissions waiting for their approval, open group decisions, incidents, and idle_with_work, idle
    agents that could take an open task."""
    base, token, summary = find(run)
    s, asks = http(base, token, "GET", "/api/state"), http(base, token, "GET", "/api/asks")
    now = time.time()
    minutes = round(((s["run"]["finished_at"] or now) - s["run"]["started_at"]) / 60, 1)
    cap = s["limits"]["max_run_minutes"]
    left = round(max(cap - minutes, 0), 1) if cap and not s["run"]["finished_at"] else None
    agents = [
        {"name": a["name"], "status": a["hold"] or a["state"], "turns": a["turns"], "usd": round(a["usd"], 2)}
        | {k: a[k] for k in ("lane", "boss", "note") if a[k]}
        | ({"turn_minutes": round((time.time() - a["turn_started"]) / 60, 1)} if a["turn_started"] else {})
        for a in s["agents"]
    ]
    return {
        "run": summary["name"], "state": _state(summary["state"]), "goal": s["run"]["goal"].strip().split("\n")[0],
        "finish_reason": s["run"]["finish_reason"], "code_version": s["run"]["code_version"],
        "minutes": minutes, "minutes_left": left,
        "unfinished_tasks": [
            {"id": t["id"], "owner": t["owner"], "title": t["title"]} for t in s["tasks"] if t["status"] != "done"
        ],
        "submissions_in_flight": [
            {k: x[k] for k in ("id", "agent", "status")} for x in s["submissions"] if x["status"] not in FINAL
        ],
        "merged_last_hour": sum(1 for x in s["submissions"] if x["status"] == "merged" and x["finished"] > now - 3600),
        "agents_active": f"{s['totals']['active']} of {s['totals']['agents']}",
        "turns": s["totals"]["turns"], "tokens": s["totals"]["tokens"], "usd": round(s["totals"]["usd"], 2), "usd_estimated": round(s["totals"]["usd_estimated"], 2), "eval": s["eval"] and s["eval"]["score"],
        "tasks": s["task_counts"], "submissions": s["sub_counts"],
        "agents": agents if len(agents) <= 40 else f"{len(agents)} agents; ask about one by name",
        "channels": [c["name"] for c in s["channels"] if not c["name"].startswith("dm:")],
        "waiting_on_you": [_message(m) for m in asks["waiting_on_you"]],
        "other_open_questions_and_blockers": len(asks["open"]) - len(asks["waiting_on_you"]),
        "awaiting_your_approval": [
            {k: x[k] for k in ("id", "agent", "title")} for x in s["submissions"] if x["status"] == "awaiting_approval"
        ],
        "open_decisions": [
            {k: d[k] for k in ("id", "question", "options", "round", "rounds")}
            for d in http(base, token, "GET", "/api/decisions") if d["status"] == "open"
        ],
        "incidents": s["incident_count"],
        "idle_with_work": s["idle_with_work"],
        "waiting_for": [p["what"] for p in s["pending"] if p["kind"] in ("review", "operator", "failure")],
    }  # fmt: skip


def _happened(base: str, token: str, state: str, since: int) -> dict[str, str]:
    """What has happened in a run, by event name; `since` is the merge count when the wait began."""
    if state not in ("running", "external"):
        return (
            {"finished": "the run finished"}
            if state == "finished"
            else {"needs-operator": "the orchestrator is not running"}
        )
    s, asks = http(base, token, "GET", "/api/state"), http(base, token, "GET", "/api/asks")
    paused = any(a["hold"] == "paused" for a in s["agents"])
    return {
        k: v for k, v in {
            "needs-operator": "a question or blocker is waiting for you" if asks["waiting_on_you"]
            else "a submission is waiting for your approval" if any(x["status"] == "awaiting_approval" for x in s["submissions"])
            else "an agent is paused" if paused else "",
            "paused": "an agent is paused" if paused else "",
            "merged": "a submission merged" if s["sub_counts"].get("merged", 0) > since else "",
        }.items() if v
    }  # fmt: skip


def wait(
    run: str,
    until: Literal["finished", "needs-operator", "paused", "merged", "any"] = "any",
    timeout: float = 30,
) -> dict:
    """Block until something happens in a run, then say what: `finished` (the run ended), `needs-operator`
    (a question or blocker for you, a submission awaiting your approval, an agent paused by failures, or
    the orchestrator no longer running), `paused` (an agent is paused), `merged` (a new merge), or `any`
    of these. Gives up after `timeout` minutes with {"event": "timeout"}, and at once with
    {"event": "impossible"} when the run is stopped or finished and the event has not happened."""
    base, token, summary = find(run)
    since = (
        http(base, token, "GET", "/api/state")["sub_counts"].get("merged", 0)
        if summary["state"] != "stopped"
        else 0
    )
    end = time.time() + timeout * 60
    while True:
        happened = _happened(base, token, summary["state"], since)
        for event, why in happened.items():
            if until in (event, "any"):
                return {"event": event, "why": why}
        if summary["state"] not in ("running", "external"):
            return {"event": "impossible", "why": f"the run is {summary['state']}: resume it first"}
        if time.time() >= end:
            return {"event": "timeout", "why": f"nothing happened in {timeout:g} minutes"}
        time.sleep(5)
        base, token, summary = find(run)


def read_board(run: str, channel: str = "general", search: str = "", limit: int = 30) -> list[dict]:
    """The latest messages in a channel, oldest first, or with `search` the messages that contain a
    text. Direct messages with an agent are in the channel "dm:<a>:<b>" (the two names in alphabetical
    order). `status` lists the channels."""
    if search:
        path = f"/api/search?q={urllib.parse.quote(search)}"
    else:
        path = f"/api/messages?channel={urllib.parse.quote(channel.lstrip('#'))}&limit={limit}"
    return [_message(m) for m in _run(run, "GET", path)]


def open_asks(run: str) -> list[dict]:
    """Every question and blocker in a run that nobody has answered yet, oldest first."""
    return [_message(m) for m in _run(run, "GET", "/api/asks")["open"]]


def say(
    run: str, text: str, channel: str = "general", to: str = "", reply_to: int = 0,
    kind: Literal["", "question", "blocker"] = "",
) -> str:  # fmt: skip
    """Speak on a run's board as the operator. With `reply_to`, answer that message in its thread
    (this is how a question or blocker gets its answer). With `to`, send a direct message to one
    agent. Otherwise post in `channel`: "@name" in the text notifies that agent, "@all" everyone."""
    if reply_to:
        r = _run(run, "POST", f"/api/messages/{reply_to}/reply", {"body": text})
    elif to:
        r = _run(run, "POST", "/api/dm", {"to": to.lstrip("@"), "body": text, "kind": kind})
    else:
        r = _run(run, "POST", "/api/messages", {"channel": channel.lstrip("#"), "body": text, "kind": kind})
    return f"posted as message {r['id']}"


def tasks(run: str, status: Literal["", "open", "claimed", "done"] = "", id: int = 0) -> list[dict] | dict:
    """A run's tasks, one line each (id, status, owner, title); with `id` the one task in full: its
    body, what it waits for and its result."""
    rows = _run(run, "GET", "/api/tasks")
    if id:
        return next(({k: v for k, v in t.items() if v not in ("", None)} for t in rows if t["id"] == id), {})
    return [
        {k: t[k] for k in ("id", "status", "owner", "title") if t[k]}
        for t in rows
        if status in ("", t["status"])
    ]


def add_task(
    run: str, title: str, body: str = "", lane: str = "", after: list[int] | None = None, parent: int = 0
) -> str:
    """Add a task to a run. `after` lists tasks that must be done first; `parent` makes it a subtask."""
    new = {"title": title, "body": body, "lane": lane, "deps": after or [], "parent": parent or None}
    return f"added task {_run(run, 'POST', '/api/tasks', new)['id']}"


def submissions(run: str, status: str = "", id: int = 0) -> list[dict] | dict:
    """Work sent to the merge queue, one line each: the latest 30, or all with one status (in_review,
    awaiting_approval, queued, testing, merged, rejected). With `id` the one submission in full: the
    reason for a rejection and each reviewer's verdict and comment."""
    if id:
        return _run(run, "GET", f"/api/submissions/{id}")
    rows = _run(run, "GET", f"/api/submissions?status={urllib.parse.quote(status)}")
    return [{k: x[k] for k in ("id", "agent", "title", "status") if x[k]} for x in rows]


def diff(run: str, submission: int) -> str:
    """What a submission changes, as a diff against the integration branch."""
    text = _run(run, "GET", f"/api/submissions/{submission}/diff", raw=True)
    return text if len(text) <= 40_000 else text[:40_000] + "\n... (cut: the diff is longer than this)"


def review(run: str, submission: int, approve: bool, comment: str = "") -> str:
    """Approve or reject a submission as the operator. A rejection's comment is sent to its author."""
    action = "approve" if approve else "reject"
    _run(run, "POST", f"/api/submissions/{submission}/{action}", {"reason": comment})
    return f"submission {submission}: {action}d"


def decide(run: str, question: str, options: list[str], rounds: int = 0) -> str:
    """Put a question with fixed options to the run's agents to vote on. More than one round makes it a
    debate. `status` shows it while it is open; the outcome is posted on the board."""
    new = _run(run, "POST", "/api/decisions", {"question": question, "options": options, "rounds": rounds})
    return f"opened decision {new['id']}"


def agent_log(run: str, agent: str, last: int = 30) -> list[dict]:
    """What an agent did most recently: its prompts, what it wrote, its tool calls and their results."""
    rows = _run(run, "GET", f"/api/agents/{urllib.parse.quote(agent)}/events")[-last:]
    return [{"turn": e["turn"], "kind": e["kind"], "text": e["data"][:1500]} for e in rows]


def control_agent(run: str, agent: str, action: Literal["pause", "resume", "stop"]) -> str:
    """Pause an agent (it finishes its turn), resume it, or stop it (its turn is cut off). `agent`
    may be "all"."""
    _run(run, "POST", f"/api/agents/{urllib.parse.quote(agent)}/{action}", {})
    return f"{agent}: {action} done"


def report(run: str) -> dict:
    """A run's summary numbers: duration, turns, tokens and cost, merges and rejections by reason,
    board activity, questions answered, review and eval scores."""
    return _run(run, "GET", "/api/metrics")["summary"]


def verification(run: str) -> dict:
    """Whether the merged work has been verified: each verifier's verdicts, and the evidence
    (command, exit code, output tail) from `swarm verify --run`, newest first."""
    verdicts = _run(run, "GET", "/api/metrics")
    return {
        "verdicts": verdicts["summary"]["verifications"], "failed": verdicts["summary"]["verifications_failed"],
        "evidence": verdicts["verify_evidence"],
    }  # fmt: skip


def plan(goal: str, folder: str, out: str = "swarm.toml", agents: int = 3, max_turns: int = 40) -> str:
    """Write a config for a goal into a project folder, from one model call. Nothing starts: read the
    file, tell the user what it would run, and `start_run` only when they say so."""
    from .plan import propose

    path = Path(folder).expanduser().resolve()
    return propose(goal, path / out, str(path / "workspace"), "claude", "", agents, max_turns)


def hire(run: str, template: str, count: int = 1) -> dict:
    """Add agents from one of the run's templates (see `status`). They use tokens at once."""
    return _run(run, "POST", "/api/scale", {"template": template, "count": count})


def fire(run: str, agent: str) -> str:
    """Retire an agent for good: its turn is cut off. Needs the user's say-so."""
    _run(run, "POST", f"/api/agents/{urllib.parse.quote(agent)}/retire", {})
    return f"{agent}: retired"


def mods(run: str) -> str:
    """Every extension point of the run and what provides each: policies, gate steps, commands, hooks."""
    return _run(run, "GET", "/api/mods")["text"]


def incidents(run: str, rule: str = "") -> list[dict]:
    """What went wrong in the run, newest first: guard refusals, loops, tripwires, stalls (rule
    "stall": an agent holding tasks with no turn for a long time). `rule` filters."""
    rows = _run(run, "GET", "/api/state")["incidents"]
    return [r for r in rows if not rule or r["rule"] == rule]


TOOLS = (
    projects, start_run, control_run, restart_run, fork_run, open_dashboard, link, set_limit, wait, status, read_board, open_asks, say, tasks,
    add_task, operator_commands, run_command, submissions, diff, review, decide, agent_log, control_agent, report,
    verification, plan, hire, fire, mods, incidents,
)  # fmt: skip


for _tool in TOOLS:
    ext.tool(_tool.__name__)(_tool)
_active: dict[str, tuple[str, ...]] = {}  # run key -> its mods, loaded in this process


def active(run: str) -> tuple[str, ...]:
    """The mods of a run, loading them here: they decide which function answers each tool for that run."""
    base, token, summary = find(run)
    if summary["key"] not in _active:
        try:
            _active[summary["key"]] = ext.activate(http(base, token, "GET", "/api/mods")["mods"], Path("/"))
        except ext.ModError as e:
            raise ValueError(str(e)) from e
    return _active[summary["key"]]


def _tool(name: str, run: str):
    """The function that answers tool `name` for a run (the swarm's own unless a mod of the run replaces it)."""
    try:
        return ext.tool.get(name, active(run) if run else ext.loaded())
    except KeyError:
        raise ValueError(f"run {run} has no tool {name}") from None


def call(name: str, run: str, *args, **kw):
    """Tool `name` for a run: the mod's if a mod of the run replaces it, else the swarm's. The operator's CLI uses it."""
    return _tool(name, run)(run, *args, **kw)


def _known_runs() -> list[str]:
    """Keys of the runs of a hub that is already running; none when it is not (listing tools must not start one)."""
    file = HOME / "hub.json"
    saved = json.loads(file.read_text()) if file.exists() else {}
    url, token = saved.get("url") or DEFAULT, saved.get("token", "")
    if not token or not _answers(url, token, "/api/hub/projects"):
        return []
    return [r["key"] for p in http(url, token, "GET", "/api/hub/projects") for r in p["runs"]]


def _told(tool):
    """A refusal, or a hub or run that does not answer, reaches the model as the tool's answer."""
    from mcp.server.mcpserver.exceptions import ToolError

    @functools.wraps(tool)
    def call(*args, **kw):
        try:
            return tool(*args, **kw)
        except (ValueError, OSError) as e:
            raise ToolError(str(e)) from None

    return call


def _dispatching(name: str, fn):
    """The tool as the client sees it (the signature and text of `fn`), answered by whichever function the run's mods pick."""

    @functools.wraps(fn)
    def answer(**kw):
        return _tool(name, kw.get("run", ""))(**kw)

    return _told(answer)


def server():
    from mcp.server.mcpserver import MCPServer

    class Server(MCPServer):
        def __init__(self, *args, **kw):
            super().__init__(*args, **kw)
            self.shown = {}

        def sync(self, runs: bool = False):
            """Offer the swarm's tools, and those of the mods of the runs the hub has, replacing as the mods say."""
            for key in _known_runs() if runs else []:
                try:
                    active(key)
                except (ValueError, OSError):
                    pass  # a run that does not answer has no say until it does
            for name in ext.tool.names(ext.loaded()):
                fn = ext.tool.get(name, ext.loaded())
                if self.shown.get(name) is not fn:
                    if name in self.shown:
                        self.remove_tool(name)
                    self.add_tool(
                        _dispatching(name, fn),
                        name=name,
                        description=ext.tool.about(name, ext.loaded()).get("description"),
                    )
                    self.shown[name] = fn

        async def list_tools(self):
            self.sync(runs=True)
            return await super().list_tools()

        async def call_tool(self, name, arguments, context=None):
            self.sync(runs=True)
            return await super().call_tool(name, arguments, context)

    app = Server("agent-swarm", instructions=INSTRUCTIONS, log_level="WARNING")
    app.sync()
    return app
