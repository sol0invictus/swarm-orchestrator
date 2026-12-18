"""What the swarm tells its agents, as named sections of text (prompts.md).

A run can lay its own file over the built-in one with `[run] prompts`. A section the file leaves out
keeps the built-in text, and a section it leaves empty is switched off, so the instructions an agent
gets are a variable of a study like any other. Unknown sections and placeholders are errors, so a
typo fails when the run is loaded and not silently in the middle of it."""

import hashlib
import json
import re
from pathlib import Path

DEFAULT = Path(__file__).with_name("prompts.md")
HEADING = re.compile(r"^## +(.+?) *$", re.MULTILINE)
PLACEHOLDER = re.compile(r"\{\{(\w+)\}\}")
COMMON = {"goal", "name", "branch", "integration", "notes"}  # usable in every section


class PromptError(ValueError):
    pass


def parse(text: str) -> dict[str, str]:
    """{section: its text}. Whatever comes before the first heading is a comment."""
    parts = HEADING.split(text)[1:]
    return {name: body.strip("\n") for name, body in zip(parts[::2], parts[1::2], strict=True)}


def load(path: str = "", more: dict[str, str] | None = None) -> tuple[dict[str, str], str]:
    """(the sections a run uses, a short hash of them for the run's manifest). `more` are the
    sections the run's mods bring (mods.section)."""
    sections = parse(DEFAULT.read_text())
    taken = sections.keys() & (more or {}).keys()
    if taken:
        raise PromptError(f"a mod's section cannot be named {', '.join(sorted(taken))}: that is built in")
    sections.update(more or {})
    if path:
        try:
            own = parse(Path(path).read_text())
        except OSError as e:
            raise PromptError(f"cannot read {path}: {e.strerror}") from None
        for name, text in own.items():
            if name not in sections:
                raise PromptError(f"{path}: no section {name!r}; the sections are: {', '.join(sections)}")
            allowed = set(PLACEHOLDER.findall(sections[name])) | COMMON
            unknown = set(PLACEHOLDER.findall(text)) - allowed
            if unknown:
                raise PromptError(
                    f"{path}: section {name!r} cannot use {', '.join(sorted(unknown))}; "
                    f"it has: {', '.join(sorted(allowed))}"
                )
        sections.update(own)
    return sections, hashlib.sha256(json.dumps(sections, sort_keys=True).encode()).hexdigest()[:12]


def fill(sections: dict[str, str], section: str, /, **values) -> str:
    """A section with its placeholders filled in, or '' if the run switched it off."""
    return PLACEHOLDER.sub(lambda m: str(values.get(m.group(1), "")), sections[section])
