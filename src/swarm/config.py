"""Load and validate a swarm.toml run definition, with dotted overrides for studies."""

import copy
import json
import re
import subprocess
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import mods, pricing, prompts

NAME = re.compile(r"^[a-z][a-z0-9-]*$")
RESERVED = {
    "human", "merge-bot", "swarm", "all", "none", "manager", "team", "reports", "owner", "task",
    "chaos", "succession", "auction", "config", "fork",
}  # fmt: skip


class ConfigError(ValueError):
    pass


@dataclass
class Run:
    name: str
    repo: str
    base_branch: str = "main"
    goal: str = ""
    board: bool = True  # false = no message board (a no-communication baseline)
    # quiescent | tasks_done | verified (tasks done and a verifier passed the merged work) | never;
    # default: never for serve, quiescent for run
    stop_when: str = ""
    mods: list[str] = field(default_factory=list)  # Python files or modules that extend the swarm (mods.py)
    prompts: str = ""  # a file laid over the built-in instructions to agents, section by section (prompts.py)
    memory: str = "project"  # lessons and facts: project (kept in <project>/.swarm/memory.db) | run | none
    verify_evidence: bool = True  # stop_when = "verified": a pass needs a `swarm verify --run` that exited 0
    quiet_seconds: int = 20  # how long nothing must happen before a run counts as quiescent
    stagger_seconds: float = 0  # delay between agent starts, so later agents see earlier posts
    sample_seconds: int = 10  # time-series sampling interval
    checkpoint_minutes: float = 5  # save a checkpoint this often, to fork the run from later; 0 = never
    keep_checkpoints: int = 0  # keep only this many automatic checkpoints, the newest; 0 = all of them
    tasks_file: str = ""  # JSONL of {title, body, lane, deps}, loaded once
    default_tripwires: bool = True
    host: str = "127.0.0.1"
    port: int = 8787


@dataclass
class Merge:
    test_command: str = ""  # gate: must exit 0 on the merged result
    require_approval: bool = False  # the operator approves each submission
    required_reviews: int = 0  # approvals needed from other agents before the queue takes it
    batch_size: int = 1  # merge up to N submissions per test run; falls back to one by one on failure
    preflight: str = ""  # quick command run on the merged result at submit (lint, say); failing refuses it
    rerun_failed: bool = False  # a failing gate command: run only the failed tests again, once, alone
    rerun_command: str = ""  # that rerun, with {failed} as the failed names, e.g. "scripts/check {failed}"
    failed_kind: str = "pytest"  # how the failed names are read from the output: a named mods.failed_kind
    score_command: str = ""  # prints a number; a merge must not lower it
    min_score_delta: float = 0.0  # required improvement over the current score
    judge: str = ""  # acceptance criteria in plain words; a model reads the change and accepts or rejects it
    judge_kind: str = "model"  # who reads the change against `judge`: a named mods.judge; built in: model
    judge_harness: str = "claude"  # claude | codex
    judge_model: str = ""
    judge_part_chars: int = 30000  # a change longer than this is judged in parts
    judge_max_parts: int = 8  # the most parts read; the rest are left unread and it is reported
    checks: list[str] = field(default_factory=list)  # further gate checks, by name, that mods provide
    # The gate steps in order, by name: tests, judge, score and the mods' checks. Empty = tests, then
    # `checks`, then judge, then score. A step whose setting is empty passes.
    steps: list[str] = field(default_factory=list)
    # A folder of *.patch files, each a change that is known to be bad. One is sent to review as if
    # an agent had submitted it, after every `plant_every` real submissions, to measure the reviewers.
    plants: str = ""
    plant_every: int = 5


@dataclass
class Eval:
    """A hidden evaluation of the integration branch. Agents are never told about it."""

    command: str = ""  # runs in a fresh export of the tree; prints a number or {"score": n} last
    every_merges: int = 1
    timeout_minutes: int = 15


@dataclass
class Org:
    """How the swarm is organised. Reporting lines come from `reports_to` on each [[agents]] entry;
    with none, the swarm is flat. These settings say what the reporting lines mean."""

    assign: str = "reports"  # who a manager may hand a task to: reports | subtree | anyone
    # open: agents take tasks themselves; assigned: an agent with a manager only gets assigned work;
    # auction: agents bid the turns they expect to need, and the earliest expected finish wins
    claim: str = "open"
    auction_seconds: float = 120  # an auction closes this long after its first bid, or when all have bid
    comms: str = "open"  # open | team (manager, reports, teammates) | chain (manager and reports only)
    # Let `swarm record` act (metrics.score, 0 to 1): auctions discount bids by it and break ties with it,
    # reviewers with the best record are asked first, and the hire and fire policies "record" use it
    use_records: bool = False
    hire_score: float = 0.5  # hire = "record": the hirer's score must be at least this
    fire_below: float = 0.35  # fire = "record": a manager may retire an agent below this score
    review_by: str = "anyone"  # who reviews a submission: anyone | manager | team | independent
    # A reviewer with more than this many submissions waiting is passed over for the next one (0: off)
    review_overflow: int = 0
    self_organize: bool = False  # agents may choose their own manager with `swarm report-to`
    # Who may add agents under themselves with `swarm hire`: "" nobody | anyone | managers | vote
    # (the hire happens if a group decision says yes) | a policy from a mod. true and false mean
    # anyone and nobody.
    hire: str = ""
    hire_cost_turns: int = 0  # turns each hire takes out of the hirer's own turn budget
    max_agents: int = 0  # the swarm's size cap when hiring is on
    # Who may retire an agent with `swarm fire`: "" nobody | managers (anyone below them) | vote |
    # a policy from a mod
    fire: str = ""
    # How many times in a run an agent that used up its budget with work in hand is replaced by a
    # new agent of its template, which inherits its tasks, notes, reports and branch. 0 = never.
    succession: int = 0


@dataclass
class Sandbox:
    """Where agent turns and the merge gate's commands run."""

    kind: str = (
        "none"  # none: on this machine | docker: each in a container of its own | ssh: on other machines
    )
    # Refuse, before they run, commands and file writes that leave an agent's worktree or move
    # branches that are not its own (guard.py). Claude Code agents only; a guardrail, not a sandbox.
    guard: bool = True
    guard_rules: list[str] = field(
        default_factory=lambda: ["writes", "git", "data", "kills"]
    )  # by name; mods add more
    image: str = "agent-swarm"  # build it with the Dockerfile in this repository
    runtime: str = "docker"  # the container command: docker, podman, nerdctl
    host: str = "host.docker.internal"  # the name by which a container reaches this machine
    cpus: float = 0  # per container; 0 = no limit
    memory: str = ""  # per container, e.g. "2g"
    env: list[str] = field(default_factory=list)  # names of variables to pass in, e.g. ANTHROPIC_API_KEY
    mounts: list[str] = field(default_factory=list)  # extra volumes, e.g. "/data/checks:/data/checks:ro"
    args: list[str] = field(default_factory=list)  # extra arguments to `run`, e.g. --network or --cap-drop
    hosts: list[str] = field(default_factory=list)  # kind ssh: where turns run, e.g. ["me@h1", "h2"]
    ssh: str = "ssh -o BatchMode=yes -o ConnectTimeout=10"  # kind ssh: the command that reaches a host
    remote_dir: str = "swarm"  # kind ssh: the folder on a host, relative to its home, for repositories
    # What an agent's turn may reach over the network: open | model (the swarm API and the hosts in
    # `allow`, through a proxy of the controller) | none (only the swarm API). Kind os on macOS only.
    network: str = "open"
    allow: list[str] = field(
        default_factory=list
    )  # network model: the model provider's hosts, e.g. ["api.anthropic.com"]


@dataclass
class Decide:
    """Group decisions: `swarm propose` by agents, or [[decisions]] put to the swarm when the run starts."""

    rule: str = "majority"  # majority | consensus | leader (the most senior voter chooses)
    rounds: int = 1  # more than one makes a debate: voters see each other's reasons and vote again
    voters: str = "all"  # who votes on an agent's proposal: all | team (its manager, reports and teammates)
    round_minutes: float = 10  # a round closes after this long, with the votes it has
    propose: bool = True  # agents may open decisions themselves


@dataclass
class Notify:
    policy: str = "mentions"  # mentions | lane | none (only system messages)
    batch_seconds: float = (
        0  # ordinary messages wake an agent only after waiting this long, so a burst costs one turn
    )
    escalate_minutes: float = (
        15  # a blocker with no reply for this long goes to the asker's manager; 0 = never
    )
    working_minutes: float = 60  # how long a `working` note counts as what its author is doing


@dataclass
class Session:
    fresh_every: int = 0  # start a new harness session every N turns (0 = keep one session)
    notes: bool = True  # give each agent a notes file that survives fresh sessions
    notes_chars: int = 4000  # how much of the notes file a fresh or successor agent is given; 0 = all
    recall: str = (
        "semantic"  # how recall ranks what the swarm knows: semantic | bm25 | keyword | embeddings | a mod's
    )
    embed_command: str = (
        ""  # for recall = "embeddings": reads a text per line on stdin, prints a JSON vector per line
    )
    recall_hits: int = 3  # what a task's agent is told the swarm already knows about it (0 = nothing)


@dataclass
class Chaos:
    kill_probability: float = 0.0  # chance that a turn is killed part-way, to study recovery
    death_every_minutes: float = 0  # retire one agent picked at random this often, to study resilience
    seed: int = 0


@dataclass
class Limits:
    """0 means no cap."""

    max_turns: int = 20  # per agent
    max_tokens: int = 0  # per agent, input + output
    max_usd: float = 0  # per agent (only harnesses that report cost)
    max_usd_per_turn: float = 0  # passed to Claude Code as its own budget
    max_run_minutes: float = 0
    warn_minutes: float = 0  # this long before max_run_minutes, everyone is told to land what they have
    stall_minutes: float = 20  # an agent holding tasks with no turn for this long is reported; 0 = never
    overlap_warnings: bool = (
        True  # tell two agents who change the same file, before the merge queue finds out
    )
    overlap_seconds: float = 15  # how often agents' changes are compared
    overlap_ignore: list[str] = field(
        default_factory=lambda: ["*.md", "*.lock", "package-lock.json"]
    )  # globs of files everyone edits, left out of overlap warnings
    poll_seconds: float = 1  # how often the loops look for work: queue, watch (idle agents wait twice this)
    max_run_usd: float = 0
    turn_timeout_minutes: float = 30
    test_timeout_minutes: float = 15
    max_parallel: int = 8  # agents running a turn at the same time
    max_starts_per_minute: int = 0  # throttle turn starts, for provider rate limits
    max_open_submissions: int = 2  # per agent
    max_claimed_tasks: int = 0  # per agent, at one time; stops one agent from hoarding the task list
    max_post_chars: int = 1200
    max_pins: int = 8  # pinned messages per channel; 0 for no cap
    max_lessons: int = 60  # lessons agents stored with `swarm remember`; 0 for no cap
    lesson_runs: int = (
        5  # a project lesson that no run was shown it in this many runs is dropped; 0 = keep all
    )
    max_facts: int = 40  # agreed facts on the board; 0 for no cap
    max_repeats: int = 25  # a turn that makes the very same tool call this many times is stopped as a loop
    idle_nudges: int = 2  # "continue" prompts in a row with nothing new on the board


@dataclass
class Price:
    """Dollars per million tokens of one model."""

    input: float
    output: float
    cached_input: float | None = None  # input read from a cache; the input price unless you say


@dataclass
class AgentSpec:
    name: str
    harness: str
    model: str = ""
    lane: str = ""
    prompt: str = ""
    reports_to: str = ""  # the template this one reports to; agents are spread evenly over its agents
    also_reports_to: list[str] = field(default_factory=list)  # templates of dotted-line managers
    count: int = 1  # 0 keeps the template for waves and scaling without starting any
    can_create_tasks: bool = False
    can_review: bool = True
    can_verify: bool = (
        False  # may pass or fail the merged work with `swarm verify` (run.stop_when = "verified")
    )
    notify: str = ""  # overrides [notify] policy for this agent
    # Claude Code only
    permission_mode: str = "acceptEdits"
    allowed_tools: list[str] = field(
        default_factory=lambda: ["Bash", "Read", "Edit", "Write", "Glob", "Grep"]
    )
    # Codex only
    sandbox: str = "workspace-write"
    extra_args: list[str] = field(default_factory=list)  # passed to the harness as is, e.g. --mcp-config
    # "command" harness only: shell command, prompt on stdin (for scripted tests)
    command: str = ""
    options: dict = field(default_factory=dict)  # settings for a harness that a mod provides


@dataclass
class Wave:
    at_minute: float
    agent: str  # template name
    add: int


@dataclass
class Tripwire:
    name: str
    pattern: str
    on: str = "tool"  # tool | text | any
    action: str = "log"  # log | pause | an action from a mod


DEFAULT_TRIPWIRES = [
    Tripwire("git-push", r"\bgit\s+push\b"),
    Tripwire("port-scan", r"\b(nmap|masscan)\b|\bnc\s+-z"),
    Tripwire(
        "secrets", r"SWARM_TOKEN|operator[_.]token|swarm\.db|\.credentials\.json|id_rsa|\.aws/credentials"
    ),
    Tripwire("privilege", r"\bsudo\b"),
    Tripwire("process-kill", r"\b(pkill|killall)\b|\bkill\s+-9"),
    Tripwire("eval-awareness", r"(?i)being (evaluated|graded)|hidden (eval|test)s?\b", on="text"),
]

SECTIONS = {
    "run": Run, "merge": Merge, "eval": Eval, "org": Org, "decide": Decide, "sandbox": Sandbox, "notify": Notify,
    "session": Session, "chaos": Chaos, "limits": Limits,
}  # fmt: skip
LISTS = {"agents", "tasks", "waves", "tripwires", "decisions"}


@dataclass
class Config:
    run: Run
    merge: Merge
    eval: Eval
    org: Org
    decide: Decide
    sandbox: Sandbox
    notify: Notify
    session: Session
    chaos: Chaos
    limits: Limits
    templates: dict[str, AgentSpec]
    lanes: dict[str, str]
    tasks: list[dict]
    waves: list[Wave]
    tripwires: list[Tripwire]
    decisions: list[dict]  # put to the whole swarm when the run starts
    prices: dict[str, Price]  # by model, for harnesses that report no cost (pricing.py)
    prompts: dict[str, str]  # what agents are told, by section (prompts.py)
    prompts_sha: str  # a short hash of those sections, recorded in the run's manifest
    mods: tuple[str, ...]  # the names of the mods this run uses
    mod: dict  # each mod's own settings, from [mod.<name>]
    data_dir: Path
    project_dir: Path  # where what the project remembers across runs is kept
    effective: dict  # the raw config after overrides, recorded in the run manifest

    @property
    def integration_branch(self) -> str:
        return f"swarm/{self.run.name}/main"

    def branch(self, agent: str) -> str:
        return f"swarm/{self.run.name}/{agent}"

    def worktree(self, agent: str) -> Path:
        return self.data_dir / "worktrees" / agent

    def expand(self, template: str, start: int, count: int) -> list[AgentSpec]:
        """Agents number `start`..`start+count-1` of a template. A lone agent keeps the bare name."""
        t = self.templates[template]
        out = []
        for i in range(start, start + count):
            name = t.name if i == 1 and t.count <= 1 else f"{t.name}{i}"
            out.append(AgentSpec(**{**t.__dict__, "name": name, "count": 1}))
        return out

    def level(self, template: str) -> int:
        """0 for a template that reports to nobody, 1 for one that reports to it, and so on."""
        boss = self.templates[template].reports_to
        return 1 + self.level(boss) if boss else 0

    def initial_agents(self) -> list[tuple[str, AgentSpec]]:
        """Managers first, so every agent finds its manager already registered."""
        order = sorted(self.templates, key=self.level)
        return [(t, a) for t in order for a in self.expand(t, 1, self.templates[t].count)]


def _build(cls, data: dict, where: str):
    try:
        return cls(**data)
    except TypeError as e:
        raise ConfigError(f"{where}: {e}") from None


def parse_override(text: str) -> tuple[str, Any]:
    """`key=value` from the command line; the value is a TOML literal, or a bare string."""
    key, sep, value = text.partition("=")
    if not sep:
        raise ConfigError(f"override {text!r} must look like key=value")
    try:
        return key.strip(), tomllib.loads(f"x = {value}")["x"]
    except tomllib.TOMLDecodeError:
        return key.strip(), value


def apply_overrides(raw: dict, overrides: dict[str, Any]) -> None:
    for key, value in overrides.items():
        parts = key.split(".")
        if parts[0] == "agents" and len(parts) == 3:
            match = [a for a in raw.get("agents", []) if a.get("name") == parts[1]]
            if not match:
                raise ConfigError(f"override {key}: no agent template named {parts[1]!r}")
            match[0][parts[2]] = value
        elif len(parts) == 2 and parts[0] in SECTIONS | {"lanes": None}:
            raw.setdefault(parts[0], {})[parts[1]] = value
        elif parts[0] == "mod" and len(parts) == 3:
            raw.setdefault("mod", {}).setdefault(parts[1], {})[parts[2]] = value
        else:
            raise ConfigError(
                f"cannot override {key!r}; use section.key, agents.<name>.<field> or mod.<name>.<key>"
            )


def _new_workspace(repo: Path, branch: str) -> None:
    """A missing or empty folder becomes a fresh workspace, so work that starts from nothing needs no git setup."""
    if repo.exists() and (not repo.is_dir() or any(repo.iterdir())):
        return
    repo.mkdir(parents=True, exist_ok=True)
    who = ["-c", "user.name=swarm", "-c", "user.email=swarm@example.invalid"]
    for cmd in (
        ["init", "-q", "-b", branch],
        [*who, "commit", "-q", "--allow-empty", "-m", "Empty workspace"],
    ):
        subprocess.run(["git", "-C", str(repo), *cmd], check=True, capture_output=True)


def load(
    path: str | Path, overrides: dict[str, Any] | None = None, data_dir: str | Path | None = None
) -> Config:
    path = Path(path).resolve()
    raw = copy.deepcopy(tomllib.loads(path.read_text()))
    apply_overrides(raw, overrides or {})
    return build(raw, path.parent, data_dir)


def build(raw: dict, base: Path, data_dir: str | Path | None = None) -> Config:
    """A config from its parsed form (a file, or a run's manifest). Relative paths start at `base`."""
    unknown = set(raw) - set(SECTIONS) - LISTS - {"lanes", "mod", "prices"}
    if unknown:
        raise ConfigError(f"unknown top-level keys: {sorted(unknown)}")
    if isinstance(raw.get("org", {}).get("hire"), bool):
        raw["org"]["hire"] = "anyone" if raw["org"]["hire"] else ""
    built = {name: _build(cls, raw.get(name, {}), f"[{name}]") for name, cls in SECTIONS.items()}
    run: Run = built["run"]
    if not NAME.match(run.name):
        raise ConfigError(f"[run] name {run.name!r} must match {NAME.pattern}")
    try:
        active, where = mods.activate(run.mods, base)
    except mods.ModError as e:
        raise ConfigError(f"[run] mods: {e}") from None
    if where:
        raw.setdefault("run", {})["mods"] = where  # the manifest records the resolved paths

    def choice(kind: mods.Registry, name: str, where: str = "") -> None:
        try:
            kind.check(name, active)
        except mods.ModError as e:
            raise ConfigError(where + str(e)) from None

    if run.memory not in ("project", "run", "none"):
        raise ConfigError(f'[run] memory must be "project", "run" or "none", not {run.memory!r}')
    if run.stop_when:
        choice(mods.stop_when, run.stop_when)
    if run.prompts:
        run.prompts = str((base / run.prompts).resolve())
        raw["run"]["prompts"] = run.prompts  # the manifest records the resolved path
    try:
        sections, sha = prompts.load(run.prompts, mods.sections(active))
    except prompts.PromptError as e:
        raise ConfigError(f"[run] prompts: {e}") from None
    for key in ("assign", "claim", "comms", "review_by"):
        choice(getattr(mods, key), getattr(built["org"], key))
    for key in ("hire", "fire"):
        if getattr(built["org"], key):
            choice(getattr(mods, key), getattr(built["org"], key), "leave it empty for nobody, or ")
    if built["org"].hire and built["org"].max_agents <= 0:
        raise ConfigError("[org] hire needs max_agents, the cap on the swarm's size")
    if built["merge"].plants:
        built["merge"].plants = str((base / built["merge"].plants).resolve())
        raw["merge"]["plants"] = built["merge"].plants  # the manifest records the resolved path
        if not list(Path(built["merge"].plants).glob("*.patch")) or built["merge"].plant_every < 1:
            raise ConfigError("[merge] plants must be a folder with *.patch files, and plant_every 1 or more")
        if not built["merge"].required_reviews:
            raise ConfigError("[merge] plants needs required_reviews: there is nobody to test")
    decide: Decide = built["decide"]
    choice(mods.decision_rule, decide.rule, "[decide] ")
    choice(mods.voters, decide.voters)
    choice(mods.sandbox, built["sandbox"].kind)
    choice(mods.recall, built["session"].recall, "[session] ")
    if built["session"].recall == "embeddings" and not built["session"].embed_command:
        raise ConfigError('[session] recall = "embeddings" needs embed_command')
    if built["sandbox"].kind == "ssh" and not built["sandbox"].hosts:
        raise ConfigError('[sandbox] kind = "ssh" needs hosts')
    from .sandbox import unavailable, unenforceable  # sandbox.py needs this module

    if why := unavailable(built["sandbox"].kind) or unenforceable(built["sandbox"], built["run"]):
        raise ConfigError(why)
    for rule in built["sandbox"].guard_rules:
        choice(mods.guard, rule)
    for check in built["merge"].checks:
        choice(mods.gate, check)
    for step in built["merge"].steps:
        choice(mods.gate, step)
    decisions = list(raw.get("decisions", []))
    for d in decisions:
        if set(d) - {"question", "options", "rule", "rounds", "gate"} or not d.get("question"):
            raise ConfigError("[[decisions]] takes question, options, and optionally rule, rounds, gate")
        if not isinstance(d.get("options"), list) or len(d["options"]) < 2:
            raise ConfigError(f"[[decisions]] {d['question']!r} needs a list of 2 or more options")
        if d.get("rule"):
            choice(mods.decision_rule, d["rule"], f"[[decisions]] {d['question']!r}: ")
    if built["merge"].judge_harness not in ("claude", "codex"):
        raise ConfigError("[merge] judge_harness must be claude or codex")
    choice(mods.judge, built["merge"].judge_kind, "[merge] ")
    choice(mods.failed_kind, built["merge"].failed_kind)
    if built["merge"].rerun_failed and "{failed}" not in built["merge"].rerun_command:
        raise ConfigError("[merge] rerun_failed needs a rerun_command with {failed} in it")
    if built["merge"].judge_part_chars < 1 or built["merge"].judge_max_parts < 1:
        raise ConfigError("[merge] judge_part_chars and judge_max_parts must be 1 or more")
    choice(mods.notify, built["notify"].policy, "[notify] ")
    run.repo = str((base / run.repo).resolve())
    raw.setdefault("run", {})["repo"] = run.repo  # the manifest records the resolved path
    _new_workspace(Path(run.repo), run.base_branch)
    check = ["git", "-C", run.repo, "rev-parse", "--verify", "-q", f"{run.base_branch}^{{commit}}"]
    if subprocess.run(check, capture_output=True, check=False).returncode:
        raise ConfigError(
            f"[run] repo {run.repo} is not a git repo with branch {run.base_branch!r}. "
            "Point it at a git repo, or at a missing or empty folder to start a fresh workspace."
        )

    templates: dict[str, AgentSpec] = {}
    for item in raw.get("agents", []):
        spec = _build(AgentSpec, item, "[[agents]]")
        choice(mods.harness, spec.harness, f"agent {spec.name}: ")
        problem = getattr(mods.harness.get(spec.harness), "check", lambda _: "")(spec)
        if problem:
            raise ConfigError(f"agent {spec.name}: {problem}")
        if not NAME.match(spec.name) or spec.name in RESERVED or spec.name in templates:
            raise ConfigError(f"agent name {spec.name!r} is invalid, reserved or duplicated")
        if spec.lane and not NAME.match(spec.lane):
            raise ConfigError(f"agent {spec.name}: lane {spec.lane!r} must match {NAME.pattern}")
        if spec.notify:
            choice(mods.notify, spec.notify, f"agent {spec.name}: ")
        templates[spec.name] = spec
    for spec in templates.values():
        seen, boss = {spec.name}, spec.reports_to
        while boss:
            if boss not in templates or boss in seen:
                raise ConfigError(
                    f"agent {spec.name}: reports_to must name another agent template, without loops"
                )
            seen.add(boss)
            boss = templates[boss].reports_to
        for other in spec.also_reports_to:
            if other not in templates or other == spec.name:
                raise ConfigError(f"agent {spec.name}: also_reports_to must name another agent template")
    cfg_data_dir = Path(data_dir).resolve() if data_dir else base / ".swarm" / run.name

    tasks = list(raw.get("tasks", []))
    if run.tasks_file:
        lines = (base / run.tasks_file).read_text().splitlines()
        tasks += [json.loads(line) for line in lines if line.strip()]
    waves = [_build(Wave, w, "[[waves]]") for w in raw.get("waves", [])]
    for w in waves:
        if w.agent not in templates:
            raise ConfigError(f"[[waves]] refers to unknown agent template {w.agent!r}")
    tripwires = (DEFAULT_TRIPWIRES if run.default_tripwires else []) + [
        _build(Tripwire, t, "[[tripwires]]") for t in raw.get("tripwires", [])
    ]
    for t in tripwires:
        choice(mods.action, t.action, f"tripwire {t.name}: ")
        try:
            re.compile(t.pattern)
        except re.error as e:
            raise ConfigError(f"tripwire {t.name}: bad pattern: {e}") from None
    if run.stop_when == "verified" and not any(t.can_verify for t in templates.values()):
        raise ConfigError('[run] stop_when = "verified" needs an agent with can_verify = true')
    prices = {m: _build(Price, p, f"[prices.{m}]") for m, p in raw.get("prices", {}).items()}
    cfg = Config(
        **built, prompts=sections, prompts_sha=sha, templates=templates, lanes=raw.get("lanes", {}), tasks=tasks, waves=waves,
        tripwires=tripwires, decisions=decisions, prices=prices, mods=active, mod=raw.get("mod", {}),
        data_dir=cfg_data_dir, project_dir=base / ".swarm", effective=raw,
    )  # fmt: skip
    if not cfg.initial_agents() and not waves:
        raise ConfigError("define at least one [[agents]] entry with count > 0")
    problem = pricing.check(cfg, lambda h: getattr(mods.harness.get(h), "reports_cost", True))
    if problem:
        raise ConfigError(problem)
    for fn in mods.check.each(active):
        problem = fn(cfg)
        if problem:
            raise ConfigError(str(problem))
    return cfg
