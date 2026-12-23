"""The benchmark: deterministic tasks, hidden evaluations that score 0 and 1, equal budgets, a report."""

import json
import re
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
def test_generation_is_deterministic_and_scales_with_size(name):
    a, b, c = generate(name, 3), generate(name, 3), generate(name, 4)
    assert (a.files, a.parts, a.expected, a.reference) == (b.files, b.parts, b.expected, b.reference)
    assert a.expected != c.expected
    for size in (1, 2):
        parts = generate(name, 3, size).parts
        assert len(parts) == 12 * size
        assert all(d <= len(parts) for p in parts for d in p["deps"])
    assert 2 <= sum(1 for p in a.parts if p["deps"]) <= 4  # a few parts wait for others
    assert len(generate(name, 3, 2).files) > len(a.files)


@pytest.mark.parametrize("name", NAMES)
def test_every_part_writes_a_file_no_other_part_writes(name):
    task = generate(name, 5, 2)
    paths = [p["title"].removeprefix("Write ") for p in task.parts]
    assert len(set(paths)) == len(paths) and set(paths) <= set(task.reference)


def test_code_modules_differ_and_start_as_stubs():
    task = generate("code", 5, 2)
    modules = {path: text for path, text in task.reference.items() if "from kit import" not in text}
    assert len(modules) == 22 and len(set(modules.values())) == 22
    stubs = [
        text for path, text in task.files.items() if path.startswith("kit/") and path != "kit/__init__.py"
    ]
    assert len(stubs) == 24 and all("NotImplementedError" in text for text in stubs)
    assert "tests/test_kit.py" in task.files and "tests/__init__.py" in task.files


def test_document_current_facts_beat_superseded_ones(bench, tmp_path):
    home = bench / "document"
    solved = tmp_path / "solved"
    shutil.copytree(home / "reference", solved)
    slug = min(p.name for p in (home / "repo" / "notes").iterdir())
    logs = sorted((home / "repo" / "notes" / slug).glob("*.md"))
    assert len(logs) == 6 and all(len(p.read_text().split()) > 200 for p in logs)
    counts: dict[str, int] = {}
    for log in logs:
        for n in re.findall(r"(\d+) units per hour", log.read_text()):
            counts[n] = counts.get(n, 0) + 1
    old = next(
        n for n, c in counts.items() if c == 2
    )  # the earlier rating, stated twice before the re-rating
    page = solved / "guide" / f"{slug}.md"
    page.write_text(page.read_text() + f"It was once rated at {old}.\n")
    assert _score(home, solved) < 1


def test_data_regions_each_have_their_own_quirks(bench):
    raw = bench / "data" / "repo" / "raw"
    notes = {p.name: p.read_text().split("\n", 2)[2] for p in raw.glob("*.md")}
    assert len(notes) == 10
    pairs = [(a, b) for a in notes for b in notes if a < b]
    assert sum(notes[a] != notes[b] for a, b in pairs) >= len(pairs) / 2
    text = " ".join(notes.values())
    assert all(word in text for word in ("dozens", "single items", "VOID", "cents", "dollars"))
    assert len({csv.read_text().splitlines()[0] for csv in raw.glob("*.csv")}) > 3
    assert all(40 <= len(csv.read_text().splitlines()) <= 61 for csv in raw.glob("*.csv"))
    assert "dozens" not in (bench / "data" / "repo" / "FORMAT.md").read_text()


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


def test_deadline_is_in_the_config_and_loads(tmp_path):
    make(tmp_path / "d", minutes=12, size=2)
    cfg = load(tmp_path / "d" / "code" / "swarm.toml", {"run.port": free_port()})
    assert (cfg.limits.max_run_minutes, cfg.limits.warn_minutes, cfg.limits.turn_timeout_minutes) == (
        12,
        2,
        4,
    )
    assert len((tmp_path / "d" / "code" / "tasks.jsonl").read_text().splitlines()) == 24
    assert (
        '"limits.max_turns" = 24' in (tmp_path / "d" / "code" / "study.toml").read_text()
    )  # 96 over 4 agents
    make(tmp_path / "n")
    none = load(tmp_path / "n" / "code" / "swarm.toml", {"run.port": free_port()})
    assert none.limits.max_run_minutes == 0 and none.limits.turn_timeout_minutes == 30


def test_study_per_task_has_the_four_organisations_and_repeats(bench):
    for name in NAMES:
        study = load_study(bench / name / "study.toml")
        assert [c.variant for c in study.cells] == [o for o in ORGS for _ in range(2)]


SOLVE = """
cat > /dev/null
test -f done.flag && exit 0
cp -r {ref}/kit/. kit/ && touch done.flag
git add kit && git commit -qm all && swarm submit "all functions"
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
