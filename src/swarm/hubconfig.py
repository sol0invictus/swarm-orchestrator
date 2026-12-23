"""Configs and studies as the hub's page edits them: read, create and change a project's `*.toml`
files, each checked before it is written, and start a study as a process of its own."""

import os
import re
import subprocess
import sys
import tomllib
from pathlib import Path

from .config import parse, read
from .study import parse_study

FILE = re.compile(r"^[\w][\w.-]*\.toml$")
STARTER = """[run]
name = "new-run"
repo = "workspace"          # a git repo, or a missing or empty folder to start a fresh workspace
goal = "Describe the goal here."

[limits]
max_turns = 20              # each agent's turn budget

[[agents]]
name = "worker"
harness = "claude"
"""


def path_of(folder: Path, file: str) -> Path:
    if not FILE.match(file):
        raise ValueError("a config file is named like name.toml, with no folder")
    return folder / file


def check(folder: Path, text: str) -> str:
    """Return "study" or "config" for text that is one, or raise ValueError saying what is wrong.
    Nothing is run or written: no mod is loaded and no workspace is made."""
    try:
        raw = tomllib.loads(text)
    except tomllib.TOMLDecodeError as e:
        raise ValueError(f"not valid TOML: {e}") from None
    if "study" in raw:
        study = parse_study(raw, folder / "study.toml")
        if not study.base.is_file():
            raise ValueError(f"the study's base config {study.base.name} does not exist in this project")
        for cell in {c.variant: c for c in study.cells}.values():
            try:
                read(study.base, cell.overrides)
            except ValueError as e:
                raise ValueError(f"variant {cell.variant}: {e}") from None
        return "study"
    if "agents" not in raw:
        raise ValueError("neither a run config (it has [[agents]]) nor a study (it has [study])")
    parse(raw, folder)
    return "config"


def save(folder: Path, file: str, text: str, new: bool) -> str:
    path = path_of(folder, file)
    if new == path.exists():
        raise ValueError(f"{file} already exists: pick another name" if new else f"no {file} in this project")
    kind = check(folder, text)
    path.write_text(text)
    return kind


def plan(folder: Path, file: str, goal: str, harness: str, model: str) -> str:
    """Ask the planner for a config for `goal` (one model call) and write it as `file`."""
    from .plan import propose

    return propose(goal, path_of(folder, file), ".", harness, model, 6, 20)


def spawn_study(folder: Path, file: str, name: str) -> subprocess.Popen:
    """`swarm study run`, with its output in the study's folder and its pid in `study.pid`. It is in a
    session of its own, so it goes on if the hub stops."""
    out = folder / ".swarm" / "studies" / name
    out.mkdir(parents=True, exist_ok=True)
    cmd = [sys.executable, "-m", "swarm.cli", "study", "run", str(folder / file)]
    with open(out / "study.log", "ab") as log:
        proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True)
    (out / "study.pid").write_text(str(proc.pid))
    return proc


def study_alive(folder: Path, name: str) -> bool:
    """Whether a study of this project is running, by its pid file: true for one an earlier hub started."""
    try:
        os.kill(int((folder / ".swarm" / "studies" / name / "study.pid").read_text()), 0)
        return True
    except (OSError, ValueError):
        return False
