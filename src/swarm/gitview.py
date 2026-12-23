"""A git repository of its own for each sandboxed agent (`sandbox.kind` docker or os).

The agent works in `<data>/views/<name>`, a clone that holds its own branch and the integration branch
and nothing else: no remote, no shared git directory, so it cannot list or read other agents' branches.
The controller fetches the agent's branch in before a turn and back (fast-forward only) after it and
when the agent submits. This is the same exchange the ssh sandbox makes with a host (remote.py)."""

import time
from pathlib import Path

from . import sandbox
from .config import Config
from .mergeq import git


def path(cfg: Config, name: str) -> Path:
    return cfg.data_dir / "views" / name


def work(cfg: Config, name: str) -> Path:
    """Where the agent's files are: its view if it has one, else its worktree."""
    return path(cfg, name) if sandbox.on(cfg) else cfg.worktree(name)


def prepare(cfg: Config, name: str) -> Path:
    """The agent's view, with its branch and the integration branch brought up to date."""
    view, branch = path(cfg, name), cfg.branch(name)
    first = not (view / ".git").exists()
    if first:
        view.mkdir(parents=True, exist_ok=True)
        git(view, "init", "-q")
    git(
        view,
        "fetch",
        "-q",
        str(cfg.run.repo),
        f"+{branch}:refs/swarm/own",
        f"+{cfg.integration_branch}:refs/swarm/integ",
    )
    if first:
        git(view, "checkout", "-q", "-B", branch, "refs/swarm/own")
    else:
        git(view, "merge", "-q", "--ff-only", "refs/swarm/own")
    git(view, "branch", "-qf", cfg.integration_branch, "refs/swarm/integ")
    return view


def collect(cfg: Config, name: str) -> None:
    """Take the agent's commits from its view into its branch in the repository (SwarmError if they cannot be)."""
    view = path(cfg, name)
    if (view / ".git").exists():
        wt = cfg.worktree(name)
        git(wt, "fetch", "-q", str(view), cfg.branch(name))
        git(wt, "merge", "-q", "--ff-only", "FETCH_HEAD")


def discard(cfg: Config, name: str) -> Path:
    """Move a view that cannot follow its branch aside, with whatever it holds, so the next `prepare`
    starts again from the branch. Returns where it went."""
    view = path(cfg, name)
    kept = view.with_name(f"{name}.stranded-{int(time.time())}")
    view.rename(kept)
    return kept
