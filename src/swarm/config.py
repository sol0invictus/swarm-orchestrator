"""Load and validate a swarm.toml run definition, with dotted overrides for studies."""

import json
import re
import subprocess
import tomllib
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Any

from . import mods, pricing, prompts
from .family import Spawn
from .schema import ConfigError, checked, make, unknown
from .tuning import Learn

NAME = re.compile(r"^[a-z][a-z0-9-]*$")
RESERVED = {
    "human", "merge-bot", "swarm", "all", "none", "manager", "team", "reports", "owner", "task",
    "chaos", "succession", "auction", "config", "fork",
}  # fmt: skip


@dataclass
class Run:
    name: str = checked(pattern=NAME)
    repo: str = checked()
    base_branch: str = "main"
    goal: str = ""
    board: bool = True  # false = no message board (a no-communication baseline)
    # quiescent | tasks_done | verified (tasks done and a verifier passed the merged work) | never;
    # default: never for serve, quiescent for run
    stop_when: str = checked("", registry="stop_when")
    mods: list[str] = field(default_factory=list)  # Python files or modules that extend the swarm (mods.py)
    prompts: str = ""  # a file laid over the built-in instructions to agents, section by section (prompts.py)
    memory: str = checked("project", choices=("project", "run", "none"))  # project: in <project>/.swarm
    verify_evidence: bool = True  # stop_when = "verified": a pass needs a `swarm verify --run` that exited 0
    quiet_seconds: int = 20  # how long nothing must happen before a run counts as quiescent
    stagger_seconds: float = 0  # delay between agent starts, so later agents see earlier posts
    sample_seconds: int = checked(10, min=1)  # time-series sampling interval
    checkpoint_minutes: float = 5  # save a checkpoint this often, to fork the run from later; 0 = never
    keep_checkpoints: int = 0  # keep only this many automatic checkpoints, the newest; 0 = all of them
    tasks_file: str = ""  # JSONL of {title, body, lane, deps}, loaded once
    default_tripwires: bool = True
    host: str = "127.0.0.1"
    port: int = checked(8787, max=65535)


@dataclass
class Merge:
    test_command: str = ""  # gate: must exit 0 on the merged result
    require_approval: bool = False  # the operator approves each submission
    required_reviews: int = 0  # approvals needed from other agents before the queue takes it
    batch_size: int = checked(1, min=1)  # submissions per test run; one by one again on failure
    done_when_merged: bool = True  # no closing a task while its owner's commits for it wait (closing.py)
    preflight: str = ""  # quick command run on the merged result at submit (lint, say); failing refuses it
    rerun_failed: bool = False  # a failing test_command is run again, whole, once; passing then merges
    score_command: str = ""  # prints a number; a merge must not lower it
    min_score_delta: float = checked(0.0, min=None)  # required improvement over the current score
    judge: str = ""  # acceptance criteria in plain words; a model reads the change and accepts or rejects it
    judge_kind: str = checked("model", registry="judge")  # who reads the change against `judge`
    judge_harness: str = checked("claude", choices=("claude", "codex"))
    judge_model: str = ""
    judge_part_chars: int = checked(30000, min=1)  # a change longer than this is judged in parts
    judge_max_parts: int = checked(8, min=1)  # the most parts read; a longer change is refused
    checks: list[str] = checked([], registry="gate")  # further gate checks, by name, that mods provide
    # The gate steps in order, by name: tests, judge, score and the mods' checks. Empty = tests, then
    # `checks`, then judge, then score. A step whose setting is empty passes.
    steps: list[str] = checked([], registry="gate")
    # A folder of *.patch files, each a change that is known to be bad. One is sent to review as if
    # an agent had submitted it, after every `plant_every` real submissions, to measure the reviewers.
    plants: str = ""
    plant_every: int = checked(5, min=1)


@dataclass
class Eval:
    """A hidden evaluation of the integration branch. Agents are never told about it."""

    command: str = ""  # runs in a fresh export of the tree; prints a number or {"score": n} last
    every_merges: int = checked(1, min=1)
    timeout_minutes: float = 15  # 0 = no limit


@dataclass
class Org:
    """How the swarm is organised. Reporting lines come from `reports_to` on each [[agents]] entry;
    with none, the swarm is flat. These settings say what the reporting lines mean."""

    # whom a manager may assign: reports | subtree | anyone
    assign: str = checked("reports", registry="assign")
    # open: agents take tasks themselves; assigned: an agent with a manager only gets assigned work;
    # auction: agents bid the turns they expect to need, and the earliest expected finish wins
    claim: str = checked("open", registry="claim")
    auction_seconds: float = 120  # an auction closes this long after its first bid, or when all have bid
    # open | team (boss, reports, peers) | chain (boss, reports)
    comms: str = checked("open", registry="comms")
    # Let `swarm record` act (metrics.score, 0 to 1): auctions discount bids by it and break ties with it,
    # reviewers with the best record are asked first, and the hire and fire policies "record" use it
    use_records: bool = False
    hire_score: float = checked(0.5, max=1)  # hire = "record": the hirer's score must be at least this
    fire_below: float = checked(0.35, max=1)  # fire = "record": a manager may retire an agent below this
    review_by: str = checked("anyone", registry="review_by")  # anyone | manager | team | independent
    # A reviewer with more than this many submissions waiting is passed over for the next one (0: off)
    review_overflow: int = 0
    self_organize: bool = False  # agents may choose their own manager with `swarm report-to`
    # Who may add agents under themselves with `swarm hire`: "" nobody | anyone | managers | vote
    # (the hire happens if a group decision says yes) | a policy from a mod. true and false mean
    # anyone and nobody.
    hire: str = checked("", registry="hire")
    hire_cost_turns: int = 0  # turns each hire takes out of the hirer's own turn budget
    max_agents: int = 0  # the swarm's size cap when hiring is on
    # Who may retire an agent with `swarm fire`: "" nobody | managers (anyone below them) | vote |
    # a policy from a mod
    fire: str = checked("", registry="fire")
    # How many times in a run an agent that used up its budget with work in hand is replaced by a
    # new agent of its template, which inherits its tasks, notes, reports and branch. 0 = never.
    succession: int = 0


@dataclass
class Sandbox:
    """Where agent turns and the merge gate's commands run."""

    kind: str = checked("none", registry="sandbox")  # none (this machine) | docker | ssh (other machines)
    # Refuse, before they run, commands and file writes that leave an agent's worktree or move
    # branches that are not its own (guard.py). Claude Code agents only; a guardrail, not a sandbox.
    guard: bool = True
    guard_rules: list[str] = checked(["writes", "git", "data", "kills"], registry="guard")  # mods add more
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
    network: str = checked("open", choices=("open", "model", "none"))
    allow: list[str] = field(default_factory=list)  # network model: hosts, e.g. ["api.anthropic.com"]


@dataclass
class Decide:
    """Group decisions: `swarm propose` by agents, or [[decisions]] put to the swarm when the run starts."""

    rule: str = checked("majority", registry="decision_rule")  # majority | consensus | leader (most senior)
    rounds: int = checked(1, min=1, max=6)  # more than one: a debate, voters see the reasons and vote again
    voters: str = checked("all", registry="voters")  # voters on a proposal: all | team (boss, reports, peers)
    round_minutes: float = 10  # a round closes after this long, with the votes it has
    propose: bool = True  # agents may open decisions themselves


@dataclass
class Notify:
    policy: str = checked("mentions", registry="notify")  # mentions | lane | none (only system messages)
    batch_seconds: float = 0  # ordinary messages wake an agent after this long: a burst costs one turn
    escalate_minutes: float = 15  # a blocker unanswered this long goes to the asker's manager; 0 = never
    working_minutes: float = 60  # how long a `working` note counts as what its author is doing


@dataclass
class Session:
    fresh_every: int = 0  # start a new harness session every N turns (0 = keep one session)
    notes: bool = True  # give each agent a notes file that survives fresh sessions
    notes_chars: int = 4000  # how much of the notes file a fresh or successor agent is given; 0 = all
    recall: str = checked("semantic", registry="recall")  # semantic | bm25 | keyword | embeddings | a mod's
    embed_command: str = ""  # recall = "embeddings": a text per line on stdin, a JSON vector per line out
    recall_hits: int = 3  # what a task's agent is told the swarm already knows about it (0 = nothing)


@dataclass
class Chaos:
    kill_probability: float = checked(0.0, max=1)  # chance that a turn is killed part-way, to study recovery
    death_every_minutes: float = 0  # retire one agent picked at random this often, to study resilience
    seed: int = checked(0, min=None)


@dataclass
class Limits:
    """0 means no cap, except where a limit says otherwise."""

    max_turns: int = 20  # per agent
    max_tokens: int = 0  # per agent, input + output
    max_usd: float = 0  # per agent (only harnesses that report cost)
    max_usd_per_turn: float = 0  # passed to Claude Code as its own budget
    max_run_minutes: float = 0
    warn_minutes: float = 0  # this long before max_run_minutes, everyone is told to land what they have
    stall_minutes: float = 20  # an agent holding tasks with no turn for this long is reported; 0 = never
    overlap_warnings: bool = True  # tell two agents who change the same file, before the merge queue does
    overlap_seconds: float = 15  # how often agents' changes are compared
    overlap_ignore: list[str] = checked(["*.md", "*.lock", "package-lock.json"])  # files everyone edits
    poll_seconds: float = checked(1, above=0)  # how often the loops look for work (idle agents: twice this)
    max_run_usd: float = 0
    turn_timeout_minutes: float = 30
    test_timeout_minutes: float = 15  # also bounds `swarm submit` (preflight) and `swarm verify --run`
    max_parallel: int = checked(8, min=1)  # agents running a turn at the same time; at least 1
    max_starts_per_minute: int = 0  # throttle turn starts, for provider rate limits
    max_open_submissions: int = 2  # per agent, waiting for a result
    max_claimed_tasks: int = 0  # per agent, at one time; stops one agent from hoarding the task list
    max_post_chars: int = 1200
    max_pins: int = 8  # pinned messages per channel; 0 for no cap
    max_lessons: int = 60  # lessons agents stored with `swarm remember`; 0 for no cap
    # a project lesson that no run was shown in this many runs is dropped; 0 = keep all. Read at start.
    lesson_runs: int = checked(5, live=False)
    max_facts: int = 40  # agreed facts on the board; 0 for no cap
    max_repeats: int = 25  # a turn that makes the very same tool call this many times is stopped as a loop
    idle_nudges: int = 2  # 0 = none; "continue" prompts in a row with nothing new on the board
    # an agent's raw log (logs/<agent>.jsonl) is rotated past this many MB, keeping one older file; 0 = no cap
    max_log_mb: float = 50


@dataclass
class Price:
    """Dollars per million tokens of one model."""

    input: float = checked()
    output: float = checked()
    cached_input: float | None = None  # input read from a cache; the input price unless you say


@dataclass
class AgentSpec:
    name: str = checked(pattern=NAME)
    harness: str = checked(registry="harness")
    model: str = ""
    lane: str = checked("", pattern=NAME)
    prompt: str = ""
    reports_to: str = ""  # the template this one reports to; agents are spread evenly over its agents
    also_reports_to: list[str] = field(default_factory=list)  # templates of dotted-line managers
    count: int = 1  # 0 keeps the template for waves and scaling without starting any
    can_create_tasks: bool = False
    can_review: bool = True
    can_verify: bool = False  # may pass or fail the merged work with `swarm verify` (stop_when = "verified")
    notify: str = checked("", registry="notify")  # overrides [notify] policy for this agent
    # Claude Code only
    permission_mode: str = "acceptEdits"
    allowed_tools: list[str] = checked(["Bash", "Read", "Edit", "Write", "Glob", "Grep"])
    # Codex only
    sandbox: str = "workspace-write"
    extra_args: list[str] = field(default_factory=list)  # passed to the harness as is, e.g. --mcp-config
    # "command" harness only: shell command, prompt on stdin (for scripted tests)
    command: str = ""
    options: dict = field(default_factory=dict)  # settings for a harness that a mod provides


@dataclass
class Wave:
    at_minute: float = checked()
    agent: str = checked()  # template name
    add: int = checked(min=1)


@dataclass
class Tripwire:
    name: str = checked()
    pattern: str = checked()
    on: str = checked("tool", choices=("tool", "text", "any"))
    action: str = checked("log", registry="action")  # log | pause | an action from a mod


@dataclass
class Task:
    title: str = checked()
    body: str = ""
    lane: str = ""
    deps: list[int] = checked([], min=1)  # 1-based positions of earlier tasks that must be done first


@dataclass
class Decision:
    question: str = checked()
    options: list[str] = checked()
    rule: str = checked("", registry="decision_rule")  # "" = [decide] rule
    rounds: int = checked(0, max=6)  # 0 = [decide] rounds
    gate: bool = True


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
    "session": Session, "chaos": Chaos, "limits": Limits, "spawn": Spawn, "learn": Learn,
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
    spawn: Spawn
    learn: Learn
    templates: dict[str, AgentSpec]
    lanes: dict[str, str]
    tasks: list[dict]
    waves: list[Wave]
    tripwires: list[Tripwire]
    decisions: list[dict]  # put to the whole swarm when the run starts
    prices: dict[str, Price]  # by model, for harnesses that report no cost (pricing.py)
    mod: dict  # each mod's own settings, from [mod.<name>]
    base: Path  # where the config's relative paths start
    data_dir: Path
    project_dir: Path  # where what the project remembers across runs is kept
    effective: dict  # the raw config after overrides, recorded in the run manifest
    mods: tuple[str, ...] = ()  # set by prepare(), as are prompts: the run's mods, as mods.py keys them
    prompts: dict[str, str] = field(default_factory=dict)  # what agents are told, by section (prompts.py)
    prompts_sha: str = ""  # a short hash of those sections, recorded in the run's manifest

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


def read(path: str | Path, overrides: dict | None = None, data_dir: str | Path | None = None) -> Config:
    """The config in a file, checked, with nothing run and nothing written: for reading a run."""
    path = Path(path).resolve()
    try:
        raw = tomllib.loads(path.read_text())
    except OSError as e:
        raise ConfigError(f"cannot read {path}: {e.strerror}") from None
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"{path} is not valid TOML: {e}") from None
    apply_overrides(raw, overrides or {})
    return parse(raw, path.parent, data_dir)


def load(path: str | Path, overrides: dict | None = None, data_dir: str | Path | None = None) -> Config:
    """The config in a file, ready to run (see prepare)."""
    return prepare(read(path, overrides, data_dir))


def _tasks(raw: dict, run: Run, base: Path) -> list[dict]:
    """[[tasks]] then the lines of `tasks_file`, each checked; deps name earlier tasks only."""
    items = [(f"[[tasks]] #{i}", t) for i, t in enumerate(raw.get("tasks", []), 1)]
    if run.tasks_file:
        file = base / run.tasks_file
        try:
            lines = file.read_text().splitlines()
        except OSError as e:
            raise ConfigError(f"[run] tasks_file: cannot read {file}: {e.strerror}") from None
        for n, line in enumerate(lines, 1):
            if line.strip():
                try:
                    items.append((f"{run.tasks_file} line {n}", json.loads(line)))
                except ValueError as e:
                    raise ConfigError(f"{run.tasks_file} line {n} is not JSON: {e}") from None
    tasks = []
    for position, (where, item) in enumerate(items, 1):
        task = make(Task, item, where)
        for d in task.deps:
            if d >= position:
                raise ConfigError(f"{where} deps: {d} is not an earlier task; a task waits only for those")
        tasks.append(asdict(task))
    return tasks


def _lines(templates: dict[str, AgentSpec]) -> None:
    """Reporting lines, solid and dotted, name other templates and never go round in a loop."""

    def above(spec: AgentSpec) -> list[str]:
        return [b for b in [spec.reports_to, *spec.also_reports_to] if b]

    def climb(path: list[str]) -> None:
        for boss in above(templates[path[-1]]):
            if boss in path:
                raise ConfigError(
                    f"agent {path[0]}: reporting lines go round in a loop: {' -> '.join([*path, boss])}"
                )
            climb([*path, boss])

    for spec in templates.values():
        for key, bosses in (("reports_to", [spec.reports_to]), ("also_reports_to", spec.also_reports_to)):
            if wrong := [b for b in bosses if b and (b not in templates or b == spec.name)]:
                raise ConfigError(f"agent {spec.name} {key}: {wrong[0]!r} is not another agent template")
    for name in templates:
        climb([name])


def _names(cfg: Config, active: tuple[str, ...]) -> None:
    """Every named choice (a field with a `registry`) is one the swarm or the run's mods provide."""
    parts = [(f"[{name}]", getattr(cfg, name)) for name in SECTIONS]
    parts += [(f"agent {t.name}", t) for t in cfg.templates.values()]
    parts += [(f"tripwire {t.name}", t) for t in cfg.tripwires]
    parts += [(f"[[decisions]] {d['question']!r}", Decision(**d)) for d in cfg.decisions]
    for where, part in parts:
        for f in fields(part):
            if not (registry := f.metadata.get("registry")):
                continue
            value = getattr(part, f.name)
            names = getattr(mods, registry).names(active)
            empty = ", or empty for none" if f.default == "" else ""
            for name in value if isinstance(value, list) else [value]:
                if name and name not in names:
                    raise ConfigError(f"{where} {f.name} must be one of {', '.join(names)}{empty}, not {name!r}")  # fmt: skip


def parse(raw: dict, base: Path, data_dir: str | Path | None = None) -> Config:
    """A checked config from its parsed form (a file, or a run's manifest). Relative paths start at
    `base`. Pure: it runs no mod and writes nothing. Named choices are checked here when the config
    names no mods, else by prepare() once they are loaded."""
    for key in set(raw) - set(SECTIONS) - LISTS - {"lanes", "mod", "prices"}:
        raise unknown("the config", key, [*SECTIONS, *LISTS, "lanes", "mod", "prices"])
    for key in LISTS:
        if not isinstance(raw.get(key, []), list):
            raise ConfigError(f"{key} must be a list of tables, as [[{key}]]")
    if isinstance(raw.get("org", {}).get("hire"), bool):
        raw["org"]["hire"] = "anyone" if raw["org"]["hire"] else ""
    built = {name: make(cls, raw.get(name, {}), f"[{name}]") for name, cls in SECTIONS.items()}
    run, org, merge, session, sandbox = (built[k] for k in ("run", "org", "merge", "session", "sandbox"))
    for key, value in (("prompts", run.prompts), ("repo", run.repo)):
        if value:  # the manifest records resolved paths
            setattr(run, key, str((base / value).resolve()))
            raw.setdefault("run", {})[key] = getattr(run, key)
    if org.hire and org.max_agents <= 0:
        raise ConfigError("[org] hire needs max_agents, the cap on the swarm's size")
    if merge.plants:
        merge.plants = raw["merge"]["plants"] = str((base / merge.plants).resolve())
        if not list(Path(merge.plants).glob("*.patch")):
            raise ConfigError("[merge] plants must be a folder with *.patch files")
        if not merge.required_reviews:
            raise ConfigError("[merge] plants needs required_reviews: there is nobody to test")
    if session.recall == "embeddings" and not session.embed_command:
        raise ConfigError('[session] recall = "embeddings" needs embed_command')
    if sandbox.kind == "ssh" and not sandbox.hosts:
        raise ConfigError('[sandbox] kind = "ssh" needs hosts')

    templates: dict[str, AgentSpec] = {}
    for i, item in enumerate(raw.get("agents", []), 1):
        named = isinstance(item, dict) and isinstance(item.get("name"), str)
        spec = make(AgentSpec, item, f"agent {item['name']}" if named else f"[[agents]] #{i}")
        if spec.name in RESERVED or spec.name in templates:
            raise ConfigError(f"agent name {spec.name!r} is reserved or used twice")
        templates[spec.name] = spec
    _lines(templates)
    lanes = raw.get("lanes", {})
    if not isinstance(lanes, dict) or not all(NAME.match(k) and isinstance(v, str) for k, v in lanes.items()):
        raise ConfigError(f"[lanes] must give each lane name a string that describes it, not {lanes!r}")
    waves = [make(Wave, w, f"[[waves]] #{i}") for i, w in enumerate(raw.get("waves", []), 1)]
    for w in waves:
        if w.agent not in templates:
            raise ConfigError(f"[[waves]] refers to unknown agent template {w.agent!r}")
    tripwires = (DEFAULT_TRIPWIRES if run.default_tripwires else []) + [
        make(Tripwire, t, f"[[tripwires]] #{i}") for i, t in enumerate(raw.get("tripwires", []), 1)
    ]
    for t in tripwires:
        try:
            re.compile(t.pattern)
        except re.error as e:
            raise ConfigError(f"tripwire {t.name}: bad pattern: {e}") from None
    decisions = [asdict(make(Decision, d, f"[[decisions]] #{i}")) for i, d in enumerate(raw.get("decisions", []), 1)]  # fmt: skip
    for d in decisions:
        if len(d["options"]) < 2:
            raise ConfigError(f"[[decisions]] {d['question']!r} needs a list of 2 or more options")
    if run.stop_when == "verified" and not any(t.can_verify for t in templates.values()):
        raise ConfigError('[run] stop_when = "verified" needs an agent with can_verify = true')
    prices, mod = raw.get("prices", {}), raw.get("mod", {})
    for key, part in (("prices", prices), ("mod", mod)):
        if not isinstance(part, dict) or not all(isinstance(v, dict) for v in part.values()):
            raise ConfigError(f"[{key}] must hold one [{key}.<name>] table each")
    cfg = Config(
        **built, templates=templates, lanes=lanes, tasks=_tasks(raw, run, base), waves=waves, tripwires=tripwires,
        decisions=decisions, prices={m: make(Price, p, f"[prices.{m}]") for m, p in prices.items()}, mod=mod,
        base=base, data_dir=Path(data_dir).resolve() if data_dir else base / ".swarm" / run.name,
        project_dir=base / ".swarm", effective=raw,
    )  # fmt: skip
    if not cfg.initial_agents() and not waves:
        raise ConfigError("define at least one [[agents]] entry with count > 0")
    if not run.mods:
        _names(cfg, mods.activate([], base))
    return cfg


def _refuse(text: str, first: bool) -> None:
    raise ConfigError(text)


def prepare(cfg: Config) -> Config:
    """Make a parsed config ready to run: load its mods and check what needs them, and turn a missing
    or empty workspace into a fresh git repo. Only the commands that start or continue a run call it."""
    run = cfg.run
    try:
        cfg.mods = mods.activate(run.mods, cfg.base)
    except mods.ModError as e:
        raise ConfigError(f"[run] mods: {e}") from None
    if cfg.mods:
        cfg.effective.setdefault("run", {})["mods"] = list(cfg.mods)  # the manifest records resolved paths
    _names(cfg, cfg.mods)
    for spec in cfg.templates.values():
        if problem := getattr(mods.harness.get(spec.harness, cfg.mods), "check", lambda _: "")(spec):
            raise ConfigError(f"agent {spec.name}: {problem}")
    try:
        cfg.prompts, cfg.prompts_sha = prompts.load(run.prompts, mods.sections(cfg.mods))
    except prompts.PromptError as e:
        raise ConfigError(f"[run] prompts: {e}") from None
    from .sandbox import unavailable, unenforceable  # sandbox.py needs this module

    if why := unavailable(cfg.sandbox.kind) or unenforceable(cfg.sandbox, run):
        raise ConfigError(why)
    if problem := pricing.check(cfg, lambda h: getattr(mods.harness.get(h, cfg.mods), "reports_cost", True)):
        raise ConfigError(problem)
    for fn in mods.check.each(cfg.mods, _refuse):
        if problem := fn(cfg):
            raise ConfigError(str(problem))
    _new_workspace(Path(run.repo), run.base_branch)
    check = ["git", "-C", run.repo, "rev-parse", "--verify", "-q", f"{run.base_branch}^{{commit}}"]
    if subprocess.run(check, capture_output=True, check=False).returncode:
        raise ConfigError(
            f"[run] repo {run.repo} is not a git repo with branch {run.base_branch!r}. "
            "Point it at a git repo, or at a missing or empty folder to start a fresh workspace."
        )
    return cfg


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
