"""Run agent turns and the merge gate's commands in containers, or confined by the OS, instead of loose on this machine.

Each turn is one `docker run --rm`: the container sees the agent's own worktree, the repository's git
directory (a worktree cannot commit without it), the agent's notes and a home folder of its own, all at
the same paths as on this machine, and nothing else. Other agents' worktrees, your home folder and the
run's database are not there."""

import os
import platform
import shutil
import uuid
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from . import guard, mods
from .config import Config

# The git identity inside a container, where this machine's git config does not exist.
IDENTITY = ("GIT_AUTHOR_NAME", "GIT_COMMITTER_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_EMAIL")


mods.sandbox("none")(None)
mods.sandbox("ssh")(None)  # turns run through remote.py; the gate and the eval stay on this machine
LOOPBACK = ("127.0.0.1", "localhost")
OS_TOOL = {"Darwin": "sandbox-exec", "Linux": "bwrap"}


def unavailable(kind: str) -> str:
    """Why this kind of sandbox cannot be used on this machine, or ''."""
    if kind != "os":
        return ""
    tool = OS_TOOL.get(platform.system())
    if not tool:
        return f'[sandbox] kind = "os" works on macOS (sandbox-exec) and Linux (bwrap), not on {platform.system()}'
    return "" if shutil.which(tool) else f'[sandbox] kind = "os" needs `{tool}`, which is not installed'


def unenforceable(sb, run) -> str:
    """Why `sb.network` cannot be enforced by this kind of sandbox here, or ''. A host name cannot be
    filtered by the OS itself: the agent may reach only the swarm API and, for "model", the controller's proxy."""
    if sb.network == "open":
        return ""
    if sb.network not in ("model", "none"):
        return f'[sandbox] network must be "open", "model" or "none", not "{sb.network}"'
    if sb.kind != "os" or platform.system() != "Darwin":
        return f'[sandbox] network = "{sb.network}" works with kind = "os" on macOS only, not {sb.kind} on {platform.system()}'
    if run.host not in LOOPBACK:
        return f'[sandbox] network = "{sb.network}" needs [run] host = "127.0.0.1": the swarm API is the one address left open'
    if sb.network == "model" and not sb.allow:
        return (
            '[sandbox] network = "model" needs allow: the model provider\'s hosts, e.g. ["api.anthropic.com"]'
        )
    return ""


def on(cfg: Config) -> bool:
    """Commands run in containers."""
    return cfg.sandbox.kind not in (
        "none",
        "ssh",
    )  # `os` is on: homes, the notes and the gate are as in a container


def remote(cfg: Config) -> bool:
    return cfg.sandbox.kind == "ssh"


def url(cfg: Config, here: str) -> str:
    """The controller's address as a container sees it."""
    if cfg.sandbox.kind == "os":
        return here  # the same machine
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


def _real(path: Path | str) -> str:
    return os.path.realpath(str(path).split(":")[0])


def _quoted(path: str) -> str:
    return '(subpath "' + path.replace("\\", "\\\\").replace('"', '\\"') + '")'


def profile(
    data_dir: Path,
    rw: list[str],
    ro: list[str],
    ports: list[int] | None = None,
    hidden: list[str] | None = None,
) -> str:
    """A macOS sandbox profile: everything may be read; writes only to `rw`, the scratch folders and
    the terminal; and nothing under the run's data folder is read or written except `rw` and `ro`.
    Later rules win, so the data folder is shut after scratch space (a test or a temp dir may sit inside
    one) and opened again for the agent's own folders. With `ports`, connections go to those ports of
    this machine and nowhere else. `hidden` folders are not read at all."""
    scratch = " ".join(_quoted(_real(p)) for p in guard.scratch())
    own = " ".join(_quoted(p) for p in rw)
    return "\n".join([
        "(version 1)", "(allow default)", "(deny file-write*)",
        f'(allow file-write* {scratch} (literal "/dev/null") (literal "/dev/tty") (literal "/dev/dtracehelper")'
        + ' (regex #"^/dev/(fd/[0-9]+|ttys[0-9]+)$"))',
        f"(deny file-read* file-write* {_quoted(_real(data_dir))})",
        f"(allow file-read* file-write* {own})" if own else "",
        f"(allow file-read* {' '.join(_quoted(p) for p in ro)})" if ro else "",
        f"(deny file-read* file-write* {' '.join(_quoted(p) for p in hidden)})" if hidden else "",
        "(deny network-outbound)" if ports is not None else "",
        *(f'(allow network-outbound (remote ip "localhost:{p}"))' for p in ports or []),
    ])  # fmt: skip


def bwrap_args(data_dir: Path, rw: list[str], ro: list[str], hidden: list[str] | None = None) -> list[str]:
    """The same confinement for bubblewrap: the disk read-only, scratch and own folders writable, the data folder hidden."""
    a = ["bwrap", "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--die-with-parent"]
    for p in (_real(p) for p in guard.scratch()):
        a += ["--bind", p, p] if os.path.isdir(p) else []
    a += ["--tmpfs", _real(data_dir)]
    for p in rw:
        a += ["--bind", p, p]
    for p in ro:
        a += ["--ro-bind", p, p]
    for p in hidden or []:
        a += ["--tmpfs", p]
    return a


def reach(cfg: Config, env: dict[str, str]) -> list[int] | None:
    """The ports an agent's turn may connect to, or None for any. Only turns (they know the swarm API's
    address) are held to `sandbox.network`; the gate's and the eval's commands are not."""
    if cfg.sandbox.network == "open" or "SWARM_URL" not in env:
        return None
    proxy = env.get("HTTPS_PROXY", "").rpartition(":")[2]
    return [cfg.run.port, *([int(proxy)] if proxy.isdigit() else [])]


@mods.sandbox("os")
def confined(
    cfg: Config, label: str, argv: list[str], workdir: Path, mounts: list[Path | str],
    env: dict[str, str], secrets: dict[str, str] | None = None,
) -> tuple[list[str], dict[str, str]]:  # fmt: skip
    """Run on this machine, with the OS stopping writes outside the folders in `mounts` (and scratch
    space) and reads of the run's data folder outside them, and of the repository's git directory unless
    it is one of the `mounts` (the gate's is). An agent has its own git view, not that directory. The environment is this process's, with `env` over it."""
    asked = [str(m) for m in cfg.sandbox.mounts]
    rw = [_real(m) for m in [workdir, *mounts, *(m for m in asked if not m.endswith(":ro"))]]
    ro = [_real(m) for m in asked if m.endswith(":ro")]
    full = {**os.environ, **env, **(secrets or {})}
    hidden = [g for g in [_real(Path(cfg.run.repo) / ".git")] if os.path.isdir(g) and g not in rw]
    if platform.system() == "Darwin":
        return ["sandbox-exec", "-p", profile(cfg.data_dir, rw, ro, reach(cfg, env), hidden), *argv], full
    return [*bwrap_args(cfg.data_dir, rw, ro, hidden), "--chdir", str(workdir), *argv], full
