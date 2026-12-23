"""Keeping secrets out of what is stored: incidents, event logs, agent logs and exports all pass through
`mask`. A secret is a value that matches one of PATTERNS or a pattern a mod registered with
`mods.secret(pattern)` (the last group of a pattern is the value; without groups, the whole match), or a
token the run itself issued. It keeps its first four characters and the rest become stars.

Text that was JSON-encoded is masked too: a quote may be escaped (`\\"`) and a newline may be `\\n`."""

import re
from functools import partial

Q = r"\\?[\"']?"  # an optional quote, escaped when the text is JSON
# The keyword and the rest of the name, bounded: an unbounded run here costs quadratic time on a long word.
NAME = r"(?:token|secret|passw(?:or)?d|api[_-]?key|access[_-]?key|private[_-]?key|credentials?)[A-Za-z0-9_-]{0,40}"  # fmt: skip
PATTERNS = [
    r"\bsk-[A-Za-z0-9_-]{16,}",  # OpenAI, Anthropic
    r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b",  # AWS access key ids
    r"\bgh[pousr]_[A-Za-z0-9]{20,}",  # GitHub
    r"\bgithub_pat_[A-Za-z0-9_]{22,}",  # GitHub fine-grained
    r"\bxox[abposr]-[A-Za-z0-9-]{10,}",  # Slack
    r"\bAIza[0-9A-Za-z_-]{35}",  # Google
    r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}",  # JWT
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----([\s\S]+?)-----END [A-Z ]*PRIVATE KEY-----",  # PEM
    r"\b[a-z][a-z0-9+.-]*://[^\s/:@]+:([^\s/@]+)@",  # the password in https://user:password@host
    rf"(?i)\bauthorization{Q}\s*[=:]\s*{Q}(?:basic|bearer|token)\s+([A-Za-z0-9._~+/=-]{{8,}})",
    r"(?i)\bBearer\s+([A-Za-z0-9._~+/=-]{16,})",
    # NAME=value, NAME: value, "NAME": "value"; a number alone is a setting (max_tokens=100000000)
    rf"(?i){NAME}{Q}\s*[=:]\s*{Q}(?!\d+\b)([^\s\"'\\]{{8,}})",
]
BUILT_IN = [re.compile(p) for p in PATTERNS]


def hide(value: str) -> str:
    return value[:4] + "*" * (len(value) - 4)


def mask(text: str, extra: list[str] = (), known: list[str] = ()) -> str:
    for rx in [*BUILT_IN, *map(re.compile, extra)]:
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
