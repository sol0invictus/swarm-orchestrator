"""The check at `swarm submit`, before a submission is recorded: the merge onto the integration branch
is tried without publishing anything, and `merge.preflight` runs on the result."""

import os
import shlex
import shutil
import subprocess
import time
from typing import TYPE_CHECKING

from . import lessons, sandbox

if TYPE_CHECKING:
    from .mergeq import MergeQueue


def check(mq: "MergeQueue", sha: str) -> None:
    """Refuse the submit (a SwarmError) on a conflict or a failing `merge.preflight`."""
    from .mergeq import git, tail

    cfg = mq.cfg
    integ = cfg.integration_branch
    changed = git(cfg.run.repo, "diff", "--name-only", f"{integ}...{sha}", check=False)
    r = subprocess.run(
        ["git", "-C", cfg.run.repo, "merge-tree", "--write-tree", "--name-only", integ, sha],
        capture_output=True, text=True, check=False,
    )  # fmt: skip
    if r.returncode:
        files = r.stdout.split("\n\n")[0].splitlines()[1:11]  # the tree, then the conflicted files
        refuse(
            mq,
            f"Merge conflict with {integ} in: {', '.join(files) or r.stderr.strip()}. "
            f"Run `git merge {integ}`, resolve the conflicts, commit, and submit again.",
            changed,
        )
    command = cfg.merge.preflight
    if not command:
        return
    tmp = cfg.data_dir / "export" / f"preflight-{time.time_ns()}"
    tmp.mkdir(parents=True)
    try:
        export = f"git -C {shlex.quote(cfg.run.repo)} archive {r.stdout.split()[0]} | tar -x -C {shlex.quote(str(tmp))}"
        subprocess.run(["bash", "-c", export], check=True, capture_output=True)
        rc, out = run(mq, command, tmp)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    if rc:
        refuse(mq, f"`{command}` failed on the merged result (exit {rc}). Last lines:\n{tail(out)}", changed)


def run(mq: "MergeQueue", command: str, cwd) -> tuple[int, str]:
    """The command, sandboxed like the gate's commands."""
    cfg = mq.cfg
    argv, env = ["bash", "-c", command], dict(os.environ)
    if sandbox.on(cfg):
        from .mergeq import git

        git_dir = git(cfg.run.repo, "rev-parse", "--path-format=absolute", "--git-common-dir")
        argv, extra = sandbox.wrap(cfg, "preflight", argv, cwd, [cwd, git_dir], {})
        env.update(extra)
    try:
        done = subprocess.run(
            argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, text=True, check=False,
            timeout=cfg.limits.test_timeout_minutes * 60 or None,
        )  # fmt: skip
    except subprocess.TimeoutExpired:
        return 124, "timed out"
    return done.returncode, done.stdout


def refuse(mq: "MergeQueue", why: str, files: str = "") -> None:
    """A submit that never reached a reviewer: counted apart from rejections. Its reason is kept as a lesson."""
    from .mergeq import SwarmError

    lessons.learn(mq.cfg, mq.db, f"A submit was refused before review: {why}", files)

    mq.db.set_meta("preflight_refused", str(int(mq.db.meta("preflight_refused", "0")) + 1))
    raise SwarmError(f"Not submitted: {why}")
