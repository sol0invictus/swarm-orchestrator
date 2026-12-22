"""Run agent turns and the merge gate's commands in containers instead of on this machine.

Each turn is one `docker run --rm`: the container sees the agent's own worktree, the repository's git
directory (a worktree cannot commit without it), the agent's notes and a home folder of its own, all at
the same paths as on this machine, and nothing else. Other agents' worktrees, your home folder and the
run's database are not there."""

import os
import uuid
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from . import mods
from .config import Config

# The git identity inside a container, where this machine's git config does not exist.
IDENTITY = ("GIT_AUTHOR_NAME", "GIT_COMMITTER_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_EMAIL")


mods.sandbox("none")(None)
mods.sandbox("ssh")(None)  # turns run through remote.py; the gate and the eval stay on this machine


def on(cfg: Config) -> bool:
    """Commands run in containers."""
    return cfg.sandbox.kind not in ("none", "ssh")


def remote(cfg: Config) -> bool:
    return cfg.sandbox.kind == "ssh"


def url(cfg: Config, here: str) -> str:
    """The controller's address as a container sees it."""
    parts = urlsplit(here)
    return urlunsplit(parts._replace(netloc=f"{cfg.sandbox.host}:{parts.port}"))


def wrap(
    cfg: Config, label: str, argv: list[str], workdir: Path, mounts: list[Path | str],
    env: dict[str, str], secrets: dict[str, str] | None = None,
) -> tuple[list[str], dict[str, str]]:  # fmt: skip
    """(the command that runs `argv` in this run's kind of sandbox, the environment to start it with).
    `argv` must see `workdir` and `mounts` at the same paths, `env` and `secrets` as variables, and
    nothing else of this machine."""
    return mods.sandbox.get(cfg.sandbox.kind)(cfg, label, argv, workdir, mounts, env, secrets)


@mods.sandbox("docker")
def docker(
    cfg: Config, label: str, argv: list[str], workdir: Path, mounts: list[Path | str],
    env: dict[str, str], secrets: dict[str, str] | None = None,
) -> tuple[list[str], dict[str, str]]:  # fmt: skip
    """`secrets` travel in the environment of the container client, not on its command line, so they
    do not show up in `ps`."""
    sb, secrets = cfg.sandbox, secrets or {}
    who = label.split("-")[0]
    mail = f"{who}@swarm.invalid"
    a = [sb.runtime, "run", "--rm", "-i", "--init"]
    a += ["--name", f"swarm-{cfg.run.name}-{label}-{uuid.uuid4().hex[:6]}", "-w", str(workdir)]
    for m in [*mounts, *sb.mounts]:
        a += ["-v", m if ":" in str(m) else f"{m}:{m}"]
    for name, value in {**env, **dict(zip(IDENTITY, (who, who, mail, mail), strict=True))}.items():
        a += ["-e", f"{name}={value}"]
    for name in [*secrets, *(n for n in sb.env if n in os.environ)]:
        a += ["-e", name]
    if sb.cpus:
        a += ["--cpus", str(sb.cpus)]
    if sb.memory:
        a += ["--memory", sb.memory]
    return [*a, *sb.args, sb.image, *argv], {**os.environ, **secrets}
