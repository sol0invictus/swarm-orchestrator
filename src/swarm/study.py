"""Studies: run a base config under several variants, several times each, and compare the results.

[study]
name = "review-vs-none"
base = "swarm.toml"
repeats = 3
parallel = 2          # runs at the same time
clone_repo = true     # each run works on its own clone, leaving your repo untouched

[[variants]]
name = "baseline"

[[variants]]
name = "reviewed"
[variants.set]
"merge.required_reviews" = 1
"""

import csv
import json
import socket
import statistics
import subprocess
import sys
import tomllib
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

from .config import NAME, ConfigError, load
from .metrics import CSS, chart, fmt, table
from .schema import checked, make


@dataclass
class Cell:
    variant: str
    repeat: int
    overrides: dict
    dir: Path

    @property
    def name(self) -> str:
        return f"{self.variant}-r{self.repeat}"


@dataclass
class Table:
    """The [study] table."""

    name: str = checked(pattern=NAME)
    base: str = "swarm.toml"
    repeats: int = checked(1, min=1)
    parallel: int = checked(1, min=1)
    clone_repo: bool = True


@dataclass
class Variant:
    name: str = checked(pattern=NAME)
    set: dict = checked({})


@dataclass
class Study:
    name: str
    base: Path
    parallel: int
    clone_repo: bool
    dir: Path
    cells: list[Cell]


def load_study(path: str | Path) -> Study:
    path = Path(path).resolve()
    return parse_study(tomllib.loads(path.read_text()), path)


def parse_study(raw: dict, path: Path) -> Study:
    """A study from its parsed form; `path` is where its file is, or will be."""
    s = make(Table, raw.get("study", {}), "[study]")
    variants = [
        make(Variant, v, f"[[variants]] #{i}")
        for i, v in enumerate(raw.get("variants") or [{"name": "base"}], 1)
    ]
    if len({v.name for v in variants}) != len(variants):
        raise ConfigError("every [[variants]] entry needs a unique name")
    root = path.parent / ".swarm" / "studies" / s.name
    cells = [
        Cell(v.name, r, v.set, root / f"{v.name}-r{r}") for v in variants for r in range(1, s.repeats + 1)
    ]
    return Study(s.name, (path.parent / s.base).resolve(), s.parallel, s.clone_repo, root, cells)


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def run_cell(study: Study, cell: Cell) -> str:
    if (cell.dir / "metrics.json").exists():
        return "already done"
    cell.dir.mkdir(parents=True, exist_ok=True)
    overrides = {
        "run.memory": "run",
        **cell.overrides,
        "run.name": f"{study.name}-{cell.name}",
        "run.port": _free_port(),
    }
    if study.clone_repo:
        base = load(study.base, cell.overrides)
        repo = cell.dir / "repo"
        if not repo.exists():  # a copy with no way back: no remote to push to, no object shared
            cmd = [
                "git",
                "clone",
                "-q",
                "--no-hardlinks",
                "--branch",
                base.run.base_branch,
                base.run.repo,
                str(repo),
            ]
            subprocess.run(cmd, check=True, capture_output=True)
            subprocess.run(
                ["git", "-C", str(repo), "remote", "remove", "origin"], check=True, capture_output=True
            )
        overrides["run.repo"] = str(repo)
    cmd = [sys.executable, "-m", "swarm.cli", "run", str(study.base), "--data-dir", str(cell.dir)]
    for key, value in overrides.items():
        cmd += ["--set", f"{key}={json.dumps(value)}"]
    with open(cell.dir / "run.log", "ab") as log:
        rc = subprocess.run(cmd, stdout=log, stderr=subprocess.STDOUT, check=False).returncode
    return "ok" if rc == 0 else f"failed (exit {rc}), see {cell.dir / 'run.log'}"


def run_study(path: str | Path) -> None:
    study = load_study(path)
    load(study.base)  # fail early on a bad base config
    print(
        f"study {study.name}: {len(study.cells)} runs, {study.parallel} at a time, in {study.dir}", flush=True
    )
    with ThreadPoolExecutor(study.parallel) as pool:
        for cell, result in zip(
            study.cells, pool.map(lambda c: run_cell(study, c), study.cells), strict=True
        ):
            print(f"  {cell.name}: {result}", flush=True)
    print(f"report: {report_study(path)}")


def report_study(path: str | Path) -> Path:
    """Aggregate every finished run of the study into summary.json, runs.csv and report.html."""
    study = load_study(path)
    runs = []
    for cell in study.cells:
        f = cell.dir / "metrics.json"
        if f.exists():
            runs.append((cell, json.loads(f.read_text())))
    if not runs:
        raise ConfigError("no finished runs to report on")
    keys = [
        k
        for k, v in runs[0][1]["summary"].items()
        if isinstance(v, (int, float, type(None))) and not isinstance(v, bool)
    ]
    variants = list(dict.fromkeys(c.variant for c, _ in runs))
    stats: dict[str, dict[str, dict]] = {}
    for key in keys:
        stats[key] = {}
        for v in variants:
            values = [m["summary"].get(key) for c, m in runs if c.variant == v]
            values = [x for x in values if x is not None]
            stats[key][v] = {
                "n": len(values),
                "mean": statistics.fmean(values) if values else None,
                "sd": statistics.stdev(values) if len(values) > 1 else None,
            }
    study.dir.mkdir(parents=True, exist_ok=True)
    (study.dir / "summary.json").write_text(
        json.dumps({"study": study.name, "variants": variants, "metrics": stats}, indent=2)
    )
    with open(study.dir / "runs.csv", "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["variant", "repeat", "finish_reason", *keys])
        for c, m in runs:
            w.writerow(
                [c.variant, c.repeat, m["summary"].get("finish_reason"), *[m["summary"].get(k) for k in keys]]
            )

    def cell_text(st: dict) -> str:
        if st["mean"] is None:
            return "-"
        return fmt(st["mean"]) + (f" ± {fmt(st['sd'])}" if st["sd"] is not None else "")

    rows = [[k, *[cell_text(stats[k][v]) for v in variants]] for k in keys]
    groups = {c.name: c.variant for c, _ in runs}

    def lines(get) -> dict:
        return {c.name: get(m) for c, m in runs}

    charts = [
        chart(
            "Hidden eval score",
            lines(lambda m: [(e["minute"], e["score"]) for e in m["series"]["evals"]]),
            groups=groups,
        ),
        chart(
            "Merged submissions",
            lines(lambda m: [(p["minute"], p["merged"] or 0) for p in m["series"]["samples"]]),
            groups=groups,
        ),
        chart(
            "Tokens",
            lines(
                lambda m: [
                    (p["minute"], (p["tokens_in"] or 0) + (p["tokens_out"] or 0))
                    for p in m["series"]["samples"]
                ]
            ),
            groups=groups,
        ),
        chart(
            "Agents running a turn",
            lines(lambda m: [(p["minute"], p["running"] or 0) for p in m["series"]["samples"]]),
            groups=groups,
        ),
    ]
    n = ", ".join(f"{v}: {sum(1 for c, _ in runs if c.variant == v)}" for v in variants)
    page = (
        f'<!doctype html><meta charset="utf-8"><title>Study {study.name}</title><style>{CSS}</style>'
        f'<h1>Study: {study.name}</h1><div class="dim">Finished runs per variant: {n}. Cells show mean ± sd.</div>'
        f"<h2>Metrics by variant</h2>{table(['metric', *variants], rows, set(range(1, len(variants) + 1)))}"
        f'<h2>Over time (one line per run)</h2><div class="grid">{"".join(charts)}</div>'
    )
    out = study.dir / "report.html"
    out.write_text(page)
    return out
