"""`swarm plan "<goal>"`: ask a model for a team and a task list, and write them as a config to
read, change and then start. Nothing runs until you start it."""

import json
import subprocess
import tomllib
from collections import Counter
from pathlib import Path

from . import explore as explorer
from . import judge
from .config import ConfigError, parse

ASK = """You are setting up a team of AI agents that will work on one goal in a shared workspace. Each
agent is a headless coding agent with its own copy of the workspace. They coordinate on a message board
and a shared task list, and their work is merged through a queue. The work can be anything whose result
is files: code, documents, data, research.

The goal:
{goal}

The workspace they start from:
{workspace}

Propose the smallest team that does this well, and the tasks to start from. Rules:
- 2 to {agents} agents in total. Use one template with a count for agents that do the same kind of work.
- Names are lowercase letters, digits and dashes. Every prompt is one or two sentences on that
  agent's part of the work.
- Add a manager only if the work needs one; a template reports to it with "reports_to".
- Exactly one template is the verifier ("can_verify": true): it checks the finished whole against the
  goal by running it, and the run is finished only when it has passed.
- 3 to 12 tasks, each small enough for one agent; name the real files or folders of the workspace a task
  works on, where there are any. With "deps" listing the 1-based positions of the
  tasks that must be done first.
- "test_command" is a shell command that must pass on every merge, or "" if there is no sensible one yet.

Answer with JSON only:
{{"name": "<short run name>", "test_command": "",
  "agents": [{{"name": "", "count": 1, "prompt": "", "reports_to": "", "can_create_tasks": false, "can_verify": false}}],
  "tasks": [{{"title": "", "body": "", "deps": []}}]}}"""


TESTS = (  # a file that shows how the workspace is tested, and the command that follows from it
    ("pytest.ini", "pytest"),
    ("tox.ini", "pytest"),
    ("Cargo.toml", "cargo test"),
    ("go.mod", "go test ./..."),
    ("package.json", "npm test"),
)


def _git(repo: Path, *args: str) -> list[str]:
    r = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=False)
    return r.stdout.splitlines() if r.returncode == 0 else []


def names(repo: Path) -> list[str]:
    return _git(repo, "ls-files") or [
        str(p.relative_to(repo)) for p in sorted(repo.rglob("*")) if p.is_file() and ".git" not in p.parts
    ]


def workspace(repo: Path, files: int = 60, readme_chars: int = 1500, commits: int = 8) -> str:
    """A bounded summary of a workspace for the planner: files, kinds of file, README head, how it is
    tested, recent history. Any kind of work, not only code."""
    names_ = names(repo)
    if not names_:
        return "(empty: nothing exists yet)"
    kinds = Counter(Path(n).suffix or "(none)" for n in names_)
    out = [
        f"{len(names_)} files; most common kinds: " + ", ".join(f"{k} x{n}" for k, n in kinds.most_common(5))
    ]
    out.append(
        "files:\n"
        + "\n".join(names_[:files])
        + (f"\n... and {len(names_) - files} more" if len(names_) > files else "")
    )
    readme = next((n for n in names_ if n.lower().startswith("readme")), "")
    if readme:
        out.append(f"{readme}, start:\n" + (repo / readme).read_text(errors="replace")[:readme_chars])
    test = next((cmd for f, cmd in TESTS if f in names_), "")
    if "pyproject.toml" in names_ and "pytest" in (repo / "pyproject.toml").read_text(errors="replace"):
        test = "pytest"
    if test:
        out.append(f"how it seems to be tested: {test}")
    if log := _git(repo, "log", f"-{commits}", "--format=%h %s"):
        out.append("recent commits:\n" + "\n".join(log))
    return "\n\n".join(out)


def _toml(value) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int | float):
        return str(value)
    if isinstance(value, list):
        return "[" + ", ".join(_toml(v) for v in value) + "]"
    return json.dumps(str(value), ensure_ascii=False)


def _table(header: str, row: dict) -> str:
    """A TOML table of the values that are set. Compared by type: a count of 0 is a value, not unset."""
    unset = [k for k, v in row.items() if v is None or v is False or (isinstance(v, str | list) and not v)]
    return "\n".join([header, *(f"{k} = {_toml(v)}" for k, v in row.items() if k not in unset)])


def render(goal: str, plan: dict, repo: str, harness: str, model: str, max_turns: int) -> str:
    """The plan as a swarm.toml."""
    run = {"name": plan.get("name") or "swarm", "repo": repo, "goal": goal, "stop_when": "verified"}
    parts = [
        "# Proposed by `swarm plan`. Read it, change what you like, then start it with: swarm serve <this file>",
        _table("[run]", run),
        _table("[merge]", {"test_command": plan.get("test_command") or ""}),
        _table("[limits]", {"max_turns": max_turns, "max_run_minutes": 120, "warn_minutes": 10}),
    ]
    for a in plan.get("agents", []):
        keep = ("name", "count", "prompt", "reports_to", "can_create_tasks", "can_verify")
        agent = {"name": a.get("name"), "harness": harness, "model": model, **{k: a.get(k) for k in keep[1:]}}
        parts.append(_table("[[agents]]", agent))
    parts += [
        _table("[[tasks]]", {k: t.get(k) for k in ("title", "body", "deps")}) for t in plan.get("tasks", [])
    ]
    return "\n\n".join(p for p in parts if "\n" in p or p.startswith("#")) + "\n"


def propose(
    goal: str, out: Path, repo: str, harness: str, model: str, agents: int, max_turns: int,
    explore: bool = False, explore_over: int = 0, max_usd: float = 1.0,
) -> str:  # fmt: skip
    """Write the proposed config to `out` and return a few lines on what it would start. With `explore`,
    or when the workspace has more than `explore_over` files (0 = never), the planner reads the files."""
    if out.exists():
        raise ValueError(f"{out} already exists; pass --out for another file")
    root = (out.parent / repo).resolve()
    prompt = ASK.format(goal=goal.strip(), agents=agents, workspace=workspace(root))
    if explore or (explore_over and len(names(root)) > explore_over):
        plan = explorer.ask(harness, model, prompt, root, max_usd)
    else:
        plan = judge.ask(harness, model, prompt)
    text = render(goal.strip(), plan, repo, harness, model, max_turns)
    try:
        cfg = parse(tomllib.loads(text), out.resolve().parent)
        n = sum(t.count for t in cfg.templates.values())
        if n > agents:
            raise ConfigError(f"it has {n} agents, and at most {agents} were asked for")
        if sum(t.can_verify for t in cfg.templates.values()) != 1:
            raise ConfigError("it needs exactly one verifier template")
    except (ConfigError, tomllib.TOMLDecodeError) as e:
        raise ValueError(f"the proposed plan is not a valid config ({e}). Run it again.") from None
    out.write_text(text)
    team = ", ".join(f"{t.count} x {name}" for name, t in cfg.templates.items())
    return (
        f"proposed: {team}; {len(cfg.tasks)} tasks; at most {n * max_turns} turns in all\n"
        f"written to {out}. Nothing has started. Read it, then: swarm serve {out}"
    )
