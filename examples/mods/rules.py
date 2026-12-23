"""A mod that adds choices to pick by name in a config: a way to hand out tasks, a decision rule,
a stop rule, a merge check and a judge. It also reacts to an event.

    [run]
    mods = ["mods/rules.py"]
    stop_when = "merged-enough"
    [org]
    claim = "round-robin"
    [decide]
    rule = "two-thirds"
    [merge]
    checks = ["no-todo"]
    judge_kind = "small"
    judge = "At most 50 added lines."
    [mod.rules]
    merges = 3         # for merged-enough
"""

import time
from collections import Counter

from swarm import board, mods
from swarm.mergeq import git
from swarm.protocols import Claim


@mods.claim("round-robin")
class RoundRobin(Claim):
    """Open tasks are dealt out to the agent holding the fewest; nobody chooses."""

    def taking(self, boss: str) -> str:
        return "Tasks are dealt out to agents in turn. You are told when one is yours."

    def refuse(self, cfg, db, me: str, task: dict) -> str:
        return "tasks are dealt out in this run; you are told when one is yours"

    def visible(self, agent: dict, free: list[dict]) -> list[dict]:
        return []

    def waits(self, agent: dict) -> bool:
        return True

    def tick(self, db, cfg) -> None:
        agents = db.q("SELECT name, lane FROM agents WHERE hold='' AND state!='exhausted' ORDER BY name")
        held = Counter(r["owner"] for r in db.q("SELECT owner FROM tasks WHERE status='claimed'"))
        done = {r["id"] for r in db.q("SELECT id FROM tasks WHERE status='done'")}
        for task in db.q("SELECT * FROM tasks WHERE status='open' ORDER BY id"):
            able = [a["name"] for a in agents if not task["lane"] or a["lane"] == task["lane"]]
            if not able or any(int(d) not in done for d in task["deps"].split(",") if d):
                continue
            to = min(able, key=lambda name: held[name])
            held[to] += 1
            db.x(
                "UPDATE tasks SET status='claimed', owner=?, claimed=?, assigned_by='round-robin' WHERE id=?",
                to, time.time(), task["id"],
            )  # fmt: skip
            db.emit("task_claimed", task={**task, "status": "claimed", "owner": to})
            board.tell(db, to, f"Task #{task['id']} is yours: {task['title']}\n{task['body']}".strip())


@mods.decision_rule(
    "two-thirds", how="an option needs two thirds of the votes; otherwise the first option stands"
)
def two_thirds(d: dict, cast: list[dict], tally: Counter) -> tuple[int, str]:
    for choice, votes in tally.items():
        if 3 * votes >= 2 * len(cast):
            return choice, f"{votes} of {len(cast)} votes"
    return 1, "no option reached two thirds, so the first option stands"


@mods.stop_when("merged-enough")
def merged_enough(ctl) -> str:
    want = int(ctl.cfg.mod.get("rules", {}).get("merges", 3))
    return (
        "merged-enough"
        if ctl.db.val("SELECT COUNT(*) FROM submissions WHERE status='merged'") >= want
        else ""
    )


@mods.gate("no-todo")
async def no_todo(mq, start: str, subs: list[dict]) -> str:
    added = [line for line in git(mq.wt, "diff", start, "HEAD").splitlines() if line.startswith("+")]
    return "The change adds a TODO. Finish it or remove the note." if any("TODO" in a for a in added) else ""


@mods.judge("small", how="accepts a change that adds at most 50 lines, with no model call")
def small(ctl, diff: str, criteria: str, subs: list[dict]) -> tuple[bool, str]:
    added = sum(line.startswith("+") and not line.startswith("+++") for line in diff.splitlines())
    return added <= 50, f"The change adds {added} lines; {criteria}"


@mods.on("merged")
def thank(ctl, submission: dict) -> None:
    board.tell(ctl.db, submission["agent"], f"Thanks: submission {submission['id']} is in.")


@mods.failed_kind("t-words")
def t_words(out: str) -> list[str]:
    """The words of the gate's output that start with `t_`: the failed test names, for `merge.rerun_failed`."""
    return [word for word in out.split() if word.startswith("t_")]
