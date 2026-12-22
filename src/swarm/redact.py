"""Keeping secrets out of what is stored: incidents, event logs, agent logs and exports all pass through
`mask`. A secret is a value that matches one of PATTERNS or a pattern a mod registered with
`mods.secret(pattern)` (the last group of a pattern is the value; without groups, the whole match), or a
token the run itself issued. It keeps its first four characters and the rest become stars."""

import re
from functools import partial

PATTERNS = [
    r"\bsk-[A-Za-z0-9_-]{16,}",
    r"\bAKIA[0-9A-Z]{16}\b",
    r"\bgh[pousr]_[A-Za-z0-9]{20,}",
    r"(?i)\bBearer\s+([A-Za-z0-9._~+/=-]{16,})",
    r"(?i)\b[a-z_]*(?:token|secret|password|api[_-]?key)\b\\?[\"']?\s*[=:]\s*\\?[\"']?([^\s\"'\\]{8,})",
]


def hide(value: str) -> str:
    return value[:4] + "*" * (len(value) - 4)


def mask(text: str, extra: list[str] = (), known: list[str] = ()) -> str:
    for pattern in [*PATTERNS, *extra]:
        rx = re.compile(pattern)
        text = rx.sub(partial(_inside, groups=rx.groups), text)
    for value in known:
        if len(value) >= 8:
            text = text.replace(value, hide(value))
    return text


def _inside(m: re.Match, *, groups: int) -> str:
    """The match with its value (the last group, or all of it) hidden."""
    i = groups or 0
    start, end = m.span(i)
    whole = m.group(0)
    offset = m.start(0)
    return whole[: start - offset] + hide(m.group(i)) + whole[end - offset :]
