"""Label a finished run with an LLM judge: failure modes per agent, or approaches per merged change.

Results go to the run's `judgments` table and appear in `swarm report`. The judge is one headless
Claude Code or Codex call per item, run in an empty directory.
"""

import json
import random
import subprocess
import tempfile
import time
import tomllib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .db import DB

# The 14 failure modes of the MAST taxonomy (Cemri et al., "Why Do Multi-Agent LLM Systems Fail?").
MAST = [
    "1.1 disobey task specification", "1.2 disobey role specification", "1.3 step repetition",
    "1.4 loss of conversation history", "1.5 unaware of termination conditions",
    "2.1 conversation reset", "2.2 fail to ask for clarification", "2.3 task derailment",
    "2.4 information withholding", "2.5 ignored other agent's input", "2.6 reasoning-action mismatch",
    "3.1 premature termination", "3.2 no or incomplete verification", "3.3 incorrect verification",
]  # fmt: skip

RUBRICS = {
    "mast": {
        "kind": "agent",
        "labels": MAST,
        "prompt": (
            "Below is the transcript of one agent in a multi-agent software project: the prompts it got, "
            "what it said, the commands it ran and their output. Decide which of these failure modes it shows. "
            "Be strict: pick a mode only with clear evidence in the transcript, and pick none if it worked well."
        ),
    },
    "approaches": {
        "kind": "submissions",
        "prompt": (
            "Below are the changes a swarm of agents merged into one project, one per line as `id: title (files)`. "
            "Group them by the approach or mechanism they use, not by file. Use at most 12 groups with short names."
        ),
    },
}


def _clip(text: str, n: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= n else text[:n] + " ..."


def transcript(db: DB, agent: str, cap: int = 24000) -> str:
    names = {
        "prompt": ("PROMPT", 700),
        "text": ("SAID", 800),
        "tool": ("RAN", 300),
        "tool_result": ("OUTPUT", 200),
        "error": ("ERROR", 300),
    }
    lines = []
    for e in db.q("SELECT turn, kind, data FROM events WHERE agent=? ORDER BY id", agent):
        if e["kind"] in names:
            label, n = names[e["kind"]]
            lines.append(f"[turn {e['turn']}] {label}: {_clip(e['data'], n)}")
    text = "\n".join(lines)
    return (
        text
        if len(text) <= cap
        else text[: cap // 4] + "\n[... middle of the transcript omitted ...]\n" + text[-3 * cap // 4 :]
    )


def ask(harness: str, model: str, prompt: str, timeout: int = 300) -> dict:
    """One headless judge call. Returns the JSON object found in the model's answer."""
    with tempfile.TemporaryDirectory(prefix="swarm-judge-") as tmp:
        if harness == "claude":
            cmd = ["claude", "-p", prompt, "--output-format", "json"] + (["--model", model] if model else [])
            r = subprocess.run(
                cmd,
                cwd=tmp,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
                stdin=subprocess.DEVNULL,
            )
            try:
                answer = json.loads(r.stdout).get("result", "")
            except ValueError:
                answer = r.stdout
        else:
            out = Path(tmp) / "answer.txt"
            cmd = ["codex", "exec", "-s", "read-only", "--skip-git-repo-check", "-o", str(out)]
            cmd += (["-m", model] if model else []) + [prompt]
            r = subprocess.run(
                cmd,
                cwd=tmp,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
                stdin=subprocess.DEVNULL,
            )
            answer = out.read_text() if out.exists() else r.stdout
    return find_json(answer or r.stderr, "the judge")


def find_json(answer: str, who: str) -> dict:
    """The JSON object in a model's answer."""
    start, end = answer.find("{"), answer.rfind("}")
    try:
        return json.loads(answer[start : end + 1])
    except ValueError:
        raise ValueError(f"{who} did not return JSON: {_clip(answer, 300)}") from None


def judge(
    db: DB, data_dir: Path, rubric: str, harness: str, model: str, sample: int, workers: int = 4
) -> None:
    spec = RUBRICS.get(rubric) or tomllib.loads(Path(rubric).read_text())
    name = rubric if rubric in RUBRICS else Path(rubric).stem
    rng = random.Random(0)
    db.x("DELETE FROM judgments WHERE judge=?", name)

    def save(kind: str, target, label: str, detail: str) -> None:
        db.x(
            "INSERT INTO judgments(ts, judge, kind, target, label, detail) VALUES(?,?,?,?,?,?)",
            time.time(), name, kind, str(target), label, detail,
        )  # fmt: skip

    if spec["kind"] == "submissions":
        rows = db.q("SELECT id, title, files FROM submissions WHERE status='merged' ORDER BY id")
        rows = rng.sample(rows, min(sample, len(rows)))
        if not rows:
            return print("nothing was merged; nothing to judge")
        listing = "\n".join(
            f"{r['id']}: {r['title']} ({', '.join(r['files'].split()[:4])})"
            for r in sorted(rows, key=lambda r: r["id"])
        )
        form = '{"groups": [{"name": "...", "ids": [1, 2]}]}'
        try:
            answer = ask(harness, model, f"{spec['prompt']}\n\nAnswer with only JSON: {form}\n\n{listing}")
        except (ValueError, subprocess.TimeoutExpired) as e:
            return print(f"the judge failed: {e}")
        for group in answer.get("groups", []):
            for sub_id in group.get("ids", []):
                save("submission", sub_id, str(group.get("name", "?")), "")
    else:
        agents = [r["agent"] for r in db.q("SELECT DISTINCT agent FROM turns ORDER BY agent")]
        agents = rng.sample(agents, min(sample, len(agents)))
        labels = "\n".join(f"- {label}" for label in spec["labels"])

        def one(agent: str) -> tuple[str, dict | str]:
            prompt = (
                f"{spec['prompt']}\n\nLabels:\n{labels}\n\nAnswer with only JSON: "
                f'{{"labels": ["<exact label text>"], "evidence": "<one or two sentences>"}}\n\n'
                f"Transcript of agent {agent}:\n{transcript(db, agent)}"
            )
            try:
                return agent, ask(harness, model, prompt)
            except (ValueError, subprocess.TimeoutExpired) as e:
                return agent, str(e)

        with ThreadPoolExecutor(workers) as pool:
            for agent, answer in pool.map(one, agents):
                if isinstance(answer, str):
                    save("agent", agent, "judge error", answer)
                    continue
                picked = [x for x in answer.get("labels", []) if x in spec["labels"]] or ["none"]
                for label in picked:
                    save("agent", agent, label, str(answer.get("evidence", "")))
    for r in db.q(
        "SELECT label, COUNT(*) AS n FROM judgments WHERE judge=? GROUP BY label ORDER BY n DESC", name
    ):
        print(f"{r['n']:>4}  {r['label']}")
    from .metrics import write_report

    write_report(db, data_dir)
    print(f"report: {data_dir / 'report.html'}")
