"""The benchmark: deterministic tasks, hidden evaluations that score 0 and 1, equal budgets, a report."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest
from conftest import free_port, run_to_finish

from swarm.bench.make import ORGS, make, organisations
from swarm.bench.report import collect, report
from swarm.bench.tasks import NAMES, generate
from swarm.config import load
from swarm.controller import Controller
from swarm.db import DB
from swarm.metrics import write_report
from swarm.study import load_study


def _tree(root: Path) -> dict[str, str]:
    return {
        str(p.relative_to(root)): p.read_text()
        for p in sorted(root.rglob("*"))
        if p.is_file() and ".git" not in p.parts
    }


def _score(home: Path, workspace: Path) -> float:
    command = load(home / "swarm.toml").eval.command
    out = subprocess.run(
        command, shell=True, cwd=workspace, capture_output=True, text=True, check=True
    ).stdout
    return float(out.split()[-1])


@pytest.fixture
def bench(tmp_path):
    make(tmp_path / "b", seed=7, repeats=2)
    return tmp_path / "b"


@pytest.mark.parametrize("name", NAMES)
def test_generation_is_deterministic_and_has_enough_parts(name):
    a, b, c = generate(name, 3), generate(name, 3), generate(name, 4)
    assert (a.files, a.parts, a.expected, a.reference) == (b.files, b.parts, b.expected, b.reference)
    assert a.expected != c.expected
    assert len(a.parts) == 12
    assert 2 <= sum(1 for p in a.parts if p["deps"]) <= 4  # a few parts wait for others


@pytest.mark.parametrize("name", NAMES)
def test_hidden_evaluation_is_zero_untouched_and_one_on_the_reference(bench, tmp_path, name):
    home = bench / name
    assert _score(home, home / "repo") == 0
    solved = tmp_path / "solved"
    shutil.copytree(home / "repo", solved, ignore=shutil.ignore_patterns(".git"))
    shutil.copytree(home / "reference", solved, dirs_exist_ok=True)
    assert _score(home, solved) == 1
    assert not list((home / "repo").rglob("expected.json")) and not (home / "repo" / "reference").exists()


def test_document_evaluation_punishes_invented_numbers_and_missing_sections(bench, tmp_path):
    home = bench / "document"
    solved = tmp_path / "solved"
    shutil.copytree(home / "reference", solved)
    first = min((solved / "guide").glob("*.md"))
    first.write_text(first.read_text() + "It handles 777777 units.\n")
    assert 0.9 < _score(home, solved) < 1
    (solved / "guide" / "index.md").unlink()
    assert _score(home, solved) < 0.95


def test_every_organisation_has_the_same_total_budget_and_loads(bench):
    totals = set()
    for settings in organisations(48, 8.0).values():
        cfg = load(bench / "code" / "swarm.toml", settings | {"run.port": free_port()})
        agents = [t for t in cfg.templates.values() if t.count]
        totals.add(
            (
                sum(t.count for t in agents) * cfg.limits.max_turns,
                sum(t.count for t in agents) * cfg.limits.max_usd,
                cfg.limits.max_run_usd,
            )
        )
    assert totals == {(48, 8.0, 8.0)}
    solo, flat, tree, quiet = (organisations(48, 8.0)[o] for o in ORGS)
    assert solo["agents.worker.count"] == 1 and flat["agents.worker.count"] == 4
    assert tree["agents.worker.count"] + tree["agents.lead.count"] == 4 and tree["org.claim"] == "assigned"
    assert quiet["run.board"] is False and flat.get("run.board", True)


def test_study_per_task_has_the_four_organisations_and_repeats(bench):
    for name in NAMES:
        study = load_study(bench / name / "study.toml")
        assert [c.variant for c in study.cells] == [o for o in ORGS for _ in range(2)]


SOLVE = """
cat > /dev/null
test -f done.flag && exit 0
cp {ref}/stringkit.py stringkit.py && touch done.flag
git add stringkit.py && git commit -qm all && swarm submit "all functions"
for i in $(seq 1 12); do swarm claim $i && swarm done $i --result ok; done
"""


def test_report_builds_from_a_scripted_run(bench, tmp_path):
    home = bench / "code"
    script = tmp_path / "solve.sh"
    script.write_text(SOLVE.format(ref=home / "reference"))
    repo = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", str(home / "repo"), str(repo)], check=True)
    cfg = load(home / "swarm.toml", {
        "run.repo": str(repo), "run.port": free_port(), "limits.poll_seconds": 0.2, "limits.max_turns": 3,
        "agents.worker.harness": "command", "agents.worker.command": f"bash {script}",
    }, data_dir=tmp_path / "run")  # fmt: skip
    cfg.data_dir.mkdir(parents=True)
    db = DB(cfg.data_dir / "swarm.db")
    ctl = Controller(cfg, db)
    ctl.setup()
    run_to_finish(cfg, db, ctl)
    metrics = write_report(db, cfg.data_dir)
    assert metrics["summary"]["eval_final"] == 1 and metrics["summary"]["merged"] == 1

    for cell in load_study(home / "study.toml").cells:
        if cell.variant in ("solo", "flat") and cell.repeat == 1:
            cell.dir.mkdir(parents=True)
            shutil.copy(cfg.data_dir / "metrics.json", cell.dir / "metrics.json")
    data = collect(bench)
    assert set(data["code"]) == {"solo", "flat"} and "document" in data and not data["document"]
    assert data["code"]["solo"]["hidden score"] == {"n": 1, "mean": 1, "sd": None}
    page = report(bench).read_text()
    assert "too few runs" in page and "do not show that one organisation is better" in page
    assert json.loads((bench / "summary.json").read_text())["code"]["flat"]["merged"]["mean"] == 1
