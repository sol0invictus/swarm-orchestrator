"""The merge queue: peer review, operator approval, serial or batched merging behind a test
and score gate, and the hidden evaluation of the integration branch."""

import asyncio
import json
import logging
import math
import random
import re
import shlex
import shutil
import sqlite3
import subprocess
import tempfile
import time
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from . import board, closing, mods, org, plants, preflight, reviewing, sandbox
from .config import Config
from .db import DB
from .errors import SwarmError
from .metrics import scores
from .proc import TIMED_OUT, sh

log = logging.getLogger(__name__)
INTEGRATION = "_integration"  # the integration branch's name among a checkpoint's refs
# A submission's life: in_review -> (awaiting_approval ->) queued -> testing -> merged | rejected, or
# withdrawn by its author while it waits; a planted one ends as `plant`. Every change of status goes
# through MergeQueue.transition, which changes it only from the states the caller expects.
PENDING = ("in_review", "awaiting_approval", "queued", "testing")  # not decided yet


def git(cwd: str | Path, *args: str, check: bool = True) -> str:
    r = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, check=False)
    if check and r.returncode:
        raise SwarmError(f"git {' '.join(args)} failed: {r.stderr.strip() or r.stdout.strip()}")
    return r.stdout.strip()


def pending(db: DB) -> int:
    """How many submissions are not decided yet: waiting for reviewers, the operator, or the gate."""
    return db.val(
        f"SELECT COUNT(*) FROM submissions WHERE status IN ({','.join('?' * len(PENDING))})", *PENDING
    )


def check_git() -> None:
    """The queue builds merges with `git merge-tree --write-tree`, which git has had since 2.38."""
    said = git(".", "version")
    version = tuple(int(n) for n in re.findall(r"\d+", said)[:2])
    if version < (2, 38):
        raise SwarmError(f"agent-swarm needs git 2.38 or later; this is {said}")


def merge_tree(repo: str, ours: str, theirs: str) -> tuple[str, list[str]]:
    """Merge two commits without a worktree: (the merged tree, []) or ("", the conflicted files)."""
    r = subprocess.run(
        ["git", "-C", repo, "merge-tree", "--write-tree", "--name-only", "--no-messages", ours, theirs],
        capture_output=True, text=True, check=False,
    )  # fmt: skip
    if r.returncode == 1:
        return "", r.stdout.splitlines()[1:]
    if r.returncode:
        raise SwarmError(f"git merge-tree failed: {r.stderr.strip()}")
    return r.stdout.split()[0], []


@dataclass
class Candidate:
    """A batch merged onto the integration branch tip `start`, as the commit `sha` that no branch points
    at yet. The gate reads it; publishing points the branch at exactly this commit."""

    start: str
    sha: str
    subs: list[dict]
    score: float | None = None  # what the score step measured on it


SIGNALLED = (-15, -9, 143, 137)  # a command ended by SIGTERM or SIGKILL, directly or as the shell reports it


class Interrupted(Exception):
    """A gate command was ended from outside (a signal), so it says nothing about the change."""


def parse_score(text: str) -> float | None:
    """The last non-empty output line: a number, or JSON with a "score" field."""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        return None
    try:
        value = json.loads(lines[-1])
    except ValueError:
        return None
    if isinstance(value, dict):
        value = value.get("score")
    if not isinstance(value, (int, float)) or isinstance(value, bool) or not math.isfinite(value):
        return None  # NaN would pass every comparison after it
    return float(value)


def tail(text: str) -> str:
    return "\n".join(text.strip().splitlines()[-25:])[-900:]


@mods.gate("tests")
async def tests_step(mq: "MergeQueue", c: Candidate) -> str:
    command = mq.cfg.merge.test_command
    if not command:
        return ""
    rc, out = await mq.run(command, c.sha)
    if rc and mq.cfg.merge.rerun_failed and (await mq.run(command, c.sha))[0] == 0:
        if mq.ctl:
            what = f"`{command}` failed (exit {rc}), then passed when run again. It first failed with:\n{tail(out)}"
            mq.ctl.incident("merge-bot", 0, "flaky", what)
        return ""
    return f"`{command}` failed on the merged result (exit {rc}). Last lines:\n{tail(out)}" if rc else ""


@mods.gate("judge")
async def judge_step(mq: "MergeQueue", c: Candidate) -> str:
    m = mq.cfg.merge
    if not m.judge:
        return ""
    diff = git(mq.cfg.run.repo, "diff", c.start, c.sha, check=False)
    accept, why = await asyncio.to_thread(mods.judge.get(m.judge_kind), mq.ctl, diff, m.judge, c.subs)
    return "" if accept else f"The change did not meet the acceptance criteria. {why}"


@mods.gate("score")
async def score_step(mq: "MergeQueue", c: Candidate) -> str:
    m = mq.cfg.merge
    if not m.score_command:
        return ""
    if (base := mq.db.meta(f"score:{c.start}")) is None:  # the branch as it is, measured once
        rc, out = await mq.run(m.score_command, c.start)
        if (value := parse_score(out) if rc == 0 else None) is None:
            return (
                f"No score could be measured on {mq.cfg.integration_branch} as it is (exit {rc}), so the "
                f"change cannot be compared with it. Last lines:\n{tail(out)}"
            )
        mq.db.set_meta(f"score:{c.start}", base := repr(value))
    rc, out = await mq.run(m.score_command, c.sha)
    score = parse_score(out) if rc == 0 else None
    if score is None:
        return f"The score command failed on the merged result (exit {rc}). Last lines:\n{tail(out)}"
    c.score = score
    if score < float(base) + m.min_score_delta:
        need = f" by at least {m.min_score_delta:g}" if m.min_score_delta else ""
        return f"The change scored {score:g}; it must not score below the current {float(base):g}{need}."
    return ""


class MergeQueue:
    def __init__(self, cfg: Config, db: DB, rng: random.Random):
        self.cfg, self.db, self.rng = cfg, db, rng
        self.ctl = None  # the controller, set by it; judges and mods that gate get it
        self.busy = False  # a merge is in progress
        self.evaluating = False
        # Heads whose eval a signal or timeout ended: not tried again until the final eval.
        self.cut_short: set[str] = set()
        self.head = ""  # integration branch head, kept here so the dashboard never shells out to git

    # ---- submitting and reviewing ------------------------------------------------------

    def _reviewers(self, author: str) -> list[str]:
        """Who may review this author's work. `[org] review_by` narrows it to the author's nearest
        manager or to their teammates, or prefers those on another model; if none of those can review,
        anyone may."""
        specs = {r["name"]: json.loads(r["spec"]) for r in self.db.q("SELECT name, spec FROM agents")}
        models = {n: (s.get("harness"), s.get("model")) for n, s in specs.items()}
        names = self._eligible(author)
        near = mods.review_by.get(self.cfg.org.review_by)(org.tree(self.db), author, names, models)
        return [n for n in names if n in near] or names

    def _eligible(self, author: str) -> list[str]:
        rows = self.db.q("SELECT name, spec FROM agents WHERE hold='' AND name!=?", author)
        return [r["name"] for r in rows if json.loads(r["spec"]).get("can_review", True)]

    def _waiting_on(self) -> Counter:
        """How many submissions each reviewer was asked about and has not yet answered."""
        load: Counter = Counter()
        for s in self.db.q(
            "SELECT id, reviewers FROM submissions WHERE status='in_review' AND reviewers!=''"
        ):
            done = {r["reviewer"] for r in self.db.q("SELECT reviewer FROM reviews WHERE sub=?", s["id"])}
            load.update(set(s["reviewers"].strip(",").split(",")) - done)
        return load

    def _overflow(self, author: str, picked: list[str]) -> list[str]:
        """`[org] review_overflow`: reviewers with more than that many submissions waiting are passed
        over. If all of those picked are, anyone else eligible who is not takes it."""
        load, limit = self._waiting_on(), self.cfg.org.review_overflow
        light = [r for r in picked if load[r] <= limit]
        if light or not limit:
            return light or picked
        others = [r for r in self._eligible(author) if load[r] <= limit]
        return self.rng.sample(others, len(others)) or picked

    def _after_review(self) -> str:
        return "awaiting_approval" if self.cfg.merge.require_approval else "queued"

    def transition(self, sid: int, came: tuple[str, ...], to: str, **fields) -> bool:
        """Move a submission to `to`, with `fields` set, only if its status is one of `came`: True if it
        moved. Two actors racing on one submission (a reviewer and its author, the queue and the
        operator) cannot both win, and the loser changes nothing."""
        cols = "".join(f", {k}=?" for k in fields)
        marks = ",".join("?" * len(came))
        sql = f"UPDATE submissions SET status=?{cols} WHERE id=? AND status IN ({marks})"
        return self.db.x(sql, to, *fields.values(), sid, *came)[1] == 1

    def submit(self, agent: str, title: str, task: int = 0, ref: str = "") -> dict:
        """Queue a branch (the author's own, or `ref`: a branch or commit holding one task's work)."""
        cfg, m, db = self.cfg, self.cfg.merge, self.db
        task = task or (0 if ref else closing.only_task(self, agent))
        branch, integ = ref or cfg.branch(agent), cfg.integration_branch
        sha = git(cfg.run.repo, "rev-parse", "--verify", "--end-of-options", f"{branch}^{{commit}}")
        own = cfg.branch(agent)
        if ref and git(cfg.run.repo, "merge-base", sha, own, check=False) != sha:
            raise SwarmError(f"{ref} is not on your own branch {own}")
        if task and not db.one("SELECT 1 FROM tasks WHERE id=? AND owner=?", task, agent):
            raise SwarmError(f"task {task} is not yours")
        if git(cfg.run.repo, "rev-list", "--count", f"{integ}..{sha}") == "0":
            raise SwarmError(f"your branch has no commits beyond {integ}. Commit your work first.")
        self._may_queue(agent, sha)  # before preflight, which takes a while; again when it is recorded
        title = title.strip() or "(untitled)"
        preflight.check(self, sha)
        reviewers = self._reviewers(agent) if m.required_reviews else []
        status = "in_review" if reviewers else self._after_review()
        files = git(cfg.run.repo, "diff", "--name-only", f"{integ}...{sha}", check=False)
        with db.tx():
            self._may_queue(agent, sha)
            sid = db.x(
                "INSERT INTO submissions(ts, agent, branch, sha, title, status, files, task) VALUES(?,?,?,?,?,?,?,?)",
                time.time(), agent, branch, sha, title, status, files, task,
            )[0]  # fmt: skip
        if reviewers:
            self._ask_review(sid, agent, title, reviewers)
            real = db.val("SELECT COUNT(*) FROM submissions WHERE plant=0")
            if m.plants and real % m.plant_every == 0:
                plants.plant(self)
        db.emit("submitted", submission=db.one("SELECT * FROM submissions WHERE id=?", sid))
        dirty = git(cfg.worktree(agent), "status", "--porcelain", check=False) if not ref else ""
        return {
            "id": sid, "status": status, "sha": sha,
            "warning": "uncommitted changes in your worktree were NOT included" if dirty else "",
        }  # fmt: skip

    def _may_queue(self, agent: str, sha: str) -> None:
        marks = ",".join("?" * len(PENDING))
        pending = self.db.q(
            f"SELECT sha FROM submissions WHERE agent=? AND plant=0 AND status IN ({marks})", agent, *PENDING
        )
        if any(p["sha"] == sha for p in pending):
            raise SwarmError("this commit is already in the queue")
        cap = self.cfg.limits.max_open_submissions  # 0 = no cap
        if cap and len(pending) >= cap:
            raise SwarmError(f"you already have {len(pending)} submissions waiting; wait for a result first")

    def _ask_review(self, sid: int, agent: str, title: str, reviewers: list[str]) -> None:
        picked = reviewing.ready(self.db, self.rng.sample(reviewers, len(reviewers)))
        if self.cfg.org.use_records:  # the best record first; the shuffle breaks ties
            by = scores(self.db)
            picked.sort(key=lambda n: -by[n])
        if self.cfg.org.review_overflow:
            picked = self._overflow(agent, picked)
        picked = picked[: self.cfg.merge.required_reviews]
        self.db.x("UPDATE submissions SET reviewers=? WHERE id=?", "," + ",".join(picked) + ",", sid)
        board.post(
            self.db, "merge-bot", "reviews",
            f"Submission {sid} from {agent}: {title}. Reviewers: {' '.join('@' + r for r in picked)}. "
            f'Read it with `swarm diff {sid}`, then `swarm approve {sid} "<what you checked>"` '
            f'or `swarm reject {sid} "<what is wrong>"`.',
        )  # fmt: skip

    def diff(self, sub_id: int) -> str:
        sub = self.db.one("SELECT * FROM submissions WHERE id=?", sub_id)
        if not sub:
            raise SwarmError(f"no submission {sub_id}")
        text = git(self.cfg.run.repo, "diff", f"{self.cfg.integration_branch}...{sub['sha']}", check=False)
        head = f"Submission {sub_id} by {sub['agent']}: {sub['title']} [{sub['status']}]\n"
        return head + (
            text[:40000] + ("\n... [diff truncated]" if len(text) > 40000 else "") or "(empty diff)"
        )

    def review(self, reviewer: str, sub_id: int, approve: bool, comment: str) -> str:
        """A peer verdict. One rejection sends the submission back; enough approvals queue it."""
        sub = self.db.one("SELECT * FROM submissions WHERE id=? AND status='in_review'", sub_id)
        if not sub:
            raise SwarmError(f"submission {sub_id} is not waiting for review")
        if reviewer == sub["agent"]:
            raise SwarmError("you cannot review your own submission")
        if reviewer not in self._reviewers(sub["agent"]) and f",{reviewer}," not in sub["reviewers"]:
            raise SwarmError("you are not a reviewer")
        if not (comment := comment.strip()):
            raise SwarmError("say what you checked, or what is wrong")
        need = min(self.cfg.merge.required_reviews, len(self._reviewers(sub["agent"])))
        detail = f"Rejected in review by {reviewer}: {comment}"
        try:
            with self.db.tx():
                self.db.x(
                    "INSERT INTO reviews(ts, sub, reviewer, verdict, comment) VALUES(?,?,?,?,?)",
                    time.time(), sub_id, reviewer, "approve" if approve else "reject", comment,
                )  # fmt: skip
                have = self.db.val("SELECT COUNT(*) FROM reviews WHERE sub=? AND verdict='approve'", sub_id)
                if sub["plant"] and (not approve or have >= need):  # the test is over: caught, or missed
                    moved = self.transition(
                        sub_id, ("in_review",), "plant", reason="missed" if approve else "caught",
                        detail=f"a planted bad change; the last verdict was {reviewer}'s", finished=time.time(),
                    )  # fmt: skip
                elif not approve:
                    moved = self.transition(
                        sub_id,
                        ("in_review",),
                        "rejected",
                        detail=detail,
                        reason="review",
                        finished=time.time(),
                    )
                else:  # enough approvals queue it; fewer wait for more
                    moved = have < need or self.transition(sub_id, ("in_review",), self._after_review())
                if not moved:
                    raise SwarmError(f"submission {sub_id} is no longer waiting for review")
        except sqlite3.IntegrityError:
            raise SwarmError("you already reviewed this submission") from None
        self.db.emit("reviewed", submission=sub, reviewer=reviewer, approve=approve)
        if sub["plant"] and (not approve or have >= need):
            return "approved" if approve else "rejected"
        if not approve:
            self._tell(sub, "rejected", detail, "review")
            return "rejected"
        return "approved" if have >= need else f"recorded ({have} of {need} approvals)"

    def withdraw(self, agent: str, sub_id: int) -> None:
        """The author takes back a submission that is not being merged yet. It is not a rejection."""
        sub = self.db.one("SELECT * FROM submissions WHERE id=? AND agent=? AND plant=0", sub_id, agent)
        if not sub:
            raise SwarmError(f"you have no submission {sub_id}")
        waiting = ("in_review", "awaiting_approval", "queued")
        if not self.transition(sub_id, waiting, "withdrawn", reason="withdrawn", finished=time.time()):
            now = self.db.val("SELECT status FROM submissions WHERE id=?", sub_id)
            raise SwarmError(f"submission {sub_id} is {now}; only one waiting can be withdrawn")
        said = f"Submission {sub_id} ({sub['title']}) was withdrawn by {agent}: no review needed."
        board.post(self.db, "merge-bot", "reviews", said)
        self.db.emit("withdrawn", submission={**sub, "status": "withdrawn"})

    def holds_task(self, task_id: int) -> str:
        """Why a task cannot be closed by hand: its submission is still open, or was rejected and not
        replaced. A task never submitted with `--task` is not held."""
        sub = self.db.one(
            "SELECT * FROM submissions WHERE task=? AND plant=0 ORDER BY id DESC LIMIT 1", task_id
        )
        if sub and sub["status"] in (*PENDING, "rejected"):
            hint = (
                "wait for it to merge" if sub["status"] in PENDING else "fix it and submit again with --task"
            )
            return (
                f"task {task_id} has submission {sub['id']} ({sub['status'].replace('_', ' ')}): {hint}; "
                "the task closes when it merges"
            )
        return ""

    def operator_review(self, sub_id: int, approve: bool, reason: str = "") -> None:
        sub = self.db.one("SELECT * FROM submissions WHERE id=?", sub_id)
        why = f"Rejected by the operator. {reason}".strip()
        if approve:
            done = self.transition(sub_id, ("awaiting_approval",), "queued")
        else:
            done = bool(sub) and self._finish(sub, "rejected", why, "operator", came=("awaiting_approval",))
        if not done:
            raise SwarmError("that submission is not awaiting approval")

    def _finish(
        self, sub: dict, status: str, detail: str, reason: str = "", score: float | None = None,
        came: tuple[str, ...] = ("testing",),
    ) -> bool:  # fmt: skip
        """Decide a submission that is in one of the states `came` and tell its author. False, and
        nothing said, if it had moved on."""
        if not self.transition(
            sub["id"], came, status, detail=detail, reason=reason, score=score, finished=time.time()
        ):
            return False
        self._tell(sub, status, detail, reason)
        return True

    def _tell(self, sub: dict, status: str, detail: str, reason: str) -> None:
        if status == "merged":
            said = f"Merged submission {sub['id']} from {sub['agent']}: {sub['title']}"
            board.post(self.db, "merge-bot", "merges", said)
            board.post(
                self.db, "merge-bot", board.dm_channel(sub["agent"], "merge-bot"),
                f"Submission {sub['id']} ({sub['title']}) was {detail}.",
            )  # fmt: skip
            if sub["task"]:
                board.close_task(self.db, sub["task"], sub["agent"], f"{detail}: {sub['title']}")
        else:
            channel = board.dm_channel(sub["agent"], "merge-bot")
            text = f"Submission {sub['id']} ({sub['title']}) was not merged. {detail}"
            if sub["task"] and status == "rejected":
                text += (
                    f" Task #{sub['task']} stays open and yours; submit again with `--task {sub['task']}`."
                )
            board.post(self.db, "merge-bot", channel, text)
        self.db.emit(status, submission={**sub, "status": status, "detail": detail, "reason": reason})

    # ---- merging -----------------------------------------------------------------------

    def recover(self) -> None:
        """After a restart: a merge that was being gated is gated again from the start."""
        for s in self.db.q("SELECT id FROM submissions WHERE status='testing'"):
            self.transition(s["id"], ("testing",), "queued")

    async def loop(self) -> None:
        """Merge what is queued, a batch at a time. An error in one round is logged, its submissions
        are queued again once (or rejected the second time), and the next round waits a little longer."""
        m = self.cfg.merge
        size = 1 if m.score_command else max(1, m.batch_size)
        pause = 0.0
        while True:
            subs = self.db.q("SELECT * FROM submissions WHERE status='queued' ORDER BY id LIMIT ?", size)
            if not subs:
                await asyncio.sleep(self.cfg.limits.poll_seconds)
                continue
            self.busy = True
            try:
                await self._process(subs)
                pause = 0.0
            except Exception as e:
                log.exception("merge of submissions %s", [s["id"] for s in subs])
                self._again(subs, f"The merge queue hit an internal error: {e}", "error")
                pause = min(60.0, pause * 2 or 1.0)
            finally:
                self.busy = False
            await asyncio.sleep(pause)

    def _again(self, subs: list[dict], why: str, reason: str) -> None:
        """Gating these said nothing about the changes: queue each again once, then reject it."""
        for s in subs:
            s = self.db.one("SELECT * FROM submissions WHERE id=? AND status='testing'", s["id"])
            if s and s["regated"]:
                self._finish(s, "rejected", why, reason)
            elif s:
                self.transition(s["id"], ("testing",), "queued", regated=1)

    async def _process(self, subs: list[dict]) -> None:
        """Gate the queued submissions among `subs`; one taken by someone else meanwhile is left alone."""
        subs = [{**s, "status": "testing"} for s in subs if self.transition(s["id"], ("queued",), "testing")]
        if subs:
            await self._merge(subs)

    def _candidate(self, subs: list[dict]) -> tuple[Candidate, list[tuple[dict, str]]]:
        """Merge each submission onto the last, as commits that no branch points at, and the conflicts."""
        repo, integ = self.cfg.run.repo, self.cfg.integration_branch
        start = sha = git(repo, "rev-parse", "--verify", f"refs/heads/{integ}")
        applied, conflicts = [], []
        for s in subs:
            tree, files = merge_tree(repo, sha, s["sha"])
            if not tree:
                conflicts.append((s, (
                    f"Merge conflict in: {', '.join(files[:10]) or 'unknown files'}. "
                    f"Run `git merge {integ}`, resolve the conflicts, commit, and submit again."
                )))  # fmt: skip
                continue
            msg = f"Merge {s['branch']}: {s['title']}"
            sha = git(repo, "commit-tree", tree, "-p", sha, "-p", s["sha"], "-m", msg)
            applied.append(s)
        return Candidate(start, sha, applied), conflicts

    async def _merge(self, subs: list[dict]) -> None:
        """Build one candidate commit for the batch and gate it. If the gate fails on several, retry
        them one by one. Every gate step runs on an export of the candidate, which is what is
        published: nothing a gate command does can change what is merged."""
        c, conflicts = await asyncio.to_thread(self._candidate, subs)
        why, reason = await self._gate(c) if c.subs else ("", "")
        if not why:
            for s, detail in conflicts:
                self._finish(s, "rejected", detail, "conflict")
            if c.subs:
                self._publish(c)
            return
        if reason == "interrupted" and not (len(subs) > 1 and any(s["regated"] for s in subs)):
            return self._again(subs, why, reason)  # not the changes' fault: gate them again once
        if len(subs) == 1:
            return self._finish(subs[0], "rejected", why, reason)
        for s in subs:
            await self._merge([s])

    def _publish(self, c: Candidate) -> None:
        """Point the integration branch at the gated commit, if it is still where the gate began."""
        repo, integ = self.cfg.run.repo, self.cfg.integration_branch
        git(repo, "update-ref", "-m", "swarm: merge", f"refs/heads/{integ}", c.sha, c.start)
        self.head = c.sha
        if c.score is not None:
            self.db.set_meta(f"score:{c.sha}", repr(c.score))
        for s in c.subs:
            self._finish(s, "merged", f"merged as {c.sha[:10]}", score=c.score)

    async def run(self, command: str, rev: str) -> tuple[int, str]:
        """A gate command on a fresh export of `rev`. Ended by a signal, it raises Interrupted."""
        timeout = self.cfg.limits.test_timeout_minutes * 60 or None
        rc, out = await self.run_on_export(rev, command, timeout, {})
        if rc in SIGNALLED:
            raise Interrupted(f"`{command}` was ended by a signal (exit {rc}). Last lines:\n{tail(out)}")
        return rc, out

    async def _gate(self, c: Candidate) -> tuple[str, str]:
        """Run the gate steps in order: (why the first that refused it did, its name), or ("", "")."""
        m = self.cfg.merge
        for name in m.steps or ["tests", *m.checks, "judge", "score"]:
            try:
                why = await mods.gate.get(name)(self, c)
            except Interrupted as e:
                return str(e), "interrupted"
            if why:
                return why, name
        return "", ""

    # ---- hidden evaluation -------------------------------------------------------------

    async def evaluate(self, final: bool = False) -> None:
        """Score the integration branch head with the hidden eval, if it is due."""
        cfg, db = self.cfg, self.db
        if not cfg.eval.command:
            return
        head = git(cfg.run.repo, "rev-parse", "--verify", f"refs/heads/{cfg.integration_branch}")
        done = db.one("SELECT score FROM evals WHERE sha=?", head)
        if (done and (done["score"] is not None or not final)) or (not final and head in self.cut_short):
            return
        merged = db.val("SELECT COUNT(*) FROM submissions WHERE status='merged'")
        last = db.val("SELECT merged FROM evals ORDER BY id DESC LIMIT 1")
        if not final and last is not None and merged - last < cfg.eval.every_merges:
            return
        self.evaluating = True
        t0 = time.time()
        try:
            env = {"SWARM_EVAL_SHA": head, "SWARM_RUN": cfg.run.name}
            rc, out = await self.run_on_export(
                head, cfg.eval.command, cfg.eval.timeout_minutes * 60 or None, env, "eval"
            )
            if rc in SIGNALLED or rc == TIMED_OUT:  # says nothing about the head: not kept
                self.cut_short.add(head)
                log.warning(
                    "the eval of %s was cut short (exit %s); the final eval runs it again", head[:10], rc
                )
                return
            score = parse_score(out) if rc == 0 else None
            detail = "" if score is not None else f"exit {rc}: {tail(out)}"
            db.x(
                "INSERT INTO evals(ts, sha, score, detail, seconds, merged) VALUES(?,?,?,?,?,?) "
                "ON CONFLICT(sha) DO UPDATE SET ts=excluded.ts, score=excluded.score, detail=excluded.detail, "
                "seconds=excluded.seconds, merged=excluded.merged",
                time.time(), head, score, detail, time.time() - t0, merged,
            )  # fmt: skip
        finally:
            self.evaluating = False

    async def run_on_export(
        self, rev: str, command: str, timeout: float | None, env: dict[str, str], label: str = "gate"
    ) -> tuple[int, str]:
        """Run a command on a fresh export of one commit or tree: a folder of its own holding the files
        and no git repository. It runs the agents' work, so it is sandboxed (sandbox.wrap) with the
        export as the one folder it may write."""
        cfg = self.cfg
        (cfg.data_dir / "export").mkdir(parents=True, exist_ok=True)
        tmp = Path(tempfile.mkdtemp(prefix=f"{label}-", dir=cfg.data_dir / "export"))
        try:
            q = shlex.quote
            export = f"set -o pipefail; git -C {q(cfg.run.repo)} archive {q(rev)} | tar -x -C {q(str(tmp))}"
            rc, out = await sh(["bash", "-c", export], cfg.data_dir)
            if rc:
                return rc, out
            argv, full = sandbox.wrap(
                cfg, label, ["bash", "-c", command], tmp, [tmp], {**self._proxy(), **env}
            )
            return await sh(argv, tmp, timeout, full, self.db, label)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def _proxy(self) -> dict[str, str]:
        """With sandbox.network = "model", what lets a command reach the allowed hosts, as a turn can."""
        proxy = self.ctl and self.ctl.proxy
        if not proxy:
            return {}
        url = f"http://127.0.0.1:{proxy.sockets[0].getsockname()[1]}"
        return {"HTTPS_PROXY": url, "https_proxy": url}

    async def eval_loop(self) -> None:
        while True:
            try:
                await self.evaluate()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("hidden eval")
            await asyncio.sleep(2)
