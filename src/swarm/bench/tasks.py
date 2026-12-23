"""The three benchmark tasks. Each is made from a seed and a size: the same two give the same task."""

import random
from dataclasses import dataclass, field


@dataclass
class Task:
    name: str
    goal: str
    files: dict[str, str]  # the workspace, as agents see it
    parts: list[dict]  # {title, body, deps}; deps are 1-based positions in this list
    expected: dict  # what the hidden evaluation compares against; never in the workspace
    reference: dict[str, str]  # a full solution as files to add to the workspace; never in the workspace
    test_command: str = ""
    eval_args: list[str] = field(default_factory=list)


def names(rng: random.Random, firsts: list[str], kinds: list[str], n: int, sep: str) -> list[str]:
    """`n` distinct names from (first, kind) pairs; past the last pair a number is appended."""
    laps = n // (len(firsts) * len(kinds)) + 1
    pool = [f"{a}{sep}{k}" + (f"{sep}{i}" if i else "") for i in range(laps) for a in firsts for k in kinds]
    return rng.sample(pool, n)


def generate(name: str, seed: int, size: int = 1) -> Task:
    from . import code, data, document

    if size < 1:
        raise ValueError("size must be at least 1")
    return {"code": code, "document": document, "data": data}[name].generate(seed, size)


NAMES = ["code", "document", "data"]
