"""The three benchmark tasks. Each is made from a seed: the same seed gives the same task."""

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


def generate(name: str, seed: int) -> Task:
    from . import code, data, document

    return {"code": code, "document": document, "data": data}[name].generate(seed)


NAMES = ["code", "document", "data"]
