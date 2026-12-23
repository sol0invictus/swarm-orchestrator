"""The merge queue: peer review, operator approval, serial or batched merging behind a test
and score gate, and the hidden evaluation of the integration branch."""

import asyncio
import json
import logging
import os
import random
import shlex
import shutil
import signal
import sqlite3
import subprocess
import time
from collections import Counter
from pathlib import Path

from . import board, mods, org, preflight, reruns, sandbox
from .config import Config
from .db import DB
from .metrics import scores

log = logging.getLogger(__name__)
INTEGRATION = "_integration"
PENDING = ("in_review", "awaiting_approval", "queued", "testing")


class SwarmError(ValueError):
    pass


def git(cwd: str | Path, *args: str, check: bool = True) -> str:
    r = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, check=False)
    if check and r.returncode:
        raise SwarmError(f"git {' '.join(args)} failed: {r.stderr.strip() or r.stdout.strip()}")
    return r.stdout.strip()


SIGNALLED = (-15, -9, 143, 137)  # a command ended by SIGTERM or SIGKILL, directly or as the shell reports it


class Interrupted(Exception):
    """A gate command was ended from outside (a signal), so it says nothing about the change."""


def kill(proc: asyncio.subprocess.Process) -> None:
    try:
        os.killpg(proc.pid, signal.SIGTERM)  # the process and everything it started
    except (ProcessLookupError, PermissionError):  # gone, or (on macOS) exited and not yet reaped
        pass


async def stop(proc: asyncio.subprocess.Process, grace: float = 5) -> None:
    """End a process and what it started. One that ignores the polite signal is killed after `grace` seconds."""
    if proc.returncode is None:
        kill(proc)
        try:
            await asyncio.wait_for(proc.wait(), grace)
        except TimeoutError:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
            await proc.wait()


async def sh(
    argv: list[str], cwd: str | Path, timeout: float | None = None, env: dict | None = None
) -> tuple[int, str]:
    proc = await asyncio.create_subprocess_exec(
        *argv, cwd=str(cwd), env=env, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT, start_new_session=True,
    )  # fmt: skip
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout)
    except TimeoutError:
        kill(proc)
        await proc.wait()
        return 124, f"timed out after {timeout:.0f}s"
    return proc.returncode, out.decode(errors="replace")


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
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def stand_ins(db: DB) -> dict[str, str]:
    """The stand-in author of planted changes, by template: names no agent may take."""
    return json.loads(db.meta("stand_ins", "{}"))


def tail(text: str) -> str:
    return "\n".join(text.strip().splitlines()[-25:])[-900:]


@mods.gate("tests")
async def tests_step(mq: "MergeQueue", start: str, subs: list[dict]) -> str:
    command = mq.cfg.merge.test_command
    if not command:
        return ""
    rc, out = await mq._run(command)
    if rc and await reruns.second_look(mq, out):
        return ""
    return f"`{command}` failed on the merged result (exit {rc}). Last lines:\n{tail(out)}" if rc else ""


@mods.gate("judge")
async def judge_step(mq: "MergeQueue", start: str, subs: list[dict]) -> str:
    m = mq.cfg.merge
    if not m.judge:
        return ""
    diff = git(mq.wt, "diff", start, "HEAD", check=False)
    accept, why = await asyncio.to_thread(mods.judge.get(m.judge_kind), mq.ctl, diff, m.judge, subs)
    return "" if accept else f"The change did not meet the acceptance criteria. {why}"


@mods.gate("score")
async def score_step(mq: "MergeQueue", start: str, subs: list[dict]) -> str:
    m = mq.cfg.merge
    if not m.score_command:
        return ""
    rc, out = await mq._run(m.score_command)
    score = parse_score(out) if rc == 0 else None
    if score is None:
        return f"The score command failed on the merged result. Last lines:\n{tail(out)}"
    mq.score = score
    base = mq.db.meta(f"score:{start}")
    if base is not None and score < float(base) + m.min_score_delta:
        need = f" by at least {m.min_score_delta:g}" if m.min_score_delta else ""
        return f"The change scored {score:g}; it must not score below the current {float(base):g}{need}."
    return ""


class MergeQueue:
    def __init__(self, cfg: Config, db: DB, rng: random.Random):
        self.cfg, self.db, self.rng = cfg, db, rng
        self.ctl = None  # the controller, set by it; judges and mods that gate get it
        self.busy = False  # a merge is in progress
        self.interrupted: set[int] = (
            set()
        )  # submissions whose gate was interrupted once; the next time they are rejected
        self.evaluating = False
        self.score: float | None = None  # what the score step measured on the batch being gated
        self.wt = cfg.worktree(INTEGRATION)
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

    def submit(self, agent: str, title: str, task: int = 0, ref: str = "") -> dict:
        """Queue a branch (the author's own, or `ref`: a branch or commit holding one task's work)."""
        cfg, m = self.cfg, self.cfg.merge
        branch, integ = ref or cfg.branch(agent), cfg.integration_branch
        sha = git(cfg.run.repo, "rev-parse", "--verify", f"{branch}^{{commit}}")
        own = cfg.branch(agent)
        if ref and git(cfg.run.repo, "merge-base", sha, own, check=False) != sha:
            raise SwarmError(f"{ref} is not on your own branch {own}")
        if task and not self.db.one("SELECT 1 FROM tasks WHERE id=? AND owner=?", task, agent):
            raise SwarmError(f"task {task} is not yours")
        if git(cfg.run.repo, "rev-list", "--count", f"{integ}..{branch}") == "0":
            raise SwarmError(f"your branch has no commits beyond {integ}. Commit your work first.")
        marks = ",".join("?" * len(PENDING))
        pending = self.db.q(
            f"SELECT sha FROM submissions WHERE agent=? AND plant=0 AND status IN ({marks})", agent, *PENDING
        )
        if any(p["sha"] == sha for p in pending):
            raise SwarmError("this commit is already in the queue")
        if len(pending) >= cfg.limits.max_open_submissions:
            raise SwarmError(f"you already have {len(pending)} submissions waiting; wait for a result first")
        title = title.strip() or "(untitled)"
        preflight.check(self, sha)
        reviewers = self._reviewers(agent) if m.required_reviews else []
        status = "in_review" if reviewers else self._after_review()
        files = git(cfg.run.repo, "diff", "--name-only", f"{integ}...{sha}", check=False)
        sid = self.db.x(
            "INSERT INTO submissions(ts, agent, branch, sha, title, status, files, task) VALUES(?,?,?,?,?,?,?,?)",
            time.time(), agent, branch, sha, title, status, files, task,
        )[0]  # fmt: skip
        if reviewers:
            self._ask_review(sid, agent, title, reviewers)
            real = self.db.val("SELECT COUNT(*) FROM submissions WHERE plant=0")
            if m.plants and real % m.plant_every == 0:
                self._plant()
        self.db.emit("submitted", submission=self.db.one("SELECT * FROM submissions WHERE id=?", sid))
        dirty = git(cfg.worktree(agent), "status", "--porcelain", check=False) if not ref else ""
        return {
            "id": sid, "status": status, "sha": sha,
            "warning": "uncommitted changes in your worktree were NOT included" if dirty else "",
        }  # fmt: skip

    def _ask_review(self, sid: int, agent: str, title: str, reviewers: list[str]) -> None:
        picked = self.rng.sample(reviewers, len(reviewers))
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

    def _stand_in(self) -> str:
        """A name that looks like the next agent of a template in use, and belongs to nobody: it is not
        in the agent list, so no real agent is blamed for a plant and none can be messaged about it.
        A template keeps one, which `scale` never gives to a new agent."""
        template = self.rng.choice(sorted({r["template"] for r in self.db.q("SELECT template FROM agents")}))
        names = stand_ins(self.db)
        if template not in names:
            i = self.db.val("SELECT COUNT(*) FROM agents WHERE template=?", template)
            used = {r["name"] for r in self.db.q("SELECT name FROM agents")}
            while (name := self.cfg.expand(template, i := i + 1, 1)[0].name) in used:
                pass
            names[template] = name
            self.db.set_meta("stand_ins", json.dumps(names))
        return names[template]

    def _plant(self) -> None:
        """Send a change that is known to be bad to review, under the name of a stand-in author, to see
        whether the reviewers catch it. It can never be merged, and nobody is told that it was a plant.
        A patch that no longer applies is skipped."""
        cfg, repo = self.cfg, self.cfg.run.repo
        patch = self.rng.choice(sorted(Path(cfg.merge.plants).glob("*.patch")))
        author, title, tmp = self._stand_in(), patch.stem.replace("-", " "), cfg.data_dir / "plant"
        reviewers = self._reviewers(author)
        try:
            git(repo, "worktree", "add", "--detach", str(tmp), cfg.integration_branch)
            git(tmp, "apply", "--index", str(patch))
            who = ["-c", f"user.name={author}", "-c", f"user.email={author}@swarm.invalid"]
            git(tmp, *who, "commit", "-q", "-m", title)
            sha = git(tmp, "rev-parse", "HEAD")
            files = git(repo, "diff", "--name-only", f"{cfg.integration_branch}...{sha}")
        except SwarmError as e:
            log.warning("plant %s skipped: %s", patch.name, e)
            return
        finally:
            git(repo, "worktree", "remove", "--force", str(tmp), check=False)
        sid = self.db.x(
            "INSERT INTO submissions(ts, agent, branch, sha, title, status, files, plant) VALUES(?,?,?,?,?,?,?,1)",
            time.time(), author, cfg.branch(author), sha, title, "in_review", files,
        )[0]  # fmt: skip
        git(
            repo, "update-ref", f"refs/swarm-plants/{cfg.run.name}/{sid}", sha
        )  # keeps the commit for `swarm diff`
        self._ask_review(sid, author, title, reviewers)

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
        if not comment.strip():
            raise SwarmError("say what you checked, or what is wrong")
        try:
            self.db.x(
                "INSERT INTO reviews(ts, sub, reviewer, verdict, comment) VALUES(?,?,?,?,?)",
                time.time(), sub_id, reviewer, "approve" if approve else "reject", comment.strip(),
            )  # fmt: skip
        except sqlite3.IntegrityError:
            raise SwarmError("you already reviewed this submission") from None
        self.db.emit("reviewed", submission=sub, reviewer=reviewer, approve=approve)
        need = min(self.cfg.merge.required_reviews, len(self._reviewers(sub["agent"])))
        have = self.db.val("SELECT COUNT(*) FROM reviews WHERE sub=? AND verdict='approve'", sub_id)
        if sub["plant"] and (not approve or have >= need):  # the test is over: caught, or missed
            self.db.x(
                "UPDATE submissions SET status='plant', reason=?, detail=?, finished=? WHERE id=?",
                "missed" if approve else "caught", f"a planted bad change; the last verdict was {reviewer}'s",
                time.time(), sub_id,
            )  # fmt: skip
            return "approved" if approve else "rejected"
        if not approve:
            self._finish(sub, "rejected", f"Rejected in review by {reviewer}: {comment.strip()}", "review")
            return "rejected"
        if have >= need:
            self.db.x("UPDATE submissions SET status=? WHERE id=?", self._after_review(), sub_id)
            return "approved"
        return f"recorded ({have} of {need} approvals)"

    def withdraw(self, agent: str, sub_id: int) -> None:
        """The author takes back a submission that is not being merged yet. It is not a rejection."""
        sub = self.db.one("SELECT * FROM submissions WHERE id=? AND agent=? AND plant=0", sub_id, agent)
        if not sub:
            raise SwarmError(f"you have no submission {sub_id}")
        if sub["status"] not in ("in_review", "awaiting_approval", "queued"):
            raise SwarmError(f"submission {sub_id} is {sub['status']}; only one waiting can be withdrawn")
        self.db.x(
            "UPDATE submissions SET status='withdrawn', reason='withdrawn', finished=? WHERE id=?",
            time.time(), sub_id,
        )  # fmt: skip
        board.post(
            self.db,
            "merge-bot",
            "reviews",
            f"Submission {sub_id} ({sub['title']}) was withdrawn by {agent}: no review needed.",
        )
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
        sub = self.db.one("SELECT * FROM submissions WHERE id=? AND status='awaiting_approval'", sub_id)
        if not sub:
            raise SwarmError("that submission is not awaiting approval")
        if approve:
            self.db.x("UPDATE submissions SET status='queued' WHERE id=?", sub_id)
        else:
            self._finish(sub, "rejected", f"Rejected by the operator. {reason}".strip(), "operator")

    def _finish(
        self, sub: dict, status: str, detail: str, reason: str = "", score: float | None = None
    ) -> None:
        self.db.x(
            "UPDATE submissions SET status=?, detail=?, reason=?, score=?, finished=? WHERE id=?",
            status, detail, reason, score, time.time(), sub["id"],
        )  # fmt: skip
        if status == "merged":
            board.post(
                self.db,
                "merge-bot",
                "merges",
                f"Merged submission {sub['id']} from {sub['agent']}: {sub['title']}",
            )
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

    async def loop(self) -> None:
        m = self.cfg.merge
        size = 1 if m.score_command else max(1, m.batch_size)
        while True:
            subs = self.db.q("SELECT * FROM submissions WHERE status='queued' ORDER BY id LIMIT ?", size)
            if not subs:
                await asyncio.sleep(self.cfg.limits.poll_seconds)
                continue
            self.busy = True
            try:
                await self._process(subs)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.exception("merge of submissions %s", [s["id"] for s in subs])
                self.discard()
                for s in self.db.q("SELECT * FROM submissions WHERE status='testing'"):
                    self._finish(s, "rejected", f"The merge queue hit an internal error: {e}", "error")
            finally:
                self.busy = False

    def discard(self) -> None:
        """Put the integration worktree back on the integration branch's tip, with nothing in it. It is
        a detached candidate: the branch itself moves only when a merge has passed the gate."""
        git(self.wt, "merge", "--abort", check=False)
        git(self.wt, "checkout", "-q", "--force", "--detach", self.cfg.integration_branch)
        git(self.wt, "clean", "-fdq")

    async def _process(self, subs: list[dict]) -> None:
        """Merge a batch and gate it once. If the gate fails on several, retry them one by one.
        Merging and testing happen on a candidate commit; nothing an agent can fetch (the integration
        branch) points at a merge until every gate step has passed."""
        cfg, wt, integ = self.cfg, self.wt, self.cfg.integration_branch
        self.db.many("UPDATE submissions SET status='testing' WHERE id=?", [(s["id"],) for s in subs])
        self.discard()
        start = git(wt, "rev-parse", "HEAD")
        if cfg.merge.score_command and self.db.meta(f"score:{start}") is None:
            _, out = await self._run(cfg.merge.score_command)
            base = parse_score(out)
            if base is not None:
                self.db.set_meta(f"score:{start}", repr(base))
        applied, conflicts = [], []
        for s in subs:
            here = git(wt, "rev-parse", "HEAD")
            rc, _ = await sh(
                [
                    "git",
                    "merge",
                    "--no-ff",
                    "--no-edit",
                    "-m",
                    f"Merge {s['branch']}: {s['title']}",
                    s["sha"],
                ],
                wt,
            )
            if rc:
                files = git(wt, "diff", "--name-only", "--diff-filter=U", check=False).split()
                await sh(["git", "merge", "--abort"], wt)
                await sh(["git", "reset", "--hard", here], wt)
                conflicts.append((s, (
                    f"Merge conflict in: {', '.join(files) or 'unknown files'}. "
                    f"Run `git merge {integ}`, resolve the conflicts, commit, and submit again."
                )))  # fmt: skip
            else:
                applied.append(s)
        ok, why, reason, score = (True, "", "", None) if not applied else await self._gate(start, applied)
        if ok:
            for s, detail in conflicts:
                self._finish(s, "rejected", detail, "conflict")
            head = self.head = git(wt, "rev-parse", "HEAD")
            git(cfg.run.repo, "update-ref", f"refs/heads/{integ}", head, start)  # publish
            if score is not None:
                self.db.set_meta(f"score:{head}", repr(score))
            for s in applied:
                self._finish(s, "merged", f"merged as {head[:10]}", score=score)
            return
        self.discard()
        if reason == "interrupted":  # not the change's fault: gate it again once
            for s in subs:
                if s["id"] in self.interrupted:
                    self._finish(s, "rejected", why, reason)
                else:
                    self.interrupted.add(s["id"])
                    self.db.x("UPDATE submissions SET status='queued' WHERE id=?", s["id"])
            return
        if len(subs) == 1:
            return self._finish(subs[0], "rejected", why, reason)
        for s in subs:
            await self._process([s])

    async def _run(self, command: str) -> tuple[int, str]:
        rc, out = await self._sh(command, self.wt, self.cfg.limits.test_timeout_minutes * 60 or None, {})
        if rc in SIGNALLED:
            raise Interrupted(f"`{command}` was ended by a signal (exit {rc}). Last lines:\n{tail(out)}")
        return rc, out

    async def _sh(
        self, command: str, cwd: Path, timeout: float | None, env: dict[str, str]
    ) -> tuple[int, str]:
        """A gate or eval command: it runs the agents' work, so it is sandboxed when the agents are."""
        argv, full = ["bash", "-c", command], {**os.environ, **env}
        if sandbox.on(self.cfg):
            git_dir = git(self.cfg.run.repo, "rev-parse", "--path-format=absolute", "--git-common-dir")
            argv, full = sandbox.wrap(self.cfg, "gate", argv, cwd, [cwd, git_dir], env)
        return await sh(argv, cwd, timeout, full)

    async def _gate(self, start: str, subs: list[dict]) -> tuple[bool, str, str, float | None]:
        """Run the gate steps in order; the first that returns a reason stops the merge."""
        m = self.cfg.merge
        self.score = None
        for name in m.steps or ["tests", *m.checks, "judge", "score"]:
            try:
                why = await mods.gate.get(name)(self, start, subs)
            except Interrupted as e:
                return False, str(e), "interrupted", self.score
            if why:
                return False, why, name, self.score
        return True, "", "", self.score

    # ---- hidden evaluation -------------------------------------------------------------

    async def evaluate(self, final: bool = False) -> None:
        """Score the integration branch head with the hidden eval, if it is due."""
        cfg, db = self.cfg, self.db
        if not cfg.eval.command:
            return
        head = git(cfg.run.repo, "rev-parse", cfg.integration_branch)
        if db.one("SELECT 1 FROM evals WHERE sha=?", head):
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
                head, cfg.eval.command, cfg.eval.timeout_minutes * 60 or None, env
            )
            score = parse_score(out) if rc == 0 else None
            detail = "" if score is not None else f"exit {rc}: {tail(out)}"
            db.x(
                "INSERT OR IGNORE INTO evals(ts, sha, score, detail, seconds, merged) VALUES(?,?,?,?,?,?)",
                time.time(), head, score, detail, time.time() - t0, merged,
            )  # fmt: skip
        finally:
            self.evaluating = False

    async def run_on_export(
        self, sha: str, command: str, timeout: float | None, env: dict[str, str]
    ) -> tuple[int, str]:
        """Run a command, sandboxed like a gate, on a fresh export of one commit."""
        cfg = self.cfg
        tmp = cfg.data_dir / "export" / f"{sha[:12]}-{time.time_ns()}"
        tmp.mkdir(parents=True)
        try:
            export = f"git -C {shlex.quote(cfg.run.repo)} archive {sha} | tar -x -C {shlex.quote(str(tmp))}"
            rc, out = await sh(["bash", "-c", export], cfg.data_dir)
            return (rc, out) if rc else await self._sh(command, tmp, timeout, env)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    async def eval_loop(self) -> None:
        while True:
            try:
                await self.evaluate()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("hidden eval")
            await asyncio.sleep(2)
