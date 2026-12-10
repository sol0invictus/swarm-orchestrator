"""The controller: worktrees, one turn loop per agent, budgets, and the serial merge queue."""

import asyncio
import logging
import os
import secrets
import signal
import subprocess
import sys
import time
from collections import defaultdict
from pathlib import Path

from . import board
from .config import AgentSpec, Config
from .db import DB
from .harness import HARNESSES, Parsed

log = logging.getLogger(__name__)
INTEGRATION = "_integration"
MAX_FAILURES = 3


class SwarmError(ValueError):
    pass


def git(cwd: str | Path, *args: str, check: bool = True) -> str:
    r = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, check=False)
    if check and r.returncode:
        raise SwarmError(f"git {' '.join(args)} failed: {r.stderr.strip() or r.stdout.strip()}")
    return r.stdout.strip()


async def sh(argv: list[str], cwd: str | Path, timeout: float | None = None) -> tuple[int, str]:
    proc = await asyncio.create_subprocess_exec(
        *argv,
        cwd=str(cwd),
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        start_new_session=True,
    )
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout)
    except TimeoutError:
        _kill(proc)
        await proc.wait()
        return 124, f"timed out after {timeout:.0f}s"
    return proc.returncode, out.decode(errors="replace")


def _kill(proc: asyncio.subprocess.Process) -> None:
    try:
        os.killpg(proc.pid, signal.SIGTERM)  # the harness and every tool process it started
    except ProcessLookupError:
        pass


class Controller:
    def __init__(self, cfg: Config, db: DB):
        self.cfg, self.db = cfg, db
        self.url = f"http://{cfg.run.host}:{cfg.run.port}"
        self.procs: dict[str, asyncio.subprocess.Process] = {}
        self.sem = asyncio.Semaphore(cfg.limits.max_parallel)
        self.failures: dict[str, int] = defaultdict(int)
        self.nudges: dict[str, int] = defaultdict(int)
        self.jobs: list[asyncio.Task] = []
        self.git_dir = git(cfg.run.repo, "rev-parse", "--path-format=absolute", "--git-common-dir")

    # ---- setup -------------------------------------------------------------------------

    def setup(self) -> None:
        cfg, db = self.cfg, self.db
        (cfg.data_dir / "logs").mkdir(parents=True, exist_ok=True)
        repo, integ = cfg.run.repo, cfg.integration_branch
        if not git(repo, "branch", "--list", integ):
            git(repo, "branch", integ, cfg.run.base_branch)
        git(repo, "worktree", "prune")
        for name in [INTEGRATION] + [a.name for a in cfg.agents]:
            path = cfg.worktree(name)
            if path.exists():
                continue
            branch = integ if name == INTEGRATION else cfg.branch(name)
            if git(repo, "branch", "--list", branch):
                git(repo, "worktree", "add", str(path), branch)
            else:
                git(repo, "worktree", "add", "-b", branch, str(path), integ)
        # A restart may have interrupted a merge: put the integration worktree back on its branch head.
        wt = cfg.worktree(INTEGRATION)
        git(wt, "merge", "--abort", check=False)
        git(wt, "reset", "--hard", "HEAD")
        db.x("UPDATE submissions SET status='queued' WHERE status='testing'")

        for a in cfg.agents:
            db.x(
                "INSERT INTO agents(name, harness, model, lane, token) VALUES(?,?,?,?,?) "
                "ON CONFLICT(name) DO UPDATE SET harness=excluded.harness, model=excluded.model, lane=excluded.lane",
                a.name,
                a.harness,
                a.model,
                a.lane,
                secrets.token_urlsafe(24),
            )
        db.x("UPDATE agents SET state='idle' WHERE state='running'")
        if db.meta("operator_token") is None:
            db.set_meta("operator_token", secrets.token_urlsafe(24))
            db.set_meta("started_at", str(time.time()))
            for t in cfg.tasks:
                db.x(
                    "INSERT INTO tasks(title, body, lane) VALUES(?,?,?)",
                    t["title"],
                    t.get("body", ""),
                    t.get("lane", ""),
                )

    async def start(self) -> None:
        self.jobs = [asyncio.create_task(self._agent_loop(a, i)) for i, a in enumerate(self.cfg.agents)]
        self.jobs.append(asyncio.create_task(self._merge_loop()))

    async def stop(self) -> None:
        for job in self.jobs:
            job.cancel()
        for proc in self.procs.values():
            _kill(proc)
        await asyncio.gather(*self.jobs, return_exceptions=True)

    # ---- human controls ----------------------------------------------------------------

    def control(self, name: str, action: str) -> None:
        """pause | resume | stop | reset. `stop` also kills the turn in progress."""
        if not self.db.agent(name):
            raise SwarmError(f"no agent {name}")
        if action == "pause":
            self.db.x("UPDATE agents SET hold='paused' WHERE name=?", name)
        elif action == "resume":
            self.failures[name] = self.nudges[name] = 0
            self.db.x("UPDATE agents SET hold='', note='' WHERE name=?", name)
        elif action == "stop":
            self.db.x("UPDATE agents SET hold='stopped' WHERE name=?", name)
            if name in self.procs:
                _kill(self.procs[name])
        elif action == "reset":  # forget the harness session: the next turn starts from the kickoff prompt
            self.db.x("UPDATE agents SET session_id='' WHERE name=?", name)
        else:
            raise SwarmError(f"unknown action {action}")

    # ---- agent turns -------------------------------------------------------------------

    def _exhausted(self, row: dict) -> str:
        lim = self.cfg.limits
        if lim.max_turns and row["turns"] >= lim.max_turns + row["extra_turns"]:
            return f"turn budget used ({row['turns']})"
        if lim.max_tokens and row["tokens_in"] + row["tokens_out"] >= lim.max_tokens:
            return "token budget used"
        if lim.max_usd and row["usd"] >= lim.max_usd:
            return "cost budget used"
        if (
            lim.max_run_minutes
            and time.time() - float(self.db.meta("started_at")) >= lim.max_run_minutes * 60
        ):
            return "run time limit reached"
        if lim.max_run_usd and self.db.one("SELECT SUM(usd) AS s FROM agents")["s"] >= lim.max_run_usd:
            return "run cost limit reached"
        return ""

    def _kickoff(self, spec: AgentSpec) -> str:
        cfg = self.cfg
        integ = cfg.integration_branch
        gate = (
            f"it merges cleanly and `{cfg.run.test_command}` passes"
            if cfg.run.test_command
            else "it merges cleanly"
        )
        lane = f' in lane "{spec.lane}"' if spec.lane else ""
        role = "\n\n".join(p for p in (cfg.lanes.get(spec.lane, ""), spec.prompt) if p)
        channels = ", ".join(f"#{c}" for c in dict.fromkeys(["general", spec.lane or "general", "merges"]))
        return f"""{cfg.run.goal}

You are agent "{spec.name}"{lane}, one of several agents working on this repository at the same time.
You have your own git worktree (the current directory) on branch {cfg.branch(spec.name)}.
{role}

How the swarm works:
- Coordinate on the message board with the `swarm` command, which is on your PATH:
    swarm read <channel>            recent messages ({channels})
    swarm post <channel> "<text>"   add --thread <msg id> to reply in a thread
    swarm dm <agent> "<text>"       agents: {", ".join(a.name for a in cfg.agents)}; the operator is "human"
    swarm search "<text>"
    swarm tasks | swarm claim <id> | swarm done <id>
- Before starting something, read the board and the task list so you do not duplicate work. Claim a task
  before working on it, and post a short note on what you are doing. Mention others as @name.
- Posts are capped at {cfg.limits.max_post_chars} characters. DMs, @mentions and replies in your threads
  are delivered to you automatically at the start of each turn. Other channel traffic is not; read it.
- Commit on your own branch only. When a change is ready run: swarm submit "<title>"
  A merge queue merges it into {integ} only if {gate}. You are told the outcome.
  After submitting, mark the task done. If the merge is rejected, fix it and submit again.
- Pick up others' merged work often with: git merge {integ}
- Never push, never switch branches, and never touch files outside this worktree.
- Nobody reads the text you write in your turn. To answer a message, use `swarm dm` or
  `swarm post ... --thread <msg id>`.
- When nothing is left for you to do, say so in one line and stop."""

    def _next_prompt(self, spec: AgentSpec, row: dict) -> tuple[str, list[dict]] | None:
        name, lim = spec.name, self.cfg.limits
        notes = board.notifications(self.db, name, row["cursor"])
        news = (
            "[swarm] New on the board for you (answer with `swarm dm` or `swarm post --thread`, "
            "not in your turn text):\n" + "\n".join(board.render(m) for m in notes)
            if notes
            else ""
        )
        if not row["session_id"]:
            return "\n\n".join(p for p in (self._kickoff(spec), news) if p), notes
        mine = self.db.q("SELECT id, title FROM tasks WHERE status='claimed' AND owner=?", name)
        free = self.db.q("SELECT id, title FROM tasks WHERE status='open' AND lane IN ('', ?)", spec.lane)
        if notes:
            self.nudges[name] = 0
        elif self.cfg.run.keep_going or ((mine or free) and self.nudges[name] < lim.idle_nudges):
            self.nudges[name] += 1
        else:
            return None
        parts = [news] if news else []
        if mine:
            parts.append(
                "[swarm] Tasks you have claimed: " + "; ".join(f"#{t['id']} {t['title']}" for t in mine)
            )
        elif free:
            parts.append(
                "[swarm] Open tasks you could claim: " + "; ".join(f"#{t['id']} {t['title']}" for t in free)
            )
        budget = f" of {lim.max_turns + row['extra_turns']}" if lim.max_turns else ""
        parts.append(
            f"[swarm] Turn {row['turns'] + 1}{budget}. Continue your work, "
            "or reply in one line if there is nothing left for you to do."
        )
        return "\n\n".join(parts), notes

    def _event(self, agent: str, turn: int, kind: str, data: str) -> None:
        self.db.x(
            "INSERT INTO events(ts, agent, turn, kind, data) VALUES(?,?,?,?,?)",
            time.time(),
            agent,
            turn,
            kind,
            data,
        )

    async def _agent_loop(self, spec: AgentSpec, index: int) -> None:
        name = spec.name
        await asyncio.sleep(index * self.cfg.run.stagger_seconds)
        while True:
            try:
                row = self.db.agent(name)
                why = "" if row["hold"] else self._exhausted(row)
                nxt = None if row["hold"] or why else self._next_prompt(spec, row)
                if nxt is None:
                    state = "exhausted" if why else "idle"
                    if (row["state"], row["note"]) != (state, why or row["note"]):
                        self.db.x(
                            "UPDATE agents SET state=?, note=? WHERE name=?", state, why or row["note"], name
                        )
                    await asyncio.sleep(2)
                    continue
                async with self.sem:
                    if not self.db.agent(name)["hold"]:
                        await self._run_turn(spec, row, *nxt)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("agent loop %s", name)
                await asyncio.sleep(5)

    async def _run_turn(self, spec: AgentSpec, row: dict, prompt: str, notes: list[dict]) -> None:
        name, lim = spec.name, self.cfg.limits
        adapter = HARNESSES[spec.harness]
        turn = row["turns"] + 1
        resume = bool(row["session_id"])
        session = row["session_id"] or adapter.new_session()
        argv = adapter.argv(spec, prompt, session, resume, self.git_dir, lim)
        env = {
            **os.environ,
            "SWARM_URL": self.url,
            "SWARM_TOKEN": row["token"],
            "SWARM_AGENT": name,
            "PATH": f"{Path(sys.executable).parent}{os.pathsep}{os.environ.get('PATH', '')}",
        }
        self.db.x("UPDATE agents SET state='running', note='' WHERE name=?", name)
        self._event(name, turn, "prompt", prompt)
        total = Parsed()
        timed_out = False
        scripted = spec.harness == "command"
        proc = await asyncio.create_subprocess_exec(
            *argv,
            cwd=str(self.cfg.worktree(name)),
            env=env,
            stdin=asyncio.subprocess.PIPE if scripted else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            limit=2**24,
            start_new_session=True,
        )
        self.procs[name] = proc
        if scripted:
            proc.stdin.write(prompt.encode())
            proc.stdin.close()

        async def pump() -> None:
            with open(self.cfg.data_dir / "logs" / f"{name}.jsonl", "ab") as raw:  # noqa: ASYNC230 - small local appends
                while True:
                    try:
                        line = await proc.stdout.readline()
                    except ValueError:  # one line larger than the stream limit: skip it
                        continue
                    if not line:
                        break
                    raw.write(line)
                    p = adapter.parse(line.decode(errors="replace").strip())
                    for kind, text in p.events:
                        self._event(name, turn, kind, text)
                    total.session_id = p.session_id or total.session_id
                    total.tokens_in += p.tokens_in
                    total.tokens_out += p.tokens_out
                    total.usd += p.usd
                    total.done = total.done or p.done
                    total.error = p.error or total.error
            await proc.wait()

        try:
            await asyncio.wait_for(pump(), lim.turn_timeout_minutes * 60 or None)
        except TimeoutError:
            timed_out = True
        finally:
            if proc.returncode is None:
                _kill(proc)
                await proc.wait()
            self.procs.pop(name, None)

        ok = proc.returncode == 0 and not timed_out and (total.done or scripted)
        # A session is adopted only after a good turn (or a timeout, where real work may exist),
        # so a turn that failed at startup is retried from the kickoff prompt.
        note = ""
        if ok:
            self.failures[name] = 0
            if notes:
                self.db.x("UPDATE agents SET cursor=? WHERE name=?", notes[-1]["id"], name)
        elif self.db.agent(name)["hold"] == "stopped":
            note = "stopped by the operator"
        else:
            self.failures[name] += 1
            note = (
                f"turn timed out after {lim.turn_timeout_minutes} min"
                if timed_out
                else total.error or f"harness exited with code {proc.returncode}"
            )
            if self.failures[name] >= MAX_FAILURES:
                self.db.x("UPDATE agents SET hold='paused' WHERE name=?", name)
                note = f"paused after {MAX_FAILURES} failed turns in a row. Last: {note}"
        if note:
            self._event(name, turn, "error", note)
        # Some harnesses report running totals for a resumed session; charge only what this turn added.
        spent, sess = {}, {}
        for key, col in (("tokens_in", "sess_in"), ("tokens_out", "sess_out"), ("usd", "sess_usd")):
            reported = getattr(total, key)
            before = row[col] if resume and key in adapter.running_totals else 0
            spent[key] = max(0, reported - before)
            sess[col] = max(reported, before) if key in adapter.running_totals else 0
        self.db.x(
            "UPDATE agents SET state='idle', note=?, session_id=?, turns=turns+1, tokens_in=tokens_in+?, "
            "tokens_out=tokens_out+?, usd=usd+?, sess_in=?, sess_out=?, sess_usd=? WHERE name=?",
            note,
            (total.session_id or session) if ok or timed_out else row["session_id"],
            spent["tokens_in"],
            spent["tokens_out"],
            spent["usd"],
            sess["sess_in"],
            sess["sess_out"],
            sess["sess_usd"],
            name,
        )

    # ---- merge queue -------------------------------------------------------------------

    def submit(self, agent: str, title: str) -> dict:
        cfg = self.cfg
        branch, integ = cfg.branch(agent), cfg.integration_branch
        sha = git(cfg.run.repo, "rev-parse", branch)
        if git(cfg.run.repo, "rev-list", "--count", f"{integ}..{branch}") == "0":
            raise SwarmError(f"your branch has no commits beyond {integ}. Commit your work first.")
        pending = self.db.q(
            "SELECT sha FROM submissions WHERE agent=? AND status IN ('awaiting_approval','queued','testing')",
            agent,
        )
        if any(p["sha"] == sha for p in pending):
            raise SwarmError("this commit is already in the queue")
        if len(pending) >= cfg.limits.max_open_submissions:
            raise SwarmError(f"you already have {len(pending)} submissions waiting; wait for a result first")
        status = "awaiting_approval" if cfg.run.require_approval else "queued"
        sid = self.db.x(
            "INSERT INTO submissions(ts, agent, branch, sha, title, status) VALUES(?,?,?,?,?,?)",
            time.time(),
            agent,
            branch,
            sha,
            title.strip() or "(untitled)",
            status,
        )[0]
        dirty = git(cfg.worktree(agent), "status", "--porcelain", check=False)
        return {
            "id": sid,
            "status": status,
            "warning": "uncommitted changes in your worktree were NOT included" if dirty else "",
        }

    def review(self, sub_id: int, approve: bool, reason: str = "") -> None:
        sub = self.db.one("SELECT * FROM submissions WHERE id=? AND status='awaiting_approval'", sub_id)
        if not sub:
            raise SwarmError("that submission is not awaiting approval")
        if approve:
            self.db.x("UPDATE submissions SET status='queued' WHERE id=?", sub_id)
        else:
            self._finish(sub, "rejected", f"Rejected by the operator. {reason}".strip())

    def _finish(self, sub: dict, status: str, detail: str) -> None:
        self.db.x("UPDATE submissions SET status=?, detail=? WHERE id=?", status, detail, sub["id"])
        if status == "merged":
            board.post(
                self.db,
                "merge-bot",
                "merges",
                f"Merged submission {sub['id']} from @{sub['agent']}: {sub['title']}",
            )
        else:
            channel = board.dm_channel(sub["agent"], "merge-bot")
            board.post(
                self.db,
                "merge-bot",
                channel,
                f"Submission {sub['id']} ({sub['title']}) was not merged. {detail}",
            )

    async def _merge_loop(self) -> None:
        while True:
            sub = self.db.one("SELECT * FROM submissions WHERE status='queued' ORDER BY id LIMIT 1")
            if not sub:
                await asyncio.sleep(1)
                continue
            try:
                await self._merge(sub)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.exception("merge of submission %s", sub["id"])
                self._finish(sub, "rejected", f"The merge queue hit an internal error: {e}")

    async def _merge(self, sub: dict) -> None:
        cfg = self.cfg
        wt, integ = cfg.worktree(INTEGRATION), cfg.integration_branch
        self.db.x("UPDATE submissions SET status='testing' WHERE id=?", sub["id"])
        before = git(wt, "rev-parse", "HEAD")
        rc, _ = await sh(
            [
                "git",
                "merge",
                "--no-ff",
                "--no-edit",
                "-m",
                f"Merge {sub['branch']}: {sub['title']}",
                sub["sha"],
            ],
            wt,
        )
        if rc:
            files = git(wt, "diff", "--name-only", "--diff-filter=U", check=False).split()
            await sh(["git", "merge", "--abort"], wt)
            return self._finish(
                sub,
                "rejected",
                f"Merge conflict in: {', '.join(files) or 'unknown files'}. "
                f"Run `git merge {integ}`, resolve the conflicts, commit, and submit again.",
            )
        if cfg.run.test_command:
            rc, out = await sh(
                ["bash", "-c", cfg.run.test_command], wt, cfg.limits.test_timeout_minutes * 60 or None
            )
            if rc:
                await sh(["git", "reset", "--hard", before], wt)
                await sh(["git", "clean", "-fdq"], wt)
                tail = "\n".join(out.strip().splitlines()[-25:])[-900:]
                return self._finish(
                    sub,
                    "rejected",
                    f"`{cfg.run.test_command}` failed on the merged result (exit {rc}). Last lines:\n{tail}",
                )
        self._finish(sub, "merged", f"merged as {git(wt, 'rev-parse', '--short', 'HEAD')}")
