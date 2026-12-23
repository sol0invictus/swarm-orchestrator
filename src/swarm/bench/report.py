"""`swarm bench report`: compare the organisations on each task from the finished runs of its study."""

import json
import statistics
from pathlib import Path

from ..metrics import CSS, fmt, table
from ..study import load_study
from .make import ORGS
from .tasks import NAMES

METRICS = [  # label, key in a run's summary
    ("hidden score", "eval_final"), ("cost ($)", "usd"), ("wall time (min)", "duration_minutes"),
    ("merged", "merged"), ("rejected", "rejected"),
]  # fmt: skip

STATEMENT = (
    "Each cell is the mean and, with two or more runs, the standard deviation of the runs finished so far; "
    "n is how many. The score is the hidden evaluation of the integration branch at the end. 'vs solo' is "
    "the difference of mean scores, called a difference only when it is larger than the larger spread of "
    "the two cells; with fewer than two runs in a cell nothing can be called. With a deadline the score is the work accepted by the cutoff. Few repeats mean wide "
    "spread: three runs cannot separate organisations that differ by a little. The numbers say how these "
    "organisations did on these tasks with this model and seed. They do not show that one organisation is "
    "better in general, and cost is zero where a harness reports none."
)


def _stats(values: list[float]) -> dict:
    return {
        "n": len(values),
        "mean": statistics.fmean(values) if values else None,
        "sd": statistics.stdev(values) if len(values) > 1 else None,
    }


def collect(root: Path) -> dict:
    """task -> organisation -> metric -> {n, mean, sd}, plus score_per_dollar."""
    out: dict = {}
    for task in NAMES:
        if not (root / task / "study.toml").exists():
            continue
        runs: dict[str, list[dict]] = {}
        for cell in load_study(root / task / "study.toml").cells:
            if (cell.dir / "metrics.json").exists():
                runs.setdefault(cell.variant, []).append(
                    json.loads((cell.dir / "metrics.json").read_text())["summary"]
                )
        out[task] = {}
        for org in [o for o in ORGS if o in runs]:
            cell = {
                label: _stats([r[key] for r in runs[org] if r.get(key) is not None]) for label, key in METRICS
            }
            per_dollar = [
                r["eval_final"] / r["usd"]
                for r in runs[org]
                if r.get("eval_final") is not None and r.get("usd")
            ]
            out[task][org] = {**cell, "score per dollar": _stats(per_dollar)}
    return out


def _text(s: dict) -> str:
    if s["mean"] is None:
        return "-"
    return fmt(s["mean"]) + (f" ± {fmt(s['sd'])}" if s["sd"] is not None else "") + f" (n={s['n']})"


def versus_solo(cells: dict, org: str) -> str:
    solo, mine = cells.get("solo", {}).get("hidden score"), cells[org]["hidden score"]
    if org == "solo" or not solo or solo["mean"] is None or mine["mean"] is None:
        return "-"
    gap = mine["mean"] - solo["mean"]
    spread = max(solo["sd"] or 0, mine["sd"] or 0)
    known = solo["sd"] is not None and mine["sd"] is not None
    return f"{gap:+.2f}" + (
        "" if known and abs(gap) > spread else " (within spread)" if known else " (too few runs)"
    )


def report(root: str | Path) -> Path:
    root = Path(root).resolve()
    data = collect(root)
    if not any(data.values()):
        raise SystemExit(f"no finished runs under {root}")
    (root / "summary.json").write_text(json.dumps(data, indent=2))
    labels = [label for label, _ in METRICS] + ["score per dollar"]
    page = (
        f'<!doctype html><meta charset="utf-8"><title>Benchmark</title><style>{CSS}</style><h1>Benchmark</h1>'
    )
    page += f'<p class="dim">{STATEMENT}</p>'
    for task, orgs in data.items():
        rows = [
            [org, *[_text(cells[label]) for label in labels], versus_solo(orgs, org)]
            for org, cells in orgs.items()
        ]
        page += f"<h2>{task}</h2>" + table(
            ["organisation", *labels, "vs solo"], rows, set(range(1, len(labels) + 2))
        )
    (root / "report.html").write_text(page)
    return root / "report.html"
