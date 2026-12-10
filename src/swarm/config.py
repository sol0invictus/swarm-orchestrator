"""Load and validate a swarm.toml run definition."""

import re
import subprocess
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

NAME = re.compile(r"^[a-z][a-z0-9-]*$")
RESERVED = {"human", "merge-bot", "all"}
HARNESSES = {"claude", "codex", "command"}


class ConfigError(ValueError):
    pass


@dataclass
class Run:
    name: str
    repo: str
    base_branch: str = "main"
    goal: str = ""
    test_command: str = ""  # merge gate: must exit 0 on the merged result
    require_approval: bool = False  # a human approves each submission before it is queued
    keep_going: bool = False  # nudge idle agents until their budget runs out
    stagger_seconds: int = 0  # delay between agent starts, so later agents see earlier posts
    host: str = "127.0.0.1"
    port: int = 8787


@dataclass
class Limits:
    """0 means no cap."""

    max_turns: int = 20  # per agent
    max_tokens: int = 0  # per agent, input + output
    max_usd: float = 0  # per agent (only harnesses that report cost)
    max_usd_per_turn: float = 0  # passed to Claude Code as its own per-call budget
    max_run_minutes: int = 0
    max_run_usd: float = 0
    turn_timeout_minutes: int = 30
    test_timeout_minutes: int = 15
    max_parallel: int = 8  # agents running a turn at the same time
    max_open_submissions: int = 2  # per agent
    max_post_chars: int = 1200
    idle_nudges: int = 2  # "continue" prompts in a row with nothing new on the board


@dataclass
class AgentSpec:
    name: str
    harness: str
    model: str = ""
    lane: str = ""
    prompt: str = ""
    count: int = 1
    # Claude Code only
    permission_mode: str = "acceptEdits"
    allowed_tools: list[str] = field(
        default_factory=lambda: ["Bash", "Read", "Edit", "Write", "Glob", "Grep"]
    )
    # Codex only
    sandbox: str = "workspace-write"
    # "command" harness only: shell command, prompt on stdin (for scripted tests)
    command: str = ""


@dataclass
class Config:
    run: Run
    limits: Limits
    agents: list[AgentSpec]
    lanes: dict[str, str]
    tasks: list[dict]
    data_dir: Path

    @property
    def integration_branch(self) -> str:
        return f"swarm/{self.run.name}/main"

    def branch(self, agent: str) -> str:
        return f"swarm/{self.run.name}/{agent}"

    def worktree(self, agent: str) -> Path:
        return self.data_dir / "worktrees" / agent


def _build(cls, data: dict, where: str):
    try:
        return cls(**data)
    except TypeError as e:
        raise ConfigError(f"{where}: {e}") from None


def load(path: str | Path) -> Config:
    path = Path(path).resolve()
    raw = tomllib.loads(path.read_text())
    unknown = set(raw) - {"run", "limits", "agents", "lanes", "tasks"}
    if unknown:
        raise ConfigError(f"unknown top-level keys: {sorted(unknown)}")
    run = _build(Run, raw.get("run", {}), "[run]")
    if not NAME.match(run.name):
        raise ConfigError(f"[run] name {run.name!r} must match {NAME.pattern}")
    run.repo = str((path.parent / run.repo).resolve())
    check = ["git", "-C", run.repo, "rev-parse", "--verify", "-q", f"{run.base_branch}^{{commit}}"]
    if subprocess.run(check, capture_output=True, check=False).returncode:
        raise ConfigError(f"[run] repo {run.repo} is not a git repo with branch {run.base_branch!r}")

    agents: list[AgentSpec] = []
    for item in raw.get("agents", []):
        spec = _build(AgentSpec, item, "[[agents]]")
        if spec.harness not in HARNESSES:
            raise ConfigError(f"agent {spec.name}: harness must be one of {sorted(HARNESSES)}")
        if spec.harness == "command" and not spec.command:
            raise ConfigError(f"agent {spec.name}: the command harness needs a command")
        names = [spec.name] if spec.count == 1 else [f"{spec.name}{i}" for i in range(1, spec.count + 1)]
        agents += [AgentSpec(**{**spec.__dict__, "name": n, "count": 1}) for n in names]
    if not agents:
        raise ConfigError("define at least one [[agents]] entry")
    seen: set[str] = set()
    for a in agents:
        if not NAME.match(a.name) or a.name in RESERVED or a.name in seen:
            raise ConfigError(f"agent name {a.name!r} is invalid, reserved or duplicated")
        seen.add(a.name)

    lanes = raw.get("lanes", {})
    for a in agents:
        if a.lane and not NAME.match(a.lane):
            raise ConfigError(f"agent {a.name}: lane {a.lane!r} must match {NAME.pattern}")
    return Config(
        run=run,
        limits=_build(Limits, raw.get("limits", {}), "[limits]"),
        agents=agents,
        lanes=lanes,
        tasks=raw.get("tasks", []),
        data_dir=path.parent / ".swarm" / run.name,
    )
