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
    """The package version, and the git commit the code was loaded from when it is a checkout."""
    try:
        v = version("agent-swarm")
    except PackageNotFoundError:
        v = "unknown"
    here = Path(__file__).parent
    try:
        done = subprocess.run(
            ["git", "-C", str(here), "rev-parse", "--short", "HEAD"],
            check=False,
            capture_output=True,
            text=True,
        )
    except OSError:  # no git on the PATH: the version alone says what code this is
        return v
    return f"{v}+{done.stdout.strip()}" if done.returncode == 0 and done.stdout.strip() else v


def live_set(cfg, setting: str) -> tuple[str, object, object]:
    """Change one `limits.<name>=<value>` of a running orchestrator: (key, was, now). Only limits are
    read where they are used, so only they can change without a restart."""
    from .config import ConfigError, parse_override

    key, value = parse_override(setting)
    section, _, name = key.partition(".")
    if section != "limits":
        raise ConfigError(
            f"{key} cannot change in a running run (only limits.* can): change the config and resume"
        )
    if name not in {f.name for f in fields(cfg.limits)}:
        raise ConfigError(f"no limit called {name}")
    was = getattr(cfg.limits, name)
    if isinstance(value, bool) != isinstance(was, bool) or not isinstance(value, int | float | bool):
        raise ConfigError(f"{key} is {was!r}: give a value of the same kind")
    setattr(cfg.limits, name, type(was)(value))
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
