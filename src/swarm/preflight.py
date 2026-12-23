"""The check at `swarm submit`, before a submission is recorded: the merge onto the integration branch
is tried without publishing anything, and `merge.preflight` runs on an export of the result."""

import asyncio
from typing import TYPE_CHECKING

from . import lessons
from .errors import SwarmError

if TYPE_CHECKING:
    from .mergeq import MergeQueue


def check(mq: "MergeQueue", sha: str) -> None:
    """Refuse the submit (a SwarmError) on a conflict or a failing `merge.preflight`. Submit is called
    from a request thread, so the command runs on a loop of its own."""
    from .mergeq import git, merge_tree, tail

    cfg = mq.cfg
    integ = cfg.integration_branch
    changed = git(cfg.run.repo, "diff", "--name-only", f"{integ}...{sha}", check=False)
    tree, files = merge_tree(cfg.run.repo, f"refs/heads/{integ}", sha)
    if not tree:
        refuse(
            mq,
            f"Merge conflict with {integ} in: {', '.join(files[:10]) or 'unknown files'}. "
            f"Run `git merge {integ}`, resolve the conflicts, commit, and submit again.",
            changed,
        )
    command = cfg.merge.preflight
    if not command:
        return
    timeout = cfg.limits.test_timeout_minutes * 60 or None
    rc, out = asyncio.run(mq.run_on_export(tree, command, timeout, {}, "preflight"))
    if rc:
        refuse(mq, f"`{command}` failed on the merged result (exit {rc}). Last lines:\n{tail(out)}", changed)


def refuse(mq: "MergeQueue", why: str, files: str = "") -> None:
    """A submit that never reached a reviewer: counted apart from rejections. Its reason is kept as a lesson."""
    lessons.learn(mq.cfg, mq.db, f"A submit was refused before review: {why}", files)

    mq.db.set_meta("preflight_refused", str(int(mq.db.meta("preflight_refused", "0")) + 1))
    raise SwarmError(f"Not submitted: {why}")
