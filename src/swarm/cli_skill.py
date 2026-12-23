"""`swarm install-skill`: put the swarm skill where Claude Code and Codex find it."""

import shutil
import sys
from pathlib import Path

from .errors import SwarmError

SKILL = Path(__file__).parent / "skill"  # SKILL.md and the config it starts from, shipped in the package
NAME = "agent-swarm"  # what the skill and the MCP server are called in a client: not a bare "swarm"
CLIENTS = {"Claude Code": ".claude", "Codex": ".codex"}  # each client's folder in the home directory


def add(sub) -> None:
    p = sub.add_parser("install-skill", help="install the swarm skill for Claude Code and Codex")
    p.add_argument("--link", action="store_true", help="link to this install instead of copying it")
    p.add_argument(
        "--dir", action="append", default=[], help="a skills folder to install into (default: each client's)"
    )


def install(folder: Path, link: bool) -> Path:
    """The skill as `folder`/agent-swarm, replacing an earlier install of it and nothing else."""
    target = folder / NAME
    if target.is_symlink():
        target.unlink()
    elif target.exists():
        if not (target / "SKILL.md").is_file():
            raise SwarmError(f"{target} is not a skill: move it away first")
        shutil.rmtree(target)
    folder.mkdir(parents=True, exist_ok=True)
    target.symlink_to(SKILL) if link else shutil.copytree(SKILL, target)
    return target


def run(a) -> None:
    folders = [Path(d).expanduser() for d in a.dir] or [
        Path.home() / home / "skills" for home in CLIENTS.values() if (Path.home() / home).is_dir()
    ]
    if not folders:
        raise SwarmError("neither ~/.claude nor ~/.codex is here: name a skills folder with --dir")
    for folder in folders:
        print(f"{'linked' if a.link else 'installed'}: {install(folder, a.link)}")
    swarm = Path(sys.executable).parent / "swarm"
    print(
        "The skill uses the swarm MCP server. If it is not registered yet, register it once:\n"
        f"  claude mcp add --scope user {NAME} -- {swarm} mcp\n"
        f"  codex mcp add {NAME} -- {swarm} mcp"
    )
