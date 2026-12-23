"""Planted changes: known-bad changes sent to review under a stand-in author's name, to measure
whether reviewers catch them."""

import json
import logging
import os
import subprocess
import tempfile
import time
from pathlib import Path
from typing import TYPE_CHECKING

from .db import DB
from .errors import SwarmError

if TYPE_CHECKING:
    from .mergeq import MergeQueue

log = logging.getLogger(__name__)


def stand_ins(db: DB) -> dict[str, str]:
    """The stand-in author of planted changes, by template: names no agent may take."""
    return json.loads(db.meta("stand_ins", "{}"))


def stand_in(mq: "MergeQueue") -> str:
    """A name that looks like the next agent of a template in use, and belongs to nobody: it is not
    in the agent list, so no real agent is blamed for a plant and none can be messaged about it.
    A template keeps one, which `scale` never gives to a new agent."""
    template = mq.rng.choice(sorted({r["template"] for r in mq.db.q("SELECT template FROM agents")}))
    names = stand_ins(mq.db)
    if template not in names:
        i = mq.db.val("SELECT COUNT(*) FROM agents WHERE template=?", template)
        used = {r["name"] for r in mq.db.q("SELECT name FROM agents")}
        while (name := mq.cfg.expand(template, i := i + 1, 1)[0].name) in used:
            pass
        names[template] = name
        mq.db.set_meta("stand_ins", json.dumps(names))
    return names[template]


def plant(mq: "MergeQueue") -> None:
    """Send a change that is known to be bad to review, under the name of a stand-in author, to see
    whether the reviewers catch it. It can never be merged, and nobody is told that it was a plant.
    A patch that no longer applies is skipped. The commit is made on an index of its own, so plants
    made at the same time do not meet."""
    from .mergeq import git

    cfg, repo = mq.cfg, mq.cfg.run.repo
    patch = mq.rng.choice(sorted(Path(cfg.merge.plants).glob("*.patch")))
    author, title = stand_in(mq), patch.stem.replace("-", " ")
    reviewers = mq._reviewers(author)
    with tempfile.TemporaryDirectory(prefix="plant-", dir=cfg.data_dir) as tmp:
        env = {**os.environ, "GIT_INDEX_FILE": f"{tmp}/index", "GIT_AUTHOR_NAME": author,
               "GIT_COMMITTER_NAME": author, "GIT_AUTHOR_EMAIL": f"{author}@swarm.invalid",
               "GIT_COMMITTER_EMAIL": f"{author}@swarm.invalid"}  # fmt: skip

        def run(*args: str) -> str:
            r = subprocess.run(
                ["git", "-C", repo, *args], env=env, capture_output=True, text=True, check=False
            )
            if r.returncode:
                raise SwarmError(f"git {args[0]} failed: {r.stderr.strip()}")
            return r.stdout.strip()

        try:
            integ = run("rev-parse", "--verify", f"refs/heads/{cfg.integration_branch}")
            run("read-tree", integ)
            run("apply", "--cached", str(patch))
            sha = run("commit-tree", run("write-tree"), "-p", integ, "-m", title)
        except SwarmError as e:
            log.warning("plant %s skipped: %s", patch.name, e)
            return
    files = git(repo, "diff", "--name-only", f"{cfg.integration_branch}...{sha}")
    sid = mq.db.x(
        "INSERT INTO submissions(ts, agent, branch, sha, title, status, files, plant) VALUES(?,?,?,?,?,?,?,1)",
        time.time(), author, cfg.branch(author), sha, title, "in_review", files,
    )[0]  # fmt: skip
    git(repo, "update-ref", f"refs/swarm-plants/{cfg.run.name}/{sid}", sha)  # keeps it for `swarm diff`
    mq._ask_review(sid, author, title, reviewers)
