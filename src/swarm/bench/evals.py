"""The hidden evaluations. `python3 evals.py <task> <expected.json>` runs in a workspace and prints a score
from 0 to 1 as its last line. Standard library only: this file is copied next to the expected answers,
outside the workspace."""

import csv
import importlib
import json
import re
import sys
from pathlib import Path


def code(expected: dict) -> float:
    sys.path.insert(0, ".")
    scores = []
    for module, functions in expected.items():  # module -> function -> [[args, want], ...]
        try:
            mod = importlib.import_module(module)
        except Exception:  # noqa: BLE001 - whatever an agent's module does on import scores 0 for its functions
            mod = None
        for name, cases in functions.items():
            ok = 0
            for args, want in cases:
                try:
                    ok += getattr(mod, name)(*args) == want
                except Exception:  # noqa: BLE001, S110 - a function that raises fails its case
                    pass
            scores.append(ok / len(cases))
    return sum(scores) / len(scores)


def _read(path: Path) -> str:
    return path.read_text() if path.is_file() else ""


def _numbers(text: str) -> list[str]:
    return [n for n in re.findall(r"\d+", text) if int(n) > 20]


def document(expected: dict) -> float:
    guide = Path("guide")
    sections = expected["sections"]  # slug -> {title, facts}
    texts = {slug: _read(guide / f"{slug}.md") for slug in sections}
    facts = [(slug, f) for slug, s in sections.items() for f in s["facts"]]
    found = sum(1 for slug, f in facts if f in texts[slug])
    everything = " ".join(texts.values()) + _read(guide / "index.md")
    numbers = _numbers(everything)
    clean = 1 - sum(1 for n in numbers if n not in expected["allowed"]) / len(numbers) if numbers else 0
    titled = sum(1 for slug, s in sections.items() if texts[slug].strip().startswith(f"# {s['title']}"))
    index = _read(guide / "index.md")
    linked = sum(1 for slug in sections if f"({slug}.md)" in index)
    structure = (titled + linked) / (2 * len(sections))
    return 0.6 * found / len(facts) + 0.2 * clean + 0.2 * structure


def _rows(path: Path) -> list[list[str]] | None:
    try:
        with open(path, newline="") as f:
            return [[c.strip() for c in row] for row in csv.reader(f) if row]
    except OSError:
        return None


def _same(got: list[list[str]] | None, want: list[list[str]]) -> bool:
    def norm(rows):
        return sorted((r[0], r[1], int(r[2]), round(float(r[3]), 2)) for r in rows[1:])

    try:
        return bool(got) and got[0] == want[0] and norm(got) == norm(want)
    except (ValueError, IndexError):
        return False


def data(expected: dict) -> float:
    parts = [_same(_rows(Path("clean") / name), rows) for name, rows in expected["clean"].items()]
    try:
        got = json.loads(_read(Path("summary.json")))
        parts.append(all(abs(float(got[k]) - v) < 0.005 for k, v in expected["summary"].items()))
    except (ValueError, KeyError, TypeError):
        parts.append(False)
    products = _rows(Path("products.csv"))
    parts.append(bool(products) and products == expected["products"])
    return sum(parts) / len(parts)


if __name__ == "__main__":
    task, path = sys.argv[1:3]
    print(globals()[task](json.loads(Path(path).read_text())))
