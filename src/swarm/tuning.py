"""What a run's outcome says about how the next one should be set up. Pure rules, no storage (learn.py).

An outcome is a dict: `ok` (it reached its goal), `work` (tasks done, or merges), `minutes`, `tokens`,
`usd`, `score`, `team` (agents by template), `changes` (ids of the learned changes it ran with) and
`signals` (what went on in it). Only what costs time or money is tuned: never a budget, a review, a
gate, or a setting the operator wrote down. A team is only ever made smaller than the config says."""

from dataclasses import dataclass
from statistics import median

from .schema import checked

HOARD, EMPTY, SLOWER = 0.6, 0.25, 1.5


@dataclass
class Learn:
    """What a project's runs change about its next ones (learn.py). Needs [run] memory = "project"."""

    # off | advise: measure, and show what would change with `swarm learn` | apply: change it, on trial
    mode: str = checked("advise", choices=("off", "advise", "apply"))
    min_runs: int = checked(2, min=1)  # runs in a row that must show the same waste before a change
    trial_runs: int = checked(2, min=1)  # runs a change is tried for before it is kept or taken back
    tolerance: float = checked(0.15, max=1)  # how much more a task may cost with a change that is kept


def _shrinkable(cfg) -> list:
    """Templates whose agents are interchangeable workers: not managers, verifiers or wave growth."""
    bosses = {t.reports_to for t in cfg.templates.values()}
    bosses |= {b for t in cfg.templates.values() for b in t.also_reports_to}
    grown = {w.agent for w in cfg.waves}
    return [t for n, t in cfg.templates.items() if n not in bosses | grown and not t.can_verify]


def propose(cfg, runs: list[dict], tried: set[tuple[str, str]]) -> dict | None:
    """The next change worth a trial: {key, was, now, why}, or None. `runs` are the outcomes under the
    settings as they are now, oldest first; `tried` the (key, value) pairs already taken back."""
    last = runs[-cfg.learn.min_runs :]
    if len(last) < cfg.learn.min_runs or not all(r["ok"] for r in last):
        return None
    n, options = len(last), []

    def free(section: str, key: str) -> bool:
        return key not in cfg.effective.get(section, {})

    hoard = min(r["signals"].get("top_share", 0) for r in last)
    if hoard > HOARD and not cfg.limits.max_claimed_tasks and free("limits", "max_claimed_tasks"):
        why = f"one agent did at least {hoard:.0%} of the tasks in each of the last {n} runs"
        options.append({"key": "limits.max_claimed_tasks", "was": 0, "now": 1, "why": why})
    empty = min(r["signals"].get("empty_turns", 0) for r in last)
    if empty >= EMPTY and not cfg.notify.batch_seconds and free("notify", "batch_seconds"):
        why = f"at least {empty:.0%} of the turns in each of the last {n} runs did nothing but read messages"
        options.append({"key": "notify.batch_seconds", "was": 0, "now": 10, "why": why})
    floor = max(2, 1 + cfg.merge.required_reviews)
    for t in _shrinkable(cfg) if not cfg.org.hire else []:
        if any(r["team"].get(t.name) != t.count for r in last):
            continue
        idle = min(r["signals"].get("idle", {}).get(t.name, 0) for r in last)
        now = max(floor, t.count - idle)
        if idle and now < t.count:
            why = f"{idle} of {t.count} {t.name} agents finished no task and merged nothing in each of the last {n} runs"
            options.append({"key": f"agents.{t.name}.count", "was": t.count, "now": now, "why": why})
    return next((o for o in options if (o["key"], str(o["now"])) not in tried), None)


def verdict(learn: Learn, before: list[dict], trial: list[dict]) -> tuple[str, str]:
    """("kept" | "reverted" | "" while more runs are needed, why), by the runs before and with a change."""
    if any(not r["ok"] for r in trial):
        return "reverted", "a run with it did not reach its goal"
    if len(trial) < learn.trial_runs or not before:
        return "", ""

    def mid(runs: list[dict], what: str) -> float:
        return median(r[what] / max(r["work"], 1) for r in runs)

    old, new = ([r["score"] for r in rs if r["score"] is not None] for rs in (before, trial))
    if old and new and median(new) < median(old) - 0.01:
        return "reverted", f"the eval score fell from {median(old):.2f} to {median(new):.2f}"
    unit = "usd" if all(r["usd"] for r in [*before, *trial]) else "tokens"
    was, now = mid(before, unit), mid(trial, unit)
    slow, fast = mid(before, "minutes"), mid(trial, "minutes")
    said = f"{unit} per task {was:.4g} -> {now:.4g}, minutes per task {slow:.2g} -> {fast:.2g}"
    if now > was * (1 + learn.tolerance) or fast > slow * SLOWER:
        return "reverted", said
    return "kept", said


def habits(cfg, runs: list[dict]) -> list[str]:
    """What the last run's agents should have done differently, for the next ones to be told."""
    if not runs:
        return []
    s, out = runs[-1]["signals"], []
    if s.get("courtesies", 0) >= 3:
        out.append(
            f"In the last run {s['courtesies']} of {s['posts']} posts only said thanks or noted. "
            "Do not write those: each one costs someone a turn."
        )
    if s.get("refused", 0) >= 2:
        out.append(
            f"In the last run {s['refused']} commands were refused by the guard. Work inside your "
            "worktree and use literal paths."
        )
    if s.get("failed_gate", 0) and cfg.merge.test_command:
        out.append(
            f"In the last run {s['failed_gate']} of {s['submissions']} submissions failed "
            f"`{cfg.merge.test_command}`. Run it yourself before you submit."
        )
    if s.get("conflicts", 0):
        out.append(
            f"In the last run {s['conflicts']} of {s['submissions']} submissions had merge conflicts. Run "
            f"`git merge {cfg.integration_branch}` before you submit."
        )
    return out
