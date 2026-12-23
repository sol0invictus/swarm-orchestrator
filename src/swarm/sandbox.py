"""Run agent turns and the merge gate's commands in containers, or confined by the OS, instead of loose on this machine.

Each turn is one `docker run --rm`: the container sees the agent's own git view (gitview.py), the
agent's notes and a home folder of its own, all at the same paths as on this machine, and nothing else.
Other agents' work, your home folder, the repository's git directory and the run's database are not
there. The gate's commands see only the export they run on."""

import os
import platform
import shlex
import shutil
import uuid
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from . import guard, mods
from .config import Config

# The git identity inside a container, where this machine's git config does not exist.
IDENTITY = ("GIT_AUTHOR_NAME", "GIT_COMMITTER_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_EMAIL")


mods.sandbox("none")(None)
mods.sandbox("ssh")(None)  # turns run through remote.py; the gate and the eval run here, confined by the OS
LOOPBACK = ("127.0.0.1", "localhost")
OS_TOOL = {"Darwin": "sandbox-exec", "Linux": "bwrap"}


def unavailable(kind: str) -> str:
    """Why this kind of sandbox cannot be used on this machine, or ''. Kind "ssh" confines the merge
    gate and the eval, which run here, with the OS sandbox."""
    if kind == "ssh" and (why := unavailable("os")):
        return f'[sandbox] kind = "ssh" runs the merge gate and the eval here, confined by the OS: {why}'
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
    `argv` must see `workdir` and `mounts` at the same paths (":ro" ones read-only), `env` and `secrets`
    as variables, and nothing else of this machine. With kind "ssh", turns run on the hosts and what
    runs here (the gate, the eval) is confined by the OS; with "none", nothing is confined."""
    kind = "os" if cfg.sandbox.kind == "ssh" else cfg.sandbox.kind
    if kind == "none":
        return argv, {**os.environ, **env, **(secrets or {})}
    return mods.sandbox.get(kind)(cfg, label, argv, workdir, mounts, env, secrets)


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


def _within(path: str, folder: str) -> bool:
    return path == folder or path.startswith(folder.rstrip("/") + "/")


# Where this machine keeps credentials, under the home folder: never readable by a confined command.
CREDENTIALS = (
    ".ssh", ".aws", ".config/gh", ".netrc", ".gnupg", "Library/Keychains", ".git-credentials", ".docker",
    ".kube", ".config/gcloud", ".azure", ".pypirc", ".npmrc", ".codex/auth.json",
)  # fmt: skip


@dataclass
class Policy:
    """What one confined command may touch. Writes go to `rw` and scratch space only; reads go anywhere
    but `deny`, except to `rw` and `ro`; `ports` are the only ones of this machine it may connect to,
    or None for an open network."""

    rw: list[str]
    ro: list[str]
    deny: list[str]
    ports: list[int] | None


def policy(cfg: Config, label: str, workdir: Path, mounts: list[Path | str], env: dict[str, str]) -> Policy:
    """The one place a confined command's reach is decided, for turns and for what the controller runs
    on the agents' work (gate steps, preflight, `swarm verify --run`, the eval, git in a view). Mounts
    that end in ":ro" are read-only. Every such command runs agent-written code, so all get the turn's
    network policy; only the eval (label "eval") may read the eval's own files."""
    asked = [*map(str, mounts), *map(str, cfg.sandbox.mounts)]
    rw = [_real(workdir), *(_real(m) for m in asked if not m.endswith(":ro"))]
    ro = [_real(m) for m in asked if m.endswith(":ro")]
    return Policy(rw, ro, denied(cfg, label), reach(cfg, env))


def denied(cfg: Config, label: str) -> list[str]:
    """What a confined command may not read: the swarm's state (every run of the project, the hub's
    home), the project's run configs, the repository's git directory, the credential stores, and,
    except for the eval itself, the hidden eval's files. A deny list, not an allow list: a model's
    harness, toolchains and their caches live in too many places to name."""
    home, base = Path.home(), cfg.project_dir.parent
    paths = [
        cfg.project_dir, cfg.data_dir, Path(os.environ.get("SWARM_HOME", home / ".swarm")),
        Path(cfg.run.repo) / ".git", *base.glob("*.toml"), *(home / c for c in CREDENTIALS),
        *(eval_files(cfg) if label != "eval" else []),
    ]  # fmt: skip
    return sorted({_real(p) for p in paths if os.path.lexists(p)})


def eval_files(cfg: Config) -> list[Path]:
    """The paths the eval command names that are not programs, and the folder of each such file unless
    that folder holds the project, the repository or the home folder."""
    base = cfg.project_dir.parent
    keep = [_real(p) for p in (base, cfg.run.repo, cfg.data_dir, Path.home())]
    try:
        words = shlex.split(cfg.eval.command)
    except ValueError:
        words = cfg.eval.command.split()
    out = []
    for word in words:
        p = Path(word) if os.path.isabs(word) else base / word
        if not p.exists() or (p.is_file() and os.access(p, os.X_OK)):
            continue
        for q in (p, p.parent) if p.is_file() else (p,):
            if not any(_within(k, _real(q)) for k in keep):
                out.append(q)
    return out


def profile(p: Policy) -> str:
    """A macOS sandbox profile for `p`. Later rules win: scratch space opens before the denied folders
    shut (a run's data folder may sit in the temp dir), the command's own folders open after them (they
    are in the data folder), and a denied path inside an own folder shuts again last. A denied path's
    contents cannot be read or listed, but its metadata can: git resolves the path of a folder of its
    own by looking at each folder above it."""
    scratch = " ".join(_quoted(_real(d)) for d in guard.scratch())
    own = [*p.rw, *p.ro]
    again = [d for d in p.deny if any(d != o and _within(d, o) for o in own)]
    deny = " ".join(_quoted(d) for d in p.deny)
    return "\n".join([
        "(version 1)", "(allow default)", "(deny file-write*)",
        f'(allow file-write* {scratch} (literal "/dev/null") (literal "/dev/tty") (literal "/dev/dtracehelper")'
        + ' (regex #"^/dev/(fd/[0-9]+|ttys[0-9]+)$"))',
        f"(deny file-read* file-write* {deny})\n(allow file-read-metadata {deny})" if deny else "",
        f"(allow file-read* file-write* {' '.join(_quoted(d) for d in p.rw)})" if p.rw else "",
        f"(allow file-read* {' '.join(_quoted(d) for d in p.ro)})" if p.ro else "",
        f"(deny file-read* file-write* {' '.join(_quoted(d) for d in again)})" if again else "",
        "(deny network-outbound)" if p.ports is not None else "",
        *(f'(allow network-outbound (remote ip "localhost:{port}"))' for port in p.ports or []),
    ])  # fmt: skip


def bwrap_args(p: Policy) -> list[str]:
    """The same confinement for bubblewrap: the disk read-only, scratch writable, the denied paths
    covered (a folder by an empty tmpfs, a file by /dev/null), then the own folders bound back."""

    def hide(paths: list[str]) -> list[str]:
        return [
            a for d in paths for a in (["--tmpfs", d] if os.path.isdir(d) else ["--ro-bind", "/dev/null", d])
        ]

    a = ["bwrap", "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--die-with-parent"]
    for d in (_real(d) for d in guard.scratch()):
        a += ["--bind", d, d] if os.path.isdir(d) else []
    a += hide(p.deny)
    for d in p.rw:
        a += ["--bind", d, d]
    for d in p.ro:
        a += ["--ro-bind", d, d]
    own = [*p.rw, *p.ro]
    return a + hide([d for d in p.deny if any(d != o and _within(d, o) for o in own)])


def reach(cfg: Config, env: dict[str, str]) -> list[int] | None:
    """The ports of this machine a confined command may connect to, or None for any: the swarm API's
    and, with network = "model", the controller's proxy to the allowed hosts (named in HTTPS_PROXY)."""
    if cfg.sandbox.network == "open":
        return None
    proxy = env.get("HTTPS_PROXY", "").rpartition(":")[2]
    return [cfg.run.port, *([int(proxy)] if proxy.isdigit() else [])]


@mods.sandbox("os")
def confined(
    cfg: Config, label: str, argv: list[str], workdir: Path, mounts: list[Path | str],
    env: dict[str, str], secrets: dict[str, str] | None = None,
) -> tuple[list[str], dict[str, str]]:  # fmt: skip
    """Run on this machine, confined by the OS to `policy`. The environment is this process's, with
    `env` over it."""
    p, full = policy(cfg, label, workdir, mounts, env), {**os.environ, **env, **(secrets or {})}
    if platform.system() == "Darwin":
        return ["sandbox-exec", "-p", profile(p), *argv], full
    return [*bwrap_args(p), "--chdir", str(workdir), *argv], full
