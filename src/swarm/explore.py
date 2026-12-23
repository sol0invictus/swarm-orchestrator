"""`swarm plan --explore`: the planner is one agent turn in the workspace with read-only tools.

It runs through the harness adapters like any agent, with the guard on, and may read what it needs
within a time and a dollar cap. Then it answers with the same JSON as the one-call planner."""

import subprocess
from pathlib import Path

from . import judge, mods
from .config import AgentSpec, Limits
from .harness import TurnContext

READ_ONLY = ["Read", "Glob", "Grep"]
NO_WRITES = ["--disallowedTools", "Bash,Write,Edit,MultiEdit,NotebookEdit"]

LOOK = """

You are standing in the workspace now, with tools that only read. Before you answer, look at what the
work needs: open the files that show what exists, how it is organised and what is unfinished. Do not
change anything. When you have seen enough, answer with the JSON only."""


def spec(harness: str, model: str) -> AgentSpec:
    return AgentSpec(
        name="planner", harness=harness, model=model, allowed_tools=READ_ONLY,
        permission_mode="default", sandbox="read-only", extra_args=NO_WRITES if harness == "claude" else [],
    )  # fmt: skip


def ask(harness: str, model: str, prompt: str, repo: Path, max_usd: float, timeout: int = 600) -> dict:
    """The planner's JSON answer after one read-only turn in `repo`."""
    adapter = mods.harness.get(harness)
    ctx = TurnContext("", [], Limits(max_usd_per_turn=max_usd), guard=True)
    argv = adapter.argv(spec(harness, model), prompt + LOOK, adapter.new_session(), False, ctx)
    try:
        r = subprocess.run(
            argv, cwd=repo, input=prompt + LOOK if adapter.prompt_on_stdin else None, capture_output=True,
            text=True, timeout=timeout, check=False, stdin=None if adapter.prompt_on_stdin else subprocess.DEVNULL,
        )  # fmt: skip
    except subprocess.TimeoutExpired:
        raise ValueError(f"the planner did not finish reading within {timeout} seconds") from None
    said, error = [], ""
    for line in r.stdout.splitlines():
        p = adapter.parse(line.strip())
        said += [text for kind, text in p.events if kind == "text"]
        error = p.error or error
    if error and not said:
        raise ValueError(f"the planner stopped: {error}")
    return judge.find_json(said[-1] if said else r.stderr, "the planner")
