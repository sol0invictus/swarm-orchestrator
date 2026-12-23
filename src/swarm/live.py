"""What an operator does to a running orchestrator: change a limit, open the dashboard with a one-time
link, and know which code is running."""

import secrets
import subprocess
import time
from dataclasses import fields
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

LINK_SECONDS = 60


def code_version() -> str:
    """The package version, and the git commit when the code is run from a checkout of agent-swarm
    (not from an install that happens to sit inside some other repository)."""
    try:
        v = version("agent-swarm")
    except PackageNotFoundError:
        v = "unknown"
    here = Path(__file__).resolve().parent
    try:
        done = subprocess.run(
            ["git", "-C", str(here), "rev-parse", "--show-toplevel", "--short", "HEAD"],
            check=False,
            capture_output=True,
            text=True,
        )
    except OSError:  # no git on the PATH: the version alone says what code this is
        return v
    lines = done.stdout.split()
    if done.returncode or len(lines) != 2 or Path(lines[0]).resolve() / "src" / "swarm" != here:
        return v
    return f"{v}+{lines[1]}"


def live_set(cfg, setting: str) -> tuple[str, object, object]:
    """Change one `limits.<name>=<value>` of a running orchestrator: (key, was, now). Only limits are
    read where they are used, so only they can change without a restart, and not those read once at
    the start (`live=False`). The value is checked like the config's own."""
    from .config import ConfigError, parse_override
    from .schema import check_value, unknown

    key, value = parse_override(setting)
    section, _, name = key.partition(".")
    if section != "limits":
        raise ConfigError(
            f"{key} cannot change in a running run (only limits.* can): change the config and resume"
        )
    known = {f.name: f for f in fields(cfg.limits)}
    if name not in known:
        raise unknown("[limits]", name, known)
    if known[name].metadata.get("live") is False:
        raise ConfigError(f"{key} is read only when the run starts: change the config and restart it")
    was = getattr(cfg.limits, name)
    setattr(cfg.limits, name, check_value(f"[limits] {name}", known[name], value))
    return key, was, getattr(cfg.limits, name)


class Links:
    """One-time codes that the dashboard exchanges for the operator's token, so the token itself
    never appears in a URL."""

    def __init__(self) -> None:
        self.codes: dict[str, float] = {}

    def make(self) -> str:
        now = time.time()
        self.codes = {c: t for c, t in self.codes.items() if t > now}
        code = secrets.token_urlsafe(18)
        self.codes[code] = now + LINK_SECONDS
        return code

    def take(self, code: str) -> bool:
        return self.codes.pop(code, 0) > time.time()
