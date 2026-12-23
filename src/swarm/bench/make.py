"""`swarm bench make`: write each task as a workspace, a hidden evaluation and a study of organisations."""

import json
import shutil
import subprocess
from pathlib import Path

from .tasks import NAMES, generate

ORGS = ["solo", "flat", "hierarchy", "flat-no-board"]
WORKER = "Take a task, do exactly that task, submit it and mark it done. Keep every change small."
LEAD = "You are the lead. Do not do the work yourself: assign each task to a worker with `swarm assign`, and review what they submit."


def organisations(turns: int, usd: float) -> dict[str, dict]:
    """The settings that turn the base config into each organisation. Every one spends the same in total:
    `turns` turns and `usd` dollars, split evenly over its agents."""
    each = {"limits.max_turns": turns // 4, "limits.max_usd": usd / 4, "limits.max_run_usd": usd}
    team = {"agents.worker.count": 4, "merge.required_reviews": 1, **each}
    return {
        "solo": {"agents.worker.count": 1, "limits.max_turns": turns, "limits.max_usd": usd, "limits.max_run_usd": usd},
        "flat": team,
        "hierarchy": {
            **team, "agents.worker.count": 3, "agents.lead.count": 1, "agents.worker.reports_to": "lead",
            "org.claim": "assigned", "org.review_by": "manager",
        },
        "flat-no-board": {**team, "run.board": False},
    }  # fmt: skip


def _config(name: str, goal: str, test_command: str, evaluation: str, harness: str, model: str) -> str:
    agent = f'harness = "{harness}"\nmodel = "{model}"\n'
    return f"""[run]
name = "bench-{name}"
repo = "repo"
goal = {json.dumps(goal)}
tasks_file = "tasks.jsonl"
stop_when = "tasks_done"

[merge]
test_command = {json.dumps(test_command)}

[eval]
command = {json.dumps(evaluation)}

[[agents]]
name = "worker"
{agent}count = 1
prompt = {json.dumps(WORKER)}

[[agents]]
name = "lead"
{agent}count = 0
prompt = {json.dumps(LEAD)}
"""


def _study(name: str, repeats: int, turns: int, usd: float) -> str:
    out = f'[study]\nname = "bench-{name}"\nbase = "swarm.toml"\nrepeats = {repeats}\nclone_repo = true\n'
    for org, settings in organisations(turns, usd).items():
        out += f'\n[[variants]]\nname = "{org}"\n[variants.set]\n'
        out += "".join(f"{json.dumps(k)} = {json.dumps(v)}\n" for k, v in settings.items())
    return out


def _git(repo: Path, *args: str) -> None:
    who = ["-c", "user.name=benchmark", "-c", "user.email=benchmark@example.invalid"]
    subprocess.run(["git", "-C", str(repo), *who, *args], check=True, capture_output=True)


def write_files(root: Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text)


def make(root: Path, seed: int = 1, repeats: int = 3, model: str = "sonnet", budget_usd: float = 8.0,
         turns: int = 48, harness: str = "claude") -> list[str]:  # fmt: skip
    """Write every task under `root/<task>/`: repo/, eval/ and reference/ (outside the repo), tasks.jsonl,
    swarm.toml and study.toml. Returns the task names."""
    root = Path(root).resolve()
    for name in NAMES:
        task, home = generate(name, seed), root / name
        (home / "eval").mkdir(parents=True)
        write_files(home / "repo", task.files)
        _git(home / "repo", "init", "-q", "-b", "main")
        _git(home / "repo", "add", "-A")
        _git(home / "repo", "commit", "-q", "-m", "start")
        write_files(home / "reference", task.reference)
        (home / "eval" / "expected.json").write_text(json.dumps(task.expected))
        shutil.copy(Path(__file__).with_name("evals.py"), home / "eval" / "evals.py")
        (home / "tasks.jsonl").write_text("".join(json.dumps(p) + "\n" for p in task.parts))
        command = f"python3 {home / 'eval' / 'evals.py'} {name} {home / 'eval' / 'expected.json'}"
        (home / "swarm.toml").write_text(_config(name, task.goal, task.test_command, command, harness, model))
        (home / "study.toml").write_text(_study(name, repeats, turns - turns % 4, budget_usd))
    return NAMES
