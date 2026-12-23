"""A git repository of its own for each sandboxed agent (`sandbox.kind` docker or os).

The agent works in `<data>/views/<name>`, a repository that holds its own branch, the integration
branch and the branches of the runs this run started (family.py), and nothing else: no remote, no
shared git directory, so it cannot list or read other agents' branches. The agent owns that repository, its config and hooks included, so the controller never runs
git in it: the view's side of every exchange runs in the agent's sandbox. Commits go in as a bundle the
controller writes outside the view; they come back by `git fetch <view>` run in the controller's own
repository, and only as a fast-forward of the agent's branch. This is the exchange the ssh sandbox
makes with a host (remote.py)."""

import asyncio
import time
from pathlib import Path

from . import sandbox
from .config import Config
from .errors import SwarmError
from .mergeq import git
from .proc import sh

# Run in the view, in the agent's sandbox: fetch what the bundle ($1) brings by the refspecs after
# the branch names, check out the agent's branch ($2), and point the integration branch ($3) at its
# tip. A view that has commits its branch does not fails the fast-forward.
TAKE = """set -e
bundle=$1 own=$2 integ=$3
shift 3
[ -d .git ] || git init -q
git fetch -q --no-tags "$bundle" "$@"
if git rev-parse -q --verify HEAD >/dev/null; then git merge -q --ff-only refs/swarm/own
else git checkout -q -B "$own" refs/swarm/own; fi
git branch -qf "$integ" refs/swarm/integ
"""


def path(cfg: Config, name: str) -> Path:
    return cfg.data_dir / "views" / name


def _owned(view: Path) -> Path:
    """The view, refused if the agent put a link to somewhere else in its place."""
    if view.is_symlink():
        raise SwarmError(f"{view} is a link, not the agent's own folder")
    return view


def _given(cfg: Config, name: str, others: tuple[str, ...] = ()) -> list[str]:
    """What the view was last given or handed back, by ref in the controller's repository: its own
    branch, the integration branch, then each other branch it is shown."""
    base = f"refs/swarm-views/{cfg.run.name}/{name}"
    return [f"{base}/own", f"{base}/integ", *(f"{base}/other/{b}" for b in others)]


def prepare(cfg: Config, name: str, others: tuple[str, ...] = ()) -> Path:
    """The agent's view, with its branch and the integration branch brought up to date (SwarmError if
    its branch cannot take them), and with `others`, branches it is shown as they are (those of the
    runs this run started). Only what the view does not have yet travels."""
    repo = cfg.run.repo
    others = tuple(
        b for b in others if git(repo, "rev-parse", "-q", "--verify", f"refs/heads/{b}", check=False)
    )
    view, given = path(cfg, name), _given(cfg, name, others)
    view.mkdir(parents=True, exist_ok=True)
    _owned(view)
    heads = [f"refs/heads/{b}" for b in (cfg.branch(name), cfg.integration_branch, *others)]
    tips = [git(repo, "rev-parse", "--verify", h) for h in heads]
    has = (
        []
        if not (view / ".git").exists()
        else [git(repo, "rev-parse", "-q", "--verify", g, check=False) for g in given]
    )
    if has == tips:
        return view
    try:
        _take(cfg, name, view, heads, tips, has)
    except SwarmError:
        if not any(has):
            raise
        _take(cfg, name, view, heads, tips, [])  # the view lost what it was given: send everything
    for ref, sha in zip(given, tips, strict=True):
        git(repo, "update-ref", ref, sha)
    return view


def _take(cfg: Config, name: str, view: Path, heads: list[str], tips: list[str], has: list[str]) -> None:
    """Bundle the branches whose tips the view does not have (all of them for a new view, `has` empty),
    without the history it has, and have the view take them: the first two as refs/swarm/own and
    refs/swarm/integ, the others as branches of their own name."""
    send = [i for i in range(len(heads)) if not has or has[i] != tips[i]]
    folder = cfg.data_dir / "bundles"
    folder.mkdir(exist_ok=True)
    bundle = folder / f"{name}.bundle"
    git(
        cfg.run.repo, "bundle", "create", "-q", str(bundle), *(heads[i] for i in send), *(f"^{h}" for h in has if h)
    )  # fmt: skip
    into = ["refs/swarm/own", "refs/swarm/integ", *heads[2:]]
    specs = [f"+{heads[i]}:{into[i]}" for i in send]
    try:
        argv, env = sandbox.wrap(
            cfg, f"{name}-view",
            ["bash", "-c", TAKE, "take", str(bundle), cfg.branch(name), cfg.integration_branch, *specs],
            view, [view, f"{bundle}:{bundle}:ro"], {},
        )  # fmt: skip
        rc, out = asyncio.run(sh(argv, view, 300, env))
    finally:
        bundle.unlink(missing_ok=True)
    if rc:
        raise SwarmError(f"the view did not take its branch: {out.strip()[-300:]}")


def collect(cfg: Config, name: str) -> None:
    """Take the agent's commits from its view into its branch in the repository (SwarmError if they
    cannot be). Git runs in the controller's worktree, never in the view: the fetch reads only that
    repository's config, and the branch moves only by a fast-forward to a commit."""
    view = path(cfg, name)
    if not (view / ".git").exists():
        return
    wt = cfg.worktree(name)
    git(wt, "fetch", "-q", "--no-tags", str(_owned(view)), f"refs/heads/{cfg.branch(name)}")
    git(wt, "rev-parse", "--verify", "FETCH_HEAD^{commit}")
    git(wt, "merge", "-q", "--ff-only", "FETCH_HEAD")
    git(cfg.run.repo, "update-ref", _given(cfg, name)[0], git(wt, "rev-parse", "HEAD"))


def discard(cfg: Config, name: str) -> Path:
    """Move a view that cannot follow its branch aside, with whatever it holds, so the next `prepare`
    starts again from the branch. Returns where it went."""
    view = path(cfg, name)
    kept = view.with_name(f"{name}.stranded-{int(time.time())}")
    view.rename(kept)
    return kept
