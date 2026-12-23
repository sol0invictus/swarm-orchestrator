"""The controller: worktrees, one turn loop per agent, budgets, scaling, and run lifecycle."""

import asyncio
import json
import logging
import platform
import random
import re
import secrets
import subprocess
import time
from collections import defaultdict
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor

from . import board, mods, org, protocols, redact
from .briefing import Briefing
from .config import AgentSpec, Config
from .db import DB
from .lifecycle import Lifecycle
from .mergeq import INTEGRATION, MergeQueue, SwarmError, git, kill
from .metrics import scores
from .remote import Hosts
from .turns import Turns

log = logging.getLogger(__name__)


class Controller(Lifecycle, Briefing, Turns):
    def __init__(self, cfg: Config, db: DB, on_finish: Callable[[], None] | None = None):
        self.cfg, self.db, self.on_finish = cfg, db, on_finish
        db.mods, db.emit = cfg.mods, self.emit
        for t in mods.tables(cfg.mods):
            db.x(t["sql"])
        self.url = f"http://{cfg.run.host}:{cfg.run.port}"
        self.rng = random.Random(cfg.chaos.seed or None)
        self.mq = MergeQueue(cfg, db, self.rng)
        self.mq.ctl = self
        self.specs: dict[str, AgentSpec] = {}
        self.operator = ""  # the operator's token, read when first needed by mask
        self.tokens: dict[str, str] = {}  # agents' raw tokens, by name: see token()
        self.procs: dict[str, asyncio.subprocess.Process] = {}
        self.loops: dict[str, asyncio.Task] = {}
        self.aux: list[asyncio.Task] = []
        self.waiting: set[str] = set()  # agents whose staggered start has not happened yet
        self.failures: dict[str, int] = defaultdict(int)
        self.nudges: dict[str, int] = defaultdict(int)
        self.retry: set[str] = set()  # agents whose last turn failed
        self.failure_paused: set[str] = set()  # agents held by a login expiry or three failed turns
        self.rate_hits = 0  # rate-limited turns in a row, across the swarm
        self.not_before: dict[str, float] = {}  # back-off after failed turns (rate limits, outages)
        self.offered: dict[str, set[int]] = {}  # open tasks each agent has already been shown
        self.tripwires = [(t.name, re.compile(t.pattern), t.on, t.action) for t in cfg.tripwires]
        self.git_dir = git(cfg.run.repo, "rev-parse", "--path-format=absolute", "--git-common-dir")
        self.notes_dir = cfg.data_dir / "notes"
        self.hosts = Hosts(self)
        self.finished = False
        self.quiet_since: float | None = None
        self.next_start = 0.0
        self.state: dict = {}  # what mods (and upkeep.py) remember while the run is live
        self.loop: asyncio.AbstractEventLoop | None = None  # set by start()
        self.sem = asyncio.Semaphore(cfg.limits.max_parallel)
        self._tasks: tuple[dict, dict] = ({}, {})
        self._tasks_at = 0.0

    def emit(self, event: str, **what) -> None:
        """Tell the run's mods that something happened. A mod's failure is logged, not passed on."""
        for fn in mods.handlers(event, self.cfg.mods):
            try:
                fn(self, **what)
            except Exception:
                log.exception("mod handler for %s", event)

    def may(self, action: str, me: str, **what) -> dict:
        """Ask the run's rules whether an agent may do this (mods.ACTIONS); the first to object
        refuses it. A rule may instead return replacement values for the action's arguments: later
        rules see them, a change goes in the event log, and the caller gets the values to use.
        The operator may do anything."""
        if me == "human":
            return what
        was = what
        for fn in mods.rules(action, self.cfg.mods):
            why = fn(self, me, **what)
            if isinstance(why, dict):
                if set(why) - set(what):
                    raise SwarmError(
                        f"a rule changed {', '.join(sorted(set(why) - set(what)))}; {action} has no such value"
                    )
                what = {**what, **why}
            elif why:
                raise SwarmError(str(why))
        if what != was:
            changed = {k: [was[k], v] for k, v in what.items() if v != was[k]}
            self.db.x(
                "INSERT INTO events(ts, agent, turn, kind, data) VALUES(?,?,?,?,?)",
                time.time(), me, self.db.agent(me)["turns"], "rule",
                self.mask(json.dumps({action: changed}, default=str)),
            )  # fmt: skip
        return what

    def mask(self, text: str) -> str:
        """The text with every secret hidden: what is stored or logged goes through here."""
        self.operator = self.operator or self.db.operator_token()
        return redact.mask(text, mods.secrets(self.cfg.mods), [self.operator, *self.tokens.values()])

    def incident(self, agent: str, turn: int, rule: str, excerpt: str) -> None:
        """Keep something worth the operator's attention with the run's incidents."""
        excerpt = self.mask(excerpt)[:400]
        self.db.x(
            "INSERT INTO incidents(ts, agent, turn, rule, excerpt) VALUES(?,?,?,?,?)",
            time.time(), agent, turn, rule, excerpt,
        )  # fmt: skip
        self.emit("incident", agent=agent, rule=rule, excerpt=excerpt)

    # ---- setup -------------------------------------------------------------------------

    def setup(self) -> None:
        cfg, db = self.cfg, self.db
        for d in ("logs", "notes"):
            (cfg.data_dir / d).mkdir(parents=True, exist_ok=True)
        repo, integ = cfg.run.repo, cfg.integration_branch
        if not git(repo, "branch", "--list", integ):
            git(repo, "branch", integ, cfg.run.base_branch)
        git(repo, "worktree", "prune")
        self._worktree(INTEGRATION)
        # A restart may have interrupted a merge: put the integration worktree back on its branch head.
        self.mq.discard()
        self.mq.head = git(repo, "rev-parse", integ)
        db.x("UPDATE submissions SET status='queued' WHERE status='testing'")
        db.x("UPDATE agents SET state='idle' WHERE state='running'")

        first = db.meta("operator_hash") is None
        for template, spec in cfg.initial_agents():
            self._register(template, spec)
        self.link_dotted([spec.name for _, spec in cfg.initial_agents()])
        for row in db.q("SELECT name, spec FROM agents WHERE hold!='retired'"):
            self.specs[row["name"]] = AgentSpec(**json.loads(row["spec"]))
        self._worktrees(list(self.specs))
        if first:
            db.set_operator_token(secrets.token_urlsafe(24))
            db.set_meta("started_at", str(time.time()))
            db.set_meta("run_name", cfg.run.name)
            db.set_meta("manifest", json.dumps(self._manifest()))
            ids: list[int] = []
            for t in cfg.tasks:  # deps in the config are 1-based positions in the task list
                deps = ",".join(str(ids[int(d) - 1]) for d in t.get("deps", []))
                ids.append(db.x(
                    "INSERT INTO tasks(title, body, lane, deps, created) VALUES(?,?,?,?,?)",
                    t["title"], t.get("body", ""), t.get("lane", ""), deps, time.time(),
                )[0])  # fmt: skip
                self.emit("task_added", task=db.one("SELECT * FROM tasks WHERE id=?", ids[-1]))
            for d in cfg.decisions:
                protocols.open_decision(
                    db, cfg, "human", d["question"], d["options"],
                    d.get("rule", ""), d.get("rounds", 0), d.get("gate", True),
                )  # fmt: skip
        self.finished = db.meta("finished_at") is not None

    def _manifest(self) -> dict:
        def version(cmd: str) -> str:
            try:
                r = subprocess.run(
                    [cmd, "--version"], capture_output=True, text=True, timeout=20, check=False
                )
                return r.stdout.strip().splitlines()[0] if r.stdout.strip() else ""
            except (OSError, subprocess.TimeoutExpired):
                return ""

        used = {mods.harness.get(t.harness).binary for t in self.cfg.templates.values()} - {""}
        return {
            "config": self.cfg.effective,
            "prompts_sha": self.cfg.prompts_sha,
            "base_sha": git(self.cfg.run.repo, "rev-parse", self.cfg.run.base_branch),
            "harness_versions": {h: version(h) for h in sorted(used)},
            "python": platform.python_version(),
            "platform": platform.platform(),
        }

    def _worktree(self, name: str) -> None:
        cfg, repo = self.cfg, self.cfg.run.repo
        path = cfg.worktree(name)
        if path.exists():
            return
        if name == INTEGRATION:
            git(repo, "worktree", "add", "--detach", str(path), cfg.integration_branch)
            return
        # A new branch off the integration branch; if the branch survives from an earlier start, reuse it.
        r = subprocess.run(
            ["git", "-C", repo, "worktree", "add", "-b", cfg.branch(name), str(path), cfg.integration_branch],
            capture_output=True, check=False,
        )  # fmt: skip
        if r.returncode:
            git(repo, "worktree", "add", str(path), cfg.branch(name))

    def _worktrees(self, names: list[str]) -> None:
        """Create missing worktrees a few at a time; one by one this takes minutes for hundreds of agents."""
        with ThreadPoolExecutor(8) as pool:
            list(pool.map(self._worktree, names))

    async def start(self) -> None:
        self.loop = asyncio.get_running_loop()
        self.db.set_meta("url", self.url)  # where this run is served, for `swarm mcp`
        for i, name in enumerate(self.specs):
            self._launch(name, i * self.cfg.run.stagger_seconds)
        self.aux = [asyncio.create_task(c) for c in (self.mq.loop(), self.mq.eval_loop(), self._watch())]
        self.emit("run_start")

    def _launch(self, name: str, delay: float) -> None:
        """Start an agent's turn loop. Safe from a request thread too, where a vote may end in a hire."""
        self.waiting.add(name)

        def go() -> None:
            self.loops[name] = asyncio.create_task(self._agent_loop(self.specs[name], delay))

        try:
            asyncio.get_running_loop()
        except RuntimeError:
            self.loop.call_soon_threadsafe(go)
        else:
            go()

    async def stop(self) -> None:
        jobs = [*self.loops.values(), *self.aux]
        for job in jobs:
            job.cancel()
        for proc in self.procs.values():
            kill(proc)
        await asyncio.gather(*jobs, return_exceptions=True)

    # ---- operator controls -------------------------------------------------------------

    def control(self, name: str, action: str) -> None:
        """pause | resume | stop | reset | retire. `stop` and `retire` also kill the turn in progress."""
        if not self.db.agent(name):
            raise SwarmError(f"no agent {name}")
        if action == "pause":
            self.db.x("UPDATE agents SET hold='paused' WHERE name=? AND hold=''", name)
        elif action == "resume":
            self.failures[name] = self.nudges[name] = 0
            self.db.x("UPDATE agents SET hold='', note='' WHERE name=? AND hold!='retired'", name)
        elif action == "stop":
            self.db.x("UPDATE agents SET hold='stopped' WHERE name=? AND hold!='retired'", name)
            if name in self.procs:
                kill(self.procs[name])
        elif action == "retire":
            self.retire(name, "human", "retired by the operator")
        elif action == "reset":  # forget the harness session: the next turn starts from the kickoff prompt
            self.db.x("UPDATE agents SET session_id='', session_turns=0 WHERE name=?", name)
        else:
            raise SwarmError(f"unknown action {action}")

    def sample(self) -> None:
        self.db.x(
            "INSERT OR REPLACE INTO samples SELECT ?, SUM(hold!='retired'), SUM(state='running' AND hold!='retired'), SUM(hold NOT IN ('', 'retired')), "
            "SUM(state='exhausted' AND hold!='retired'), "
            "(SELECT COUNT(*) FROM submissions WHERE status IN ('queued','testing')), "
            "(SELECT COUNT(*) FROM submissions WHERE status IN ('in_review','awaiting_approval')), "
            "(SELECT COUNT(*) FROM submissions WHERE status='merged'), "
            "(SELECT COUNT(*) FROM submissions WHERE status='rejected'), "
            "(SELECT COUNT(*) FROM messages), (SELECT COUNT(*) FROM tasks WHERE status='done'), "
            "SUM(turns), SUM(tokens_in), SUM(tokens_out), SUM(usd) FROM agents",
            time.time(),
        )  # fmt: skip

    def _quiet(self) -> bool:
        """Nothing is running or about to run, and no message is waiting for an agent that can act."""
        db = self.db
        if self.waiting or self.procs or self.mq.busy or self.mq.evaluating or protocols.pending(db):
            return False
        if any(fn(self) for fn in mods.busy.each(self.cfg.mods)):
            return False
        if db.val("SELECT COUNT(*) FROM submissions WHERE status IN ('queued','testing')"):
            return False
        able = {r["name"] for r in db.q("SELECT name FROM agents WHERE hold='' AND state!='exhausted'")}
        if self.retry & able:  # a failed turn is waiting out its back-off
            return False
        return not db.val(
            "SELECT COUNT(*) FROM inbox i JOIN agents a ON a.name=i.agent "
            "WHERE i.rank<3 AND a.hold='' AND a.state!='exhausted'"
        )

    def failure_paused_now(self) -> bool:
        """An agent is held because its turns kept failing (or the login expired), and still is."""
        return bool(
            self.failure_paused
            & {r["name"] for r in self.db.q("SELECT name FROM agents WHERE hold='paused'")}
        )

    def idle_seconds(self) -> float | None:
        """How long the swarm has had nothing to do, or None if it is busy or agents are still to
        join. Meant to be asked once a second, by the run's stop rule."""
        elapsed = (time.time() - float(self.db.meta("started_at"))) / 60
        if any(w.at_minute > elapsed for w in self.cfg.waves) or not self._quiet():
            self.quiet_since = None
            return None
        self.quiet_since = self.quiet_since or time.time()
        return time.time() - self.quiet_since

    def verified(self) -> bool:
        """The merged work as it stands now has been passed by a verifier."""
        last = self.db.one("SELECT sha, ok FROM verifications WHERE cmd='' ORDER BY id DESC LIMIT 1")
        return bool(last and last["ok"] and last["sha"] == self.mq.head)

    async def verify_run(self, me: str, command: str) -> tuple[int, str]:
        """Run a verifier's command on a fresh export of the integration commit and keep the result as
        evidence for that commit."""
        if me not in self.specs or not self.specs[me].can_verify:
            raise SwarmError("you are not a verifier in this run")
        if not command.strip():
            raise SwarmError("say which command to run")
        head, wait = self.mq.head, self.cfg.limits.test_timeout_minutes * 60 or None
        rc, out = await self.mq.run_on_export(head, command, wait, {})
        self.db.x(
            "INSERT INTO verifications(ts, agent, sha, ok, text, cmd, rc, out) VALUES(?,?,?,?,?,?,?,?)",
            time.time(), me, head, int(rc == 0), "", command, rc, out.strip()[-1500:],
        )  # fmt: skip
        return rc, out

    def verify(self, me: str, ok: bool, text: str) -> None:
        """A verifier's verdict on the merged work. It counts for the integration branch as it stands,
        so the verifier's own copy must contain that commit: it has to have had it to run it."""
        cfg, head, text = self.cfg, self.mq.head, text.strip()
        if me not in self.specs or not self.specs[me].can_verify:
            raise SwarmError("you are not a verifier in this run")
        if not text:
            raise SwarmError("say what you ran and what it showed")
        has = subprocess.run(
            ["git", "-C", cfg.run.repo, "merge-base", "--is-ancestor", head, cfg.branch(me)],
            capture_output=True, check=False,
        )  # fmt: skip
        if has.returncode:
            raise SwarmError(
                f"your copy does not have the latest merged work ({head[:10]}). "
                f"Run `git merge {cfg.integration_branch}`, check it, then verify."
            )
        if (
            ok
            and cfg.run.stop_when == "verified"
            and cfg.run.verify_evidence
            and not self.db.val("SELECT COUNT(*) FROM verifications WHERE sha=? AND cmd!='' AND rc=0", head)
        ):
            raise SwarmError(
                f'a pass needs evidence: run `swarm verify --run "<command>"` on {head[:10]} and have it exit 0.'
            )
        self.db.x(
            "INSERT INTO verifications(ts, agent, sha, ok, text) VALUES(?,?,?,?,?)",
            time.time(), me, head, int(ok), text[:4000],
        )  # fmt: skip
        if not ok:
            said = self.text("verify-failed", name=me, sha=head[:10], text=text)
            if said:
                board.post(self.db, "swarm", "general", said, kind="finding")
        self.emit("verified", agent=me, ok=ok, sha=head)

    async def _watch(self) -> None:
        cfg, db = self.cfg, self.db
        last_sample, last_saved = 0.0, time.time()
        while True:
            try:
                now = time.time()
                elapsed = (now - float(db.meta("started_at"))) / 60
                for i, w in enumerate(cfg.waves):
                    if elapsed >= w.at_minute and db.meta(f"wave:{i}") is None:
                        db.set_meta(f"wave:{i}", str(now))
                        self.scale(w.agent, w.add)
                if not self.finished and now - last_sample >= cfg.run.sample_seconds:
                    last_sample = now
                    self.sample()
                if not self.finished:
                    self.emit("tick")  # the swarm's own upkeep (upkeep.py), then the mods'
                    if cfg.run.checkpoint_minutes and now - last_saved >= cfg.run.checkpoint_minutes * 60:
                        last_saved = now
                        await asyncio.to_thread(self.checkpoint, "auto")
                reason = "" if self.finished else mods.stop_when.get(cfg.run.stop_when or "never")(self)
                if reason:
                    self.finished = True
                    await self.mq.evaluate(final=True)
                    self.sample()
                    db.set_meta("finished_at", str(time.time()))
                    db.set_meta("finish_reason", reason)
                    log.info("run finished: %s", reason)
                    self.emit("run_end", reason=reason)
                    if self.on_finish:
                        self.on_finish()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("watch loop")
            await asyncio.sleep(self.cfg.limits.poll_seconds)


# ---- when a run is finished ------------------------------------------------------------
# A stop rule is asked once a second while the run is live: fn(ctl) -> the reason it is finished, or "".

mods.stop_when("never")(lambda ctl: "")


@mods.stop_when("quiescent")
def _quiescent(ctl: Controller) -> str:
    idle = ctl.idle_seconds()
    return "quiescent" if idle is not None and idle >= ctl.cfg.run.quiet_seconds else ""


@mods.stop_when("tasks_done")
def _tasks_done(ctl: Controller) -> str:
    """Finished as soon as every task is done and nothing is running; else as for quiescent."""
    idle = ctl.idle_seconds()
    if idle is None:
        return ""
    total, left = (
        ctl.db.val("SELECT COUNT(*) FROM tasks"),
        ctl.db.val("SELECT COUNT(*) FROM tasks WHERE status!='done'"),
    )
    return "tasks_done" if total and not left else "quiescent" if idle >= ctl.cfg.run.quiet_seconds else ""


# Who may hire: fn(ctl, me) -> why this agent may not, or "". With vote=True the swarm decides first.
mods.hire("anyone")(lambda ctl, me: "")
mods.hire("vote", vote=True)(lambda ctl, me: "")
mods.hire("managers")(lambda ctl, me: "" if ctl.is_manager(me) else "only managers hire in this run")


@mods.hire("record")
def _hire_by_record(ctl: Controller, me: str) -> str:
    need, mine = ctl.cfg.org.hire_score, scores(ctl.db)[me]
    return "" if mine >= need else f"your record scores {mine:.2f}; hiring needs {need:.2f} (`swarm record`)"


# Who may retire whom: fn(ctl, me) -> the agents this one may retire. `whom` says it to the agents.
mods.fire("managers", whom="an agent below you")(lambda ctl, me: org.subtree(org.tree(ctl.db), me))


@mods.fire("record", whom="an agent below you whose record is poor")
def _fire_by_record(ctl: Controller, me: str) -> set[str]:
    by = scores(ctl.db)
    return {a for a in org.subtree(org.tree(ctl.db), me) if by[a] < ctl.cfg.org.fire_below}


mods.fire("vote", vote=True, whom="any agent, if the swarm votes for it")(
    lambda ctl, me: set(org.tree(ctl.db)) - {me}
)

# What a tripwire does besides recording the incident: fn(ctl, agent, rule, text).
mods.action("log")(lambda ctl, agent, rule, text: None)


@mods.action("pause")
def _pause(ctl: Controller, agent: str, rule: str, text: str) -> None:
    ctl.db.x(
        "UPDATE agents SET hold='paused', note=? WHERE name=? AND hold=''",
        f"paused by tripwire {rule}",
        agent,
    )


@mods.on("decided")
def _act(ctl: Controller, decision: dict) -> None:
    """Carry out a hire or a retirement that was put to a vote, if the swarm said yes."""
    todo = json.loads(ctl.db.meta(f"action:{decision['id']}", "null"))
    if not todo or decision["outcome"] != 1:
        return
    me = decision["opened_by"]
    try:
        if todo["do"] == "hire":
            ctl.hire(me, todo["template"], todo["count"], decided=True)
        else:
            ctl.fire(me, todo["agent"], todo["why"], decided=True)
    except SwarmError as e:
        board.tell(ctl.db, me, f"Decision #{decision['id']} said yes, but it could not be done: {e}")


@mods.stop_when("verified")
def _verified(ctl: Controller) -> str:
    """Finished when every task is done and a verifier has passed the merged work as it stands. A
    swarm that goes quiet before that is finished too, and the reason says it was not verified."""
    idle = ctl.idle_seconds()
    if idle is None:
        return ""
    total, left = (
        ctl.db.val("SELECT COUNT(*) FROM tasks"),
        ctl.db.val("SELECT COUNT(*) FROM tasks WHERE status!='done'"),
    )
    if total and not left and ctl.verified():
        return "verified"
    if ctl.failure_paused_now():  # waiting for the operator to sign in or fix the network, not done
        return ""
    return "unverified" if idle >= ctl.cfg.run.quiet_seconds else ""
