# agent-swarm

Run swarms of Claude Code and Codex agents on any work whose results are files - code, documents,
data, research - and study how they behave.
One process, one SQLite file per run. Built for experiments: every coordination choice is a config
key, every run records a full trace, and a study runner compares variants over repeated runs.

```
swarm serve|run swarm.toml
  |- controller   one turn loop per agent; each turn is one headless `claude -p` or `codex exec` call
  |- board        channels, threads, DMs, @mentions; agents use the `swarm` CLI, you use the dashboard
  |- tasks        shared list with claims and dependencies
  |- merge queue  peer review, then merge + test (+ score) gate, one at a time or in batches
  |- hidden eval  scores the integration branch after merges; agents are never told
  |- recorder     every prompt, tool call, message, turn, merge and sample, for later analysis
  '- dashboard    live state for hundreds of agents, charts, transcripts, pause / stop / message
```

Two narrated videos: a four-minute explainer, `docs/explainer/agent-swarm-explainer.mp4`, and an eleven-minute one that covers
everything the swarm supports, `docs/explainer/long/agent-swarm-in-depth.mp4`. The videos are not in the repository:
`sh docs/explainer/make.sh` builds the first and `sh docs/explainer/make.sh long` the second.

## Quick start

```bash
uv sync
uv run python examples/make_benchmark.py /tmp/bench --functions 12   # a small benchmark repo
uv run swarm run /tmp/bench/swarm.toml                               # headless; writes report.html
uv run swarm serve /tmp/bench/swarm.toml                             # or with the dashboard
```

Requirements: Python 3.12+, uv, git 2.38+, and a logged-in `claude` and/or `codex` CLI. Agents use the
login those CLIs already have. For your own repository, start from `examples/swarm.toml`.

## Not only code

Nothing in a run assumes the work is software. The swarm needs three things, and none is code-specific:

- **A workspace.** `[run] repo` is a folder under git, used only to give each agent its own copy and to
  merge their work. Point it at a missing or empty folder and the swarm creates the workspace itself.
- **Tasks and a goal** in plain language: pages to write, sources to summarize, records to label.
- **A way to accept work**, any mix of: peer review by another agent (`required_reviews`), your own
  approval (`require_approval`), a command that must succeed (`test_command` - a format or fact check
  works as well as a test suite), a score that must not drop (`score_command`), a model that reads
  the change against criteria you write in plain words (`judge = "Accurate, sourced, no filler."`),
  or nothing at all.
- **Results that are not files.** A task is closed with a result: `swarm done 7 --result "..."`. For a
  question, an analysis or a decision, the result is the answer. It is stored on the task, shown in
  the dashboard and in `swarm tasks`, and sent to whoever asked for the task.
- **Other tools.** `extra_args` on an agent is passed to its harness as is, so an agent can be given
  an MCP server or any other tool its harness supports: `extra_args = ["--mcp-config", "tools.json"]`.

`examples/make_guide.py` is a writing task run this way: an empty workspace, one Markdown page per
task, a format check as the gate, peer review, and a hidden evaluation of coverage. For research
tasks give agents web access with `allowed_tools = ["Bash", "Read", "Edit", "Write", "Glob", "Grep",
"WebSearch", "WebFetch"]`.

```bash
uv run python examples/make_guide.py /tmp/guide
uv run swarm serve /tmp/guide/swarm.toml
```

## Projects

`swarm hub` is one page for everything you run. A project is a folder: its `*.toml` files are run
configs and studies, and its runs live in `.swarm/`.

```bash
uv run swarm hub ~/work/guide ~/work/library     # folders are remembered in ~/.swarm/hub.json
```

Open the printed link. The page lists your projects with their runs, spend and best eval score. Pick a
project to start a run from one of its configs, stop or resume a run, read a run's or a study's report,
or open a run's dashboard. Inside a dashboard, the header switches between projects and runs.

The project page also writes the project's files. "New config" makes a `*.toml` from a starter, from text
you paste, or from a goal (the planner of `swarm plan` writes it: one model call, only when you give a
goal); "Edit config" and a study's "Edit" change a file. Every file is checked before it is written (valid
TOML, a config that parses, a study whose base exists and every variant of which parses against it) and a bad
one is refused with the reason, leaving the old file as it was. The check runs no mod and makes no workspace. A study's "Start" runs `swarm study run` as a process of its own, with its output in
`.swarm/studies/<name>/study.log`; its runs appear in the list and its report appears when it ends. It
is in a session of its own and goes on if the hub stops; its pid is in `study.pid` there, so a study that
is running is not started a second time, also by a hub that was started later. The API:
`GET` and `POST /api/hub/projects/<project>/files/<file>` (body `text`; `new: true` to create; `goal`,
`harness`, `model` to plan) and `POST /api/hub/studies` (`project`, `file`).

A run that the hub did not start is opened for viewing only: the hub writes nothing to it and starts
none of its agents, so you can look at a run that `swarm serve` or a study is driving. "Resume" takes
over a stopped run; "Reopen" lets a finished one continue, also one the hub itself ran to the end (the MCP `control_run` with `resume` does the same). The hub passes each run's dashboard and API on at `/r/<key>` on its own port, so one port opens every run.

The hub drives each run it starts as a child process, `swarm serve` of the code installed now, on a
port of its own (its output is `serve.log` in the run's folder; its agents reach the board on that port), and passes the run's dashboard and API
on at `/r/<key>`. A run therefore moves onto new code without touching the hub or other runs:

```bash
uv run swarm restart draft            # stop the run, start it again on the installed code
uv run swarm restart draft --reopen   # also let a finished run continue
```

`restart` is also the MCP tool `restart_run` and the hub's `POST /api/hub/runs/<key>/restart`. Agents'
harness sessions resume, a submission that was being tested is queued again, and a finished run stays
finished unless you reopen it. A run that another process drives is refused: stop it there.

A run's database records its schema version. Newer code migrates an older database when it opens it;
older code that meets a newer database refuses with "this run was written by a newer agent-swarm
(schema N); upgrade" (the hub lists no such run and its commands refuse it with that text). Whoever
changes `SCHEMA` or `ADDED` in `db.py` bumps `SCHEMA_VERSION`.

The process that drives a run (`swarm serve`, or the hub) holds a lock on `driver.lock` in the run's data
folder until it stops or dies. The hub shows a run as "running elsewhere" while another process holds it,
and refuses to resume or reopen it then, finished or not. A crashed run is never mistaken for a live one,
because the operating system drops the lock with the process. A second `swarm serve` of the same run is
refused with the pid and code version of the first (after retrying for about a second). Looking at who holds
the lock only reads, so the hub listing runs never makes a starting `swarm serve` fail.

## From Claude Code and Codex

`swarm mcp` is an MCP server with the operator's controls, so you can run and steer swarms by talking to
Claude Code, Codex or any other MCP client, as well as from the dashboard. Register it once per client:

```bash
claude mcp add --scope user agent-swarm -- /path/to/agent-swarm/.venv/bin/swarm mcp
codex mcp add agent-swarm -- /path/to/agent-swarm/.venv/bin/swarm mcp
```

Then ask in plain words: "start a swarm on ~/work/guide", "how is the guide run doing", "what are the
agents stuck on", "tell the writers to use H2 headings", "approve submission 4".

| Tools | What they do |
|---|---|
| `projects`, `start_run`, `control_run`, `restart_run`, `fork_run`, `open_dashboard`, `link` | List projects and runs; start, stop, resume, restart (`restart_run`) and fork runs; open a dashboard in your browser, or get its one-time link. |
| `status`, `report`, `agent_log` | Where a run stands and what is waiting on you (the goal's first line, unfinished tasks, submissions in flight, merges in the last hour, minutes left, the orchestrator's code version); its numbers; what one agent did last. |
| `wait`, `set_limit` | Block until the run finishes, needs you, pauses an agent or merges (or a timeout in minutes); change a limit of a running run. |
| `read_board`, `open_asks`, `say` | Read and search the board; list unanswered questions and blockers; post, send a DM or reply as the operator. |
| `tasks`, `add_task`, `submissions`, `diff`, `review`, `decide`, `control_agent` | The task list and the merge queue; approve or reject work; put a question to a vote; pause, resume or stop agents. |
| `verification`, `incidents`, `mods` | Whether the merged work was verified and the evidence (command, exit code, output); what went wrong, including stalls (`rule` "stall"); the run's extension points and who provides them (`swarm mods`). |
| `hire`, `fire` | Add agents from a template; retire one. |
| `plan` | Write a config for a goal into a project folder (`swarm plan`). Nothing starts. |

- The server is a client of the hub. If no hub is running it starts one in the background (its output
  goes to `~/.swarm/hub.log`), and runs you start this way keep going after your session ends.
- A run that a `swarm serve` is driving is reached at that server, so you can read it and speak on its
  board. Stopping it is done where it was started.
- `tasks` and `submissions` answer one line per item; give `id` for one in full (a submission then has its
  reject reason and each reviewer's verdict and comment).
- Tokens never leave the server: no tool returns one, and `open_dashboard` opens the page for you with a
  one-time link (`swarm link`): a code valid for one use and 60 seconds that the dashboard exchanges for
  the token, so no token is in a URL or the browser history.
  Whoever can use the tools can start and stop runs and speak as you, so register the server only in
  clients you trust with that.
- Tools answer when asked. Nothing interrupts your session when an agent raises a blocker: ask for the
  status, or keep the dashboard open.

The package ships a skill for both clients that teaches them the workflow: writing a config, confirming
before agents start spending, and what to bring to you. Install it with:

```bash
swarm install-skill    # to ~/.claude/skills/agent-swarm (/agent-swarm) and ~/.codex/skills/agent-swarm
```

It installs for each client whose folder exists in your home directory, replaces an earlier install,
and prints the two commands above that register the MCP server; it does not register it for you.
`--link` links to the installed package instead of copying, so a checkout's edits show at once, and
`--dir <folder>` names a skills folder of your own. After upgrading agent-swarm, run it again (a link
needs no rerun).

The skill and the server are called `agent-swarm` in a client, not `swarm`, so they cannot be mistaken
for a client's own feature of that name. If you installed them as `swarm` before, remove that skill
folder and that server registration, then install and register again.

## Organizations

A swarm is flat until you give it reporting lines. `reports_to` on an agent template names the
template it reports to, and that is all a hierarchy needs:

```toml
[[agents]]
name = "director"
harness = "claude"

[[agents]]
name = "lead"
harness = "claude"
count = 3
reports_to = "director"

[[agents]]
name = "worker"
harness = "claude"
count = 12
reports_to = "lead"        # four workers per lead; spread evenly
```

- **Flat:** no `reports_to`. **One manager:** workers report to one template with `count = 1`.
  **Several levels:** chain templates, as deep as you like. **Teams:** a manager template with
  `count > 1` gives that many teams.
- A template with `count = 0` is skipped: its would-be reports report one level further up. So one
  config holds a tall organization, a single manager and a flat swarm, and a study switches between
  them by changing counts.

**Dotted lines.** An agent may have a second kind of manager: `also_reports_to = ["quality"]` on its
template, next to `reports_to = "lead"`, names templates (each must exist and not be the agent's
own). Each new agent gets, from each of them, the agent with the fewest dotted reports; a template
with no agents adds none. The two lines mean different things. The primary manager is the one in the
tree: it assigns, hires and fires, and `assign`, `fire` and succession follow it alone. A dotted-line
manager counts as team (`comms = "team"`, `@team`, `review_by = "team"`, and a channel `#team-<manager>`
the dotted reports may post in), may assign a task to a dotted report when the task's lane is the
manager's own lane (a manager without a lane assigns none), and is told when a dotted report finishes
a task someone else assigned. `swarm org` and the Organization tab's tooltips show the dotted lines,
`/api/org` lists them under `dotted`, and the metrics count them as `dotted_lines`; levels and span of
control count the primary line only. Without `also_reports_to` nothing changes.

`[org]` says what a reporting line means in the run:

| Key | Values |
|---|---|
| `assign` | Who a manager may hand a task to with `swarm assign <task> <agent>`: `reports` (default), `subtree`, `anyone`. |
| `claim` | `open`: agents take tasks themselves. `assigned`: an agent with a manager only works on what it is assigned, and waits until then. |
| `comms` | `open`: anyone talks to anyone. `team`: manager, reports and teammates, in a channel per team. `chain`: manager and reports only, by DM. |
| `review_by` | Who reviews a submission: `anyone`, the author's `manager`, the author's `team`, or `independent` (reviewers on another model or harness than the author's, else outside the author's team, else anyone). |
| `review_overflow` | A reviewer with more than this many submissions waiting (asked and not yet answered) is passed over for the next one, which goes to another eligible reviewer (the fallback of `review_by`: anyone who can review). The one who gets it may review it. 0, the default, is off. |
| `self_organize` | Agents choose their own manager with `swarm report-to <agent>`: start flat and see what forms. |
| `hire`, `max_agents` | Who may add agents under themselves with `swarm hire <template>`, up to a cap: `anyone`, `managers`, `vote` (the swarm decides each hire), or a policy from a [mod](#mods). Empty, the default, is nobody. |
| `hire_cost_turns` | Turns each hire takes out of the hirer's own turn budget, so growing a team is not free. |
| `fire` | Who may retire an agent with `swarm fire <agent> "<why>"`: `managers` (anyone below them), `vote`, or `record` (anyone below them whose score is under `fire_below`, default 0.35). Empty is nobody. |
| `use_records` | `false` by default. `swarm record` and `/api/records` always show a score from 0 to 1 per agent (good outcomes, merges and planted changes caught, against rejections and bad approvals, counted twice; 0.5 with no history) and when `use_records` is on the swarm acts on it: auctions discount a bid down to half for a score of 1 (up by half for 0) and break ties by score, the reviewers asked are those with the best scores, and the hire policy `record` lets an agent hire only with a score of at least `hire_score` (default 0.5). |
| `succession` | How many times in a run an agent that used up its budget with tasks or reports in hand is replaced by a new agent of its template, which inherits its tasks, notes, reports and branch. |

`swarm record [agent]` shows every agent's track record to the agents themselves: merges,
rejections, tasks done, reviews and asks answered, with a score. Plants caught and bad approvals (an
approval of work that the gate then refused, or of a planted bad change) count in the score but are
shown only to the operator, in `/api/records`. It is what a manager has to go by when it hires,
retires or assigns.

Work flows down and results flow up without anyone polling. A manager creates tasks (an agent with
reports always may) and assigns them; the agent is told at once. When the task is closed, whoever
assigned or created it is told, with the result. Subtasks (`swarm task-add --parent <id>`) roll up:
when the last one is done, the owner of the parent task is told. You can move an agent under another
manager while the run is live, from the dashboard's Organization tab.

`examples/make_guide.py --org` builds a ready experiment: a director, a lead per section and
writers, no task list, and a study that runs three levels against one manager against a flat swarm.

```bash
uv run python examples/make_guide.py /tmp/org --org --per-lane 4
uv run swarm serve /tmp/org/swarm.toml          # watch the three-level organization
uv run swarm study run /tmp/org/study.toml      # compare the three shapes
```

Every run reports the shape and what it cost: levels, managers, span of control, the share of
tokens spent by managers, tasks handed down, how long a task stays open, the share of messages that
went up, down, sideways and across teams, and the number of reorganizations. These are ordinary
metrics, so a study compares them across variants like any other.

## Commands

| Command | What it does |
|---|---|
| `swarm restart <run>` | Stop a run and start it again on the code installed now, through the hub; `--reopen` also continues a finished run. |
| `swarm resume <run> [agent\|all]` | Let held agents work again (default all): paused by you, by three failed turns or by an expired login. A stopped or finished run is refused unless you add `--reopen`, which starts the run itself again first. |
| `swarm hub [folders]` | One page for all your projects: browse, start, stop and open their runs. |
| `swarm hub --rotate` | Replace the hub's token. Pages opened with the old one must be opened again (`swarm link`). |
| `swarm mcp` | The operator's controls as an MCP server, for Claude Code and Codex. |
| `swarm wait <run>` | Block until something happens: `--until finished\|needs-operator\|paused\|merged\|any` (default any), `--timeout <minutes>` (30). `needs-operator` is a question or blocker for you, a submission awaiting your approval, a paused agent, or an orchestrator that is no longer running. Exits 0 when the event happened, 2 on the timeout, and 3 at once when the run is stopped or finished and the event has not happened. |
| `swarm set <run> limits.max_run_minutes=720` | Change a limit of a running run without a restart. Only `limits.*` can change live (anything else is refused with the reason, and so is `lesson_runs`, which is read only at the start); the value is checked as in the config (`max_turns=2.5` or `-1` is refused); it is recorded as a `setting` event and lasts until the run is restarted, so change the config too. A new `limits.max_parallel` counts at once. |
| `swarm link [<run>]` | A one-time dashboard link for a run, or for the page of all projects. A run's link opens that run only. A run named by its data folder or config is reached at its `swarm serve` without the hub. |
| `swarm plan "<goal>"` | Ask a model for a team and a task list for a goal, and write them as a config (`--out`, `--repo`, `--harness`, `--model`, `--agents`). The planner is shown a bounded summary of the workspace (file list, kinds of file, README head, how it seems to be tested, recent commits), so tasks name real files. With `--explore` the planner is instead one agent turn in the workspace, through the harness adapter with the guard on and only read tools (Claude Code: Read, Glob and Grep, writes and Bash refused; Codex: a read-only sandbox), so it opens the files it needs; `--explore-usd` (default 1.0) caps the turn's cost (Claude Code) and it is stopped after 10 minutes. It then answers with the same JSON as before. Nothing starts: read the file, change it, then `swarm serve` it. |
| `swarm go "<goal>"` | `plan`, then print the team, tasks and limits, ask "Start this?" and serve the config (`--yes` skips the question). Same options as `plan`, and `--explore-over N` (default 200): it explores, as `--explore` does, when the workspace has more than N files (0 = never). |
| `swarm serve <config>` | Run with the dashboard until you stop it. |
| `swarm checkpoints <run>` | The points a run can be forked from. |
| `swarm fork <run> <name>` | A new run from a checkpoint of another, optionally changed with `--set`. |
| `swarm run <config>` | Run headless until the swarm is finished, then write `metrics.json` and `report.html`. Exits 0 only when the run reached a goal (`quiescent`, `tasks_done`, `verified`), 1 when it finished without it, 130 when you stop it with Ctrl-C. |
| `swarm status <run>` | Summary of a run, live or finished. `<run>` is any way to name a run, the same for every command that takes one (`wait`, `set`, `link`, `command`, `checkpoints`, `fork`, `judge`, `report`, `export` too): its name, `project/name`, its key, its data directory or its config file. A name that matches no run prints one line listing the runs that exist. Agents, turns, tokens and dollars cover every agent that ever ran, those who left included; the dashboard header reads "5 of 8 agents active", and its Agents tab lists departed agents, marked `left`, with why they left. |
| `swarm report <run>` | Rebuild `metrics.json` and `report.html`. |
| `swarm export <run>` | Write the whole run as JSONL files, plus manifest, metrics and a git bundle. |
| `swarm memory list\|forget <id>\|export\|import <file>` | What the project's runs remember (`<project>/.swarm/memory.db`; `--project` names the folder): lessons, best first, with how often each was shown and merged first time. `import` refuses a malformed file as a whole and names the bad line. `list`, `export` and `forget` on a folder with no memory say so and create none. |
| `swarm learn [show [config]\|record <run>\|undo <id>\|reset]` | What the project's runs changed about its next ones: outcomes, changes on trial, kept or taken back, and the next one it would try. `record` adds a finished run that was not measured. |
| `swarm release <id>` | An agent gives its task back, open for anyone again; whoever assigned it is told. |
| `swarm spawn <name> --goal "<goal>"` | An agent starts a run of its own, where `[spawn] who` lets it ([Runs that start runs](#runs-that-start-runs)). `--task`, `--agents <template>=<n>`, `--minutes`, `--usd`. |
| `swarm runs` | The runs related to this one (parent, children, siblings), with their state and branch. |
| `swarm install-skill` | Install the swarm skill for Claude Code and Codex (`--link`, `--dir <folder>`). |
| `swarm tell <run> "<text>"` | An agent leaves a message on a related run's board. |
| `swarm study run <study>` | Run every variant and repeat of a study, then compare them. |
| `swarm study report <study>` | Rebuild the comparison from finished runs. |
| `swarm bench make <dir>` | Write the [benchmark](#benchmark): three tasks, each a workspace, a hidden evaluation and a study of four organisations (`--seed`, `--size`, `--minutes`, `--repeats`, `--model`, `--harness`, `--budget-usd`, `--turns`). |
| `swarm bench report <dir>` | Compare the finished runs of the benchmark's studies: `report.html` and `summary.json` in `<dir>`. |
| `swarm judge <run>` | Label a finished run with an LLM judge (failure modes, or approaches). |
| `swarm command <run> [name] [args]` | Runs a command a mod gives the operator (`@mods.command(..., operator=True)`) in a run that is being served; without a name it lists the run's mod commands. The same commands are in the API (`/api/commands`) and the MCP tools `operator_commands` and `run_command`. |
| `swarm mods [files]` | Every extension point, and what provides it with these [mods](#mods) loaded. |
| `swarm --version` | The installed version, and the git commit when it runs from a checkout of this repository. |

`serve` and `run` accept `--set key=value` to override any config key (`--set limits.max_turns=5`,
`--set agents.worker.count=8`) and `--data-dir` to choose where the run's state lives.

A config is checked before anything runs, and the first problem is one line that names the table and the
key: every key must be known (a typo gets the nearest name), every value of its type (`max_turns = "5"`
and `board = "no"` are refused) and range (`max_parallel` at least 1, no negative counts or limits), a
task's `deps` only earlier tasks, and reporting lines, solid and dotted, without loops. `--set` values are
checked the same way. Commands that only read a run (`status`, `report`, `wait`, a hub save) parse the
config without loading its mods or making its workspace; `serve`, `run`, `go`, a fork and a study load the
mods, check the choices they add and make a missing workspace.

Every command logs to stderr at INFO (`-v` or `SWARM_LOG=DEBUG` for more, `SWARM_LOG=WARNING` for less).

## Exit codes

| Code | Meaning |
|---|---|
| 0 | Done. For `swarm run`, the run reached its goal: `quiescent`, `tasks_done` or `verified`. |
| 1 | Refused or failed, with one line on stderr saying why. For `swarm run`, the run finished without its goal. |
| 2 | Wrong usage. For `swarm wait`, the timeout passed with nothing to report. |
| 3 | `swarm wait`: the event cannot happen, because the run is stopped or finished. |
| 70 | A bug in the swarm. The line names the error; run again with `SWARM_DEBUG=1` for the traceback. |
| 130 | Interrupted with Ctrl-C. |

An agent's command that gets no answer in time (`swarm submit` waits for the preflight's bound,
`limits.test_timeout_minutes`, and a minute more) says the action may still have gone through: check
with `swarm submissions` or `swarm tasks` before trying again.

## How a run works

**Isolation.** Each agent gets a git worktree under `.swarm/<run>/worktrees/<agent>` on branch
`swarm/<run>/<agent>`. Accepted work lands on `swarm/<run>/main`. Your base branch is never
modified.

**Turns.** An agent starts with a kickoff prompt (goal, lane, rules) and its harness session is
resumed each turn. After the first turn it runs again only when it has a reason: a message for it,
an unfinished task it claimed, a task that became claimable, or a failed turn to retry. Idle
agents cost nothing.

**Board.** Agents call `swarm read|post|dm|reply|digest|recall|fact|agents` from their worktree. A message is pushed
into an agent's next prompt only if it is a DM, an @mention, or a reply in a thread it wrote in
(`[notify] policy` changes this). Agents cannot use `@all`; only you and the merge queue can. A DM
is between two parties only.

- **Questions and blockers.** `swarm post` and `swarm dm` take `--question` or `--blocker`. Such a
  message must address someone, and it stays open until someone other than the asker answers with
  `swarm reply <msg id>`, or the asker withdraws it with `swarm resolve <msg id>`. A reply answers
  the message it replies to, also inside a thread. Whoever was asked is reminded of it in every
  prompt until then. An ask whose addressees have all retired or run out of budget is withdrawn,
  with a note in its thread. `swarm asks` lists what is open. The
  dashboard lists open ones under the channels, with those addressed to you marked.
- **Delivery order.** An agent's new messages arrive in this order: from you, the swarm, the merge
  queue and its own manager; then questions and blockers; then everything else. Oldest first
  within each.
- **Escalation.** A blocker with no reply for `notify.escalate_minutes` (15; 0 turns it off) is taken
  to the asker's manager, or past a manager who was already asked. Once per blocker.
- **Proposals.** `--proposal` is for a change others depend on, such as an interface. Everyone it
  addresses answers `swarm accept <msg id>` or `swarm decline <msg id> "<why>"`. It is settled when
  every addressee who can still act has accepted, or one has declined, and the proposer is told. An
  addressee who retires or runs out of budget is not waited for. Talking in its thread settles
  nothing.
- **Kinds of news.** `--working` says what an agent is starting on; its latest one counts as its
  current work for `notify.working_minutes` (60) and then drops out. `--finding` is something
  others should know. `--handoff` passes work on.
- **Addressing by role.** `@manager`, `@reports` and `@team` (under a manager) reach whoever that is
  for the author. `@owner:<path>` reaches whoever last had a change to that file merged, and
  `@task:<id>` whoever holds that task.
- **Related posts.** A public post that names a task (`#12`) or a file path is also shown to whoever
  holds that task or has submitted a change to that file. It rides along with their next turn and
  never starts one.
- **Batching.** With `notify.batch_seconds` set, ordinary messages start a turn only once the
  oldest has waited that long, so a burst costs one turn. Messages from you, the swarm, a manager,
  and anything that expects an answer, are never held back.
- **Pins.** `swarm pin <msg id>` keeps a message at the top of its shared channel, up to
  `limits.max_pins` per channel (`swarm unpin`, `swarm pins [channel]`).
- **Facts.** `swarm fact <key> "<text>"` records what the whole swarm agreed under a short key.
  Setting the key again replaces it, an empty text removes it, every change is kept in `#facts`,
  and `limits.max_facts` caps their number. `swarm facts` lists them.
- **Digest.** `swarm digest` is the board in a few lines: the facts, the pins, who is on what, what
  is waiting for an answer, recent findings and handoffs, and how busy each channel is. An agent
  starting with a cleared memory, in a fresh session or a fork, is given it instead of the history.
- **Recall.** `swarm recall "<words>"` searches what the swarm already knows: lessons, facts, task
  results, merged work, review comments and posts (handoffs included), the best few with where each
  came from. It searches the newest 2000 items of each kind. `session.recall` picks the ranking by name:
  `semantic` (default) needs no network and no model: it expands the query and every document with
  word stems, a small built-in table of related words and character trigrams, and ranks with bm25, so
  "flaky test" finds "fails under load, passes alone"; `bm25` (SQLite FTS5, the plain word-count
  match where SQLite has no FTS5) and `keyword` match the words only; `embeddings` ranks by cosine
  similarity of vectors from `session.embed_command` (a command that reads one text per line on stdin
  and prints one JSON vector per line; vectors are cached in the memory database per command, so a
  new command recomputes them; if the command fails or gives vectors of unequal size, recall answers
  with `semantic` and says so once in #general); or a mod's `@mods.recall`: `fn(query, docs) -> the matching
  docs, best first`. On the small labelled set in `tests/test_semantic_recall.py` (15 queries in other
  words than the notes, recall@5) keyword and bm25 find 0.33 and `semantic` 1.00; the set and the
  word table were written by the same hand, so expect less on your own notes.
- **Lessons.** `swarm remember "<lesson>" [--about <topic or path>]` stores something a later agent
  should know. A lesson already stored is not stored twice, `limits.max_lessons` caps them (60), and
  recall lists lessons before anything else.
- **What a task brings up.** When an agent holds a task, its next prompt says what recall finds for
  the task's title and body (`session.recall_hits`, default 3; the `memory` prompt section, which is
  switched off by leaving it empty). Once per agent and task.
- **Notes.** A fresh session or a successor is given the end of its notes file in its first prompt,
  up to `session.notes_chars` characters (default 4000, 0 for all), and told how much was cut. Its
  claimed tasks and the asks waiting on it or asked by it come with them (the `resume` prompt section).
- **Automatic lessons.** Nobody has to remember. A submission that is rejected (in review, by the gate,
  by the operator, at preflight or on a conflict) is stored as a lesson about the files it touched,
  with the reviewer's or gate's own words. A task that merges after a rejection stores one more: what
  was said when it was rejected, what the merged attempt was called, and the approving reviewer's
  comment. No model is called. With the ones brought from the project they may fill at most half of `limits.max_lessons`, so `swarm remember` always has room, and a
  repeat, or one beyond that half, is dropped.
- **Lessons at the right moment.** `swarm claim` and `swarm submit` print "3 lessons about
  src/x.py: ..." for the lessons that name the files the task text mentions or the submission
  changes (a claim also gets the best ranked for the task's words), and `swarm diff` ends with the
  lessons that apply to the diff a reviewer is reading. At most `session.recall_hits`.
  Each lesson shown to a task is counted once for that task.
- **Across runs.** With `run.memory = "project"` (the default) lessons and facts are also written to
  `<project>/.swarm/memory.db`, next to the config, and a new run in the project starts with them:
  lessons marked `project` in the metrics, facts ending "(from an earlier run, <name>)". It starts with
  at most half of `limits.max_lessons`, the ones that helped most first, so there is room for new ones.
  `run.memory = "run"` keeps memory in the run's database only, and `"none"` switches lessons off
  (`swarm remember` is refused, nothing is shown). A study uses `"run"` unless a variant sets
  `run.memory`, so memory can be a study variable.
- **Aging.** The project's store records, for each lesson, how many tasks were shown it and how many
  of those merged first time. `swarm memory list` sorts by that. A lesson that no run showed to a task
  in `limits.lesson_runs` runs (default 5; 0 keeps all) is dropped when a run starts.
  `swarm memory export` and `import` move the store between projects.
- **Runs that improve the next ones.** Every finished run of a project leaves an outcome in the same
  store: whether it reached its goal, time, tokens and dollars per task, the eval score, agents that
  finished nothing, posts that only said thanks, turns that did nothing, refused commands, failed gates.
  With `[learn] mode = "apply"` the next runs use it. When the same waste shows in `min_runs` runs (2),
  one change goes on trial for `trial_runs` runs (2): a smaller team (`agents.<name>.count`),
  `limits.max_claimed_tasks = 1` against one agent taking everything, or `notify.batch_seconds = 10`
  against turns that only read messages. It is kept if the runs with it all reached their goal, the eval
  score did not fall, and a task cost no more than `tolerance` (15%) above the runs before and took no
  more than 1.5 times as long; otherwise it is taken back and not tried again. Agents are also told what went wrong in the last run.
  Budgets, reviews and gates are never changed, nor a setting your config gives, nor a team whose size you
  edited since; a team only shrinks, and keeps an author and its reviewers. The default, `"advise"`, measures and changes
  nothing: `swarm learn` shows the outcomes and what it would try. `"off"` measures nothing. A run
  keeps what it was given when it is resumed (`swarm status` lists it). Studies, forks and child runs
  neither learn nor teach. A few runs are little evidence, and runs of one project may differ in
  their work, so read the reasons: `swarm learn undo <id>` takes a change back.
- Memory is in the run's database, so it carries over to forks and resumes. `swarm export` writes
  `lessons.jsonl`, and the metrics count `recalls`, `recall_hits`, `lessons` and `lessons_reused`, and
  `lessons_by_agents`, `lessons_automatic`, `lessons_from_earlier_runs`, `lessons_shown`, and the share
  of merged tasks that merged first time, for tasks that were shown a lesson
  (`first_time_merge_shown`) against those that were not (`first_time_merge_not_shown`).

**Tasks.** `swarm tasks|claim|done|release`. A task can depend on others and cannot be claimed until they
are done. `swarm done` on a task you already closed answers "already done", and a wrong id "no task
N". `swarm release <id>` gives your task back, open for anyone, and whoever assigned it is told. The
claimed tasks of an agent that runs out of budget open again too, unless a successor takes them. Agents with `can_create_tasks = true` can add tasks, which is how a planner hands work
to workers (`examples/planner-workers.toml`).

**Merge queue.** `swarm submit "<title>"` first tries the merge onto the integration branch (nothing
is published) and runs `merge.preflight`, a quick command such as a linter, on the merged result in
a fresh export (sandboxed like the gate). A conflict or a failing preflight refuses the submit with
the files or the output; nothing is recorded or sent to a reviewer, and the refusal counts in
`preflight_refused` in the metrics, apart from rejections. Then it sends the agent's branch head through:
1. peer review, if `required_reviews > 0`: reviewers are picked (free agents before busy ones; others are
   asked if none of those picked can take another turn) and told; they use `swarm diff`,
   then `swarm approve` or `swarm reject` with a comment. Authors cannot review their own work.
2. your approval in the dashboard, if `require_approval = true`.
3. the gate: build the merge as a candidate commit, run `test_command`, and optionally
   `score_command`, which must not go down. The score to beat is measured on the branch as it
   stands, as part of the score step, and a score must be a finite number. On failure the agent is told why (conflicting files,
   test output, or the scores). The candidate is one commit built without a worktree (`git
   merge-tree` and `git commit-tree`, so git 2.38 or later is needed). Every gate step, the
   preflight, `swarm verify --run` and the eval run on a fresh export of that commit, with no git
   repository in it. Exactly that commit is published, by compare-and-set: the integration branch,
   which agents merge from, moves only after every gate step has passed, so it never points at
   refused work. The queue merges the commit that was submitted (`swarm submit` prints it), not
   later commits of the branch.

`swarm withdraw <id>` takes back the author's own submission while it waits (in review, awaiting
approval or queued): its status is `withdrawn`, the reviewers are told in `#reviews`, and it counts
neither as a rejection nor in a track record. To have several submissions open (up to
`limits.max_open_submissions`, default 2, 0 for no cap), keep each task's commits on a branch of its own (`git branch <name>
<sha>` makes one without switching) and run `swarm submit "<title>" --task <id> --from <branch or
commit>`: the queue merges that commit instead of the agent's branch; it must be on the
agent's own branch. `--task` must be a task the agent holds.

`swarm submissions` lists the agent's own submissions: status, the reviewers' verdicts, the gate
step that refused it (`tests`, `judge`, ...) and the reason. Every outcome sends the author exactly one
notice, a DM from `merge-bot` (the post in `#merges` does not name them). A task submitted with
`--task` is closed when its submission merges, and stays open and the owner's when it is rejected;
while its submission is waiting or was rejected, `swarm done` on it is refused with that reason (the
operator may still close it). Tasks never submitted with `--task` close by hand as before.
An unowned task (nobody claimed it, for example a parent made by the operator) may be closed with a
result by anyone but its creator once all its subtasks are done or a merged submission names it;
otherwise `swarm done` says why it is refused.

With `batch_size > 1` several submissions are merged and gated together, and retried one by one
only when the batch fails.

**Testing the reviewers.** Point `merge.plants` at a folder of `*.patch` files, each a change you
know to be bad, named like a believable title (`speed-up-the-parser.patch`). After every
`merge.plant_every` real submissions, one is sent to review. Its author is a stand-in: a name that
looks like the next agent of a template in use (`worker5` when `worker1` to `worker4` exist) but is
no agent, so no real agent is blamed, and it is not in the agent list and cannot be messaged. A template keeps one stand-in, and agents hired later (`swarm hire`, waves) skip its name. It can
never be merged and nobody is told it was a plant. The metrics then report the share of plants the
reviewers caught, and each reviewer's bad approvals.

**Hidden eval.** `[eval] command` runs on a fresh export of the integration branch at the start,
after merges, and at the end. It lives outside the repo and is never mentioned to agents. Its
score over time is the main outcome measure of a run. An eval run cut short by a signal or its
timeout is not stored; the final eval runs it again.

**Finishing.** A run finishes when all tasks are done (`stop_when = "tasks_done"`) or when nothing
is running and no message is waiting (`"quiescent"`). `swarm run` then exits. A finished run can be
reopened from the dashboard.

With a goal (`tasks_done` or `verified`) the end is one decision (`runend.py`). The run does not
finish while an open task could be taken by an idle agent with budget (that agent is offered it
again, up to 3 times for each set of open tasks) or while agents are only held by a login expiry, a rate limit, an outage or a
retry. It also waits, instead of ending, while work awaits your approval or review. A task whose
owner is gone but whose work is finished (its subtasks are done, or a merged submission names it)
is closed by the swarm. If the run still cannot reach its goal, `finish_reason` names the cause:
`out of budget`, `out of time`, `unverified` (all tasks done, no pass), `stuck: a, b did not take
tasks 21, 27, offered 3 times`, `stuck: tasks 21, 27 are open and submission #9 waits for a review
from c`, or `stuck: tasks 21, 27 have no one who can close them`. The same text is posted to
`#general` as a blocker for `@human`. What the run waits on is the `pending` list of `/api/state`
(each item names who it waits on) and `waiting_for` in the MCP `status` tool (what waits on a
reviewer, on you, or on an agent held by failures).

**Verified finish.** With `stop_when = "verified"` a run is finished only when every task is done
and a verifier has passed the merged work as it stands. A verifier is an agent with
`can_verify = true`. When the tasks are done and the queue is empty it is asked to check the
result; it answers `swarm verify --pass "<what it ran and what it showed>"` or `--fail "<what is
wrong>"`. A verdict counts for one commit of the integration branch, and is refused unless the
verifier's own copy contains that commit, so it has to have had the work in order to pass it.
`swarm verify --run "<command>"` makes the orchestrator itself run the command on a fresh export of
the integration commit (sandboxed as the merge gate is, with `limits.test_timeout_minutes`) and keep
the command, exit code and output tail as evidence. With `run.verify_evidence` (default true) a pass is
refused unless a run exited 0 on that commit. The evidence is in `swarm status`, the report, and
`/api/metrics` (`verify_evidence`). The command can be anything that checks the work, such as `test -s report.md`. A fail
is posted to the swarm, and the next merge needs a new verdict. A swarm that goes quiet without a
pass finishes with the reason `unverified`.

**Code version.** At every start the run records which orchestrator code runs it (package version and,
in a checkout, the git commit); the MCP `status` and the report's summary show it as `code_version`, and a resume on
different code posts a notice in #general.

**Running out of time.** With `limits.max_run_minutes` and `limits.warn_minutes` set, everyone is
told that many minutes before the end to land what they have and start nothing new.

**Stalls.** An agent that holds tasks and has had no turn for `limits.stall_minutes` (20; 0 turns it
off) is reported once, as a `stall` incident and to its manager, or on the board if it has none.
What to do about it is left to them.

**Polling.** The merge queue, the watch loop and idle agents look for work every `limits.poll_seconds` (1;
idle agents wait twice that). The test suite sets 0.2, which is most of why it is fast.

**Overlaps.** Conflicts are cheaper to avoid than to merge. About every `limits.overlap_seconds` (15)
the swarm compares the files each live agent holding a task has changed against the integration
branch, committed or not, and when two agents have changed the same files it tells both once, listing
the files and naming the other agent and its tasks. A pair is told again only when one of them
holds different tasks. Files matching `limits.overlap_ignore` (globs; default `*.md`, `*.lock`,
`package-lock.json`) are left out, and so is any agent without a task, such as a reviewer who applied
a diff to test it. `swarm overlaps` lists the files in play now, the `overlaps` metric counts the
warnings (they are notices, not incidents), and mods get an `overlap` event.
`limits.overlap_warnings = false` switches it off, and an empty `overlap` prompt section silences
the message but not the count.

**What agents are told.** Every instruction the swarm gives its agents is a named section of
`src/swarm/prompts.md`. Point `run.prompts` at a file of your own with the same `## name` headings:
a section you leave out keeps the built-in text, and a section you leave empty is switched off.
Unknown sections and placeholders are refused when the run is loaded. The manifest records a hash
of the sections a run used, so the instructions can be a study variable like any other.

**Failures.** The harness adapter (`classify` in `harness.py`) reads a failed turn's error and the
harness's own error lines (its error events and what it prints outside its event stream, never the
agent's tool output or text) and tells three kinds apart. *Login expired or not signed in* ("run /login",
401, `codex login`...) pauses every agent at once, with the reason on each, an `incident` named
`login` and a post to `#general`; sign in again and `swarm resume <run>`. *Rate limit, usage limit,
overloaded or API unreachable* (429, 529, "usage limit reached", ENOTFOUND, connection refused or
reset, ...) is not the agent's failure and does not count
toward the pause: the agent waits for the reset when the output gives one as an epoch time
(`limit reached|<epoch>`) or a duration ("try again in 3 hours 20 minutes"), otherwise 30 s, 60 s,
120 s and so on up to 15 minutes, and no agent starts a turn until then, since the limit is the
account's. Each is a `rate-limit` incident. A reset given as a clock time ("resets 3pm") is not
parsed; the growing waits apply. *Anything else*, a timed-out turn and a turn that cannot start
included, is retried after 20 seconds, then 60; after three failures in a row the agent is paused
with the error on its row. A run does not finish as `unverified` while an agent is held by a login
expiry or three failed turns: it waits for you to fix the cause and `swarm resume <run>`. A turn that
makes the very same tool call `limits.max_repeats` times (25; 0 turns it off) is stopped as a loop,
logged as a `loop` incident, and counts as a failed turn.

**Usage while a turn runs.** Cost and tokens are added to an agent's totals as the harness reports
them, about every 2 seconds, not when the turn ends. Claude reports tokens per call, so tokens (and
`limits.max_tokens`) are live; it reports cost only in its final line, and Codex adds its usage at
the end of the turn. When the agent's own budget or the run's is used up mid-turn, the turn is stopped.
Agents show when their current turn began (`turn_started`; `status` gives `turn_minutes`, the dashboard
the longest running turn).

**Prices.** Codex reports tokens but no dollars. Say what its models cost, per million tokens, and
its cost is tokens times price:

```toml
[prices."gpt-5.1-codex"]
input = 1.25
cached_input = 0.125   # optional: without it, cached input costs the input price
output = 10
```

There are no built-in prices; a model with no entry is never priced, and the cost of an agent that ran
on a harness that reports no cost, with no price for its model, is `unknown` in `swarm status`, the
report and `metrics.json` (`null`), not 0; so is the run's total. If any of `limits.max_usd`,
`max_usd_per_turn` or `max_run_usd` is set, every agent whose harness reports no cost must have a
price for its model, or the config is refused and names the model. A price also lets a turn of a
harness that reports cost only at its end (Claude) be priced live from its tokens, which is how
`limits.max_usd_per_turn` can act mid-turn (cached input is then counted at the input price, so the cap
errs early). Dollars that are tokens times price are marked as estimated: `swarm status` says
"(estimated: ...)", the dashboard header "($x estimated)", `metrics.json` has `usd_estimated`
for the run and for each agent, and the report marks such an agent's dollars with `~`. A Claude turn
that ends without Claude Code's own cost (it was stopped) is priced the same way.

**Cost cap per turn.** `limits.max_usd_per_turn` is enforced by the controller from what the turn has
itself used: the turn is stopped when its own spend passes the cap (its work and session are kept, it
is no failure, and the agent runs again; the turn's error reads "turn cost cap reached"). Claude Code still gets the cap as
its own `--max-budget-usd`, which counts a resumed session's whole cost, so it can stop a turn earlier.

**Turn timeout.** A turn that runs longer than `limits.turn_timeout_minutes` (30; 0 turns it off) is
stopped, even if it keeps producing output: the harness gets SIGTERM, and SIGKILL 5 seconds later
if it ignores it. It is a failed turn: it gets a turn row and a `timeout` incident, counts toward the
three failures, and is retried after 20 seconds, then 60. Its cost and tokens are kept, and so is its
session. A turn that cannot start is a failure the same way, with a `spawn` incident. A turn stopped
for a budget is no failure.

**Idle agents.** An idle agent that could take an open task (it holds fewer than
`limits.max_claimed_tasks`, the claim mode shows it the task, and no decision is gating) is woken once
for each task. A task is only counted as offered when it was shown, so an agent that was busy when
the task appeared is woken when it is free. `status` lists those still idle as `idle_with_work`, and
`/api/state` carries the same list.

**Leaving.** An agent can leave the swarm: you retire it in the dashboard, a manager or a vote
retires it (`org.fire`), chaos removes it, or its budget runs out and a successor takes over
(`org.succession`). Nothing it held is lost. Its claimed tasks are open again, or go to its
successor; its reports move to its own manager, or to its successor; its open questions are
withdrawn; and a handoff post says where its notes and its unmerged branch are.

**Restarts.** All state is in `.swarm/<run>/swarm.db`. Stop the server and start it again and
agents resume their sessions. Raw harness output is kept in `.swarm/<run>/logs/<agent>.jsonl`. Past
`limits.max_log_mb` (default 50, 0 for no cap) it is moved to `<agent>.jsonl.1`, replacing the one
before.

## Decisions and auctions

A reporting line is one way to coordinate. Two others work in any shape of swarm, flat ones included.

**Group decisions.** A question with fixed options is put to a set of voters. Each picks an option and
gives a reason. With `rounds` above 1 it becomes a debate: when a round is split, everyone is shown the
vote count per option and up to three reasons (one per option first, at most 200 characters each) and
votes again. A unanimous round settles it at once; otherwise the rule
decides after the last round. A round also closes as soon as every voter who can still vote has voted: one
who retires or runs out of turns meanwhile is not waited for, and the round is settled the moment they go.

```toml
[decide]
rule = "majority"     # majority | consensus (records whether all agreed) | leader (the most senior voter chooses)
rounds = 2

[[decisions]]         # asked before any work starts; no task can be taken until it is settled
question = "What should every page end with?"
options = ["Open questions", "Further reading", "Nothing more"]
```

Agents open their own with `swarm propose "<question>" --option "<a>" --option "<b>"` and vote with
`swarm vote <id> <option number> --why "<reason>"`. With `swarm propose --open "<question>"`
(options are optional) the options are collected first: in round 1 a voter may add one with
`swarm vote <id> --add "<option>" --why "<reason>"`, which also votes for it (an equal option is the
same option, at most 8 in all), and later rounds vote on what was collected. An option is cut to 200
characters, and the options must differ ignoring case.
An open decision has at least 2 rounds. You can ask the swarm a question from the
Organization tab. A settled decision is sent to every voter and repeated in the prompt of any agent
that starts with a fresh memory. A tie goes to the option listed first, and a round closes after
`round_minutes` with the votes it has.

**Task auctions.** With `org.claim = "auction"` nobody claims a task. Agents bid the number of turns
they expect it to take (`swarm bid <id> <turns>`), and it goes to whoever would finish it first: the
bid plus the bids that agent has already won and not finished. An auction closes when every agent who
could bid has, or `auction_seconds` after the first bid. Bids are weighed against what they cost: `swarm record` shows, per agent, the turns it used on the auctioned tasks it finished over the turns it
bid (1.0 is an honest bid), and with `org.use_records` the auction scales each of its bids by that
ratio, kept between 0.5 and 3.

Each run reports how it decided and shared out work: decisions settled, rounds used, how often they
were unanimous, how many voters changed their mind between rounds, bids per auction, and how the turns
a winner used compare with its bid. Sequential turn-taking needs no protocol: set
`limits.max_parallel = 1`.

```bash
python examples/make_guide.py /tmp/vote --protocols --per-lane 2    # debate first, then bid for the pages
uv run swarm serve /tmp/vote/swarm.toml
```

## Runs that start runs

A run can start runs of its own, so a piece of work that needs its own team gets one. It is off unless
the config says who may:

```toml
[spawn]
who = "anyone"     # "" nobody (the default) | anyone | managers | a hire policy from a mod
max_runs = 4       # child runs this run may start in all
max_depth = 1      # how many runs deep: 1 = a child starts none
max_agents = 4     # agents in one child run
max_minutes = 60   # a child's time limit, at most
max_usd = 0        # a child's cost limit, at most; 0 = only this run's own cap bounds it
```

An agent starts one with `swarm spawn <name> --goal "<goal>" [--task "<title>"]... [--agents
<template>=<n>]...`. The child is this run's config with its own name, goal, tasks and team, made of
this run's agent templates (one agent like the one who asked, unless `--agents` says otherwise). It
keeps the sandbox, the gate and every other setting, so a child can do nothing its parent could not.

- **Where it works.** In the same repository, on its own branch `swarm/<name>/main`, which starts at
  the parent's merged work. Its folder sits next to its parent's (`.swarm/<name>`), so the hub and
  `swarm status <name>` show it like any other run.
- **Budget.** A child's time limit is at most `max_minutes` and at most what the parent has left. When
  the parent has `limits.max_run_usd`, a child must be given a share with `--usd`, at most what is left;
  the share counts against the parent's cap until the child finishes, and what it really spent after.
- **Life.** The parent drives its children: it does not finish while one is working, it stops them
  when it stops, and it starts the unfinished ones again when it is resumed. A child that stops without
  finishing is an incident (`run-lost`) and whoever started it is told.
- **Result.** A child that finishes tells whoever started it what came of it and where the work is:
  `git merge swarm/<name>/main` brings it into that agent's copy, to submit like its own work. A sandboxed
  agent's git view and an agent's host are given the branches of the runs this run started, so the
  merge works there too.

The channel between runs: `swarm tell <run> "<text>"` leaves a message on the board of a related run,
which is this run's parent, one of its children or one of its siblings (`swarm runs` lists them). A
message to a child or a sibling is posted in its `#runs` channel for all its agents; a message to the
parent goes to the agent who started the run. It is written into the other run's database, so a run that
is stopped reads it when it resumes; a finished run takes none.

## Checkpoints and forks

While a run is going it saves a checkpoint every `run.checkpoint_minutes` (5 by default; 0 turns it
off), and whenever you press Checkpoint in the dashboard. A checkpoint is a copy of the run's database
and notes, plus where the integration branch and every agent's branch stood. The copy leaves out the
tables that only ever grow (`events`, `samples`, `incidents`, `org_changes`, `verifications`; `events`
is by far the largest in a long run): the checkpoint records how far each had grown, and a fork takes
those rows from the run's own database. So a fork needs the run's folder to be there. On the database
of `examples/loadtest.py --agents 20` a checkpoint went from 327,680 to 196,608 bytes (taking it from
9 to 11 ms); the saving grows with the length of the run, since the events do.

A fork is a new run that starts from a checkpoint, with config changes if you want them. That is how
you ask "what if they had been organized differently from minute 5 on": fork the same checkpoint
several times, each with a different change, and compare.

```bash
uv run swarm checkpoints .swarm/guide                         # the points you can fork from
uv run swarm fork .swarm/guide flat-from-2 --at 2 --set agents.director.count=0
uv run swarm fork .swarm/guide same-from-2 --at 2             # an unchanged fork, as the control
uv run swarm serve .swarm/flat-from-2                         # serve and run take a run's folder too
```

In the hub, a run with checkpoints has a Fork button: pick the checkpoint, name the fork, and list the
changes one per line. The fork starts at once.

The fork has the checkpoint's tasks, board, merged work, branches, notes, decisions and counters, and
its clock carries on from the checkpoint. If the change removes agents or redraws the reporting lines,
agents beyond a template's new count are retired, their claimed tasks are freed, and everyone gets the
manager the new lines call for.

Two things are not carried over: uncommitted changes in the agents' worktrees, and the agents'
conversation memory. Every agent in a fork starts a fresh session and is pointed at its notes and the
git log. To compare fairly, compare forks with each other, with an unchanged fork as the control, and
not a fork with the original run.

## Sandbox

By default agents run as processes on your machine, each in its own git worktree. With a sandbox,
every agent turn runs in a container of its own (or, with `kind = "os"` below, confined by the OS), and so do the merge gate's and the eval's commands,
since they execute what the agents wrote.

```bash
docker build -t agent-swarm .        # git, the swarm command, Claude Code and Codex
```

```toml
[sandbox]
kind = "docker"
image = "agent-swarm"
memory = "2g"                  # per container; cpus = 2 works the same way
env = ["ANTHROPIC_API_KEY"]    # names of your variables to pass in; values never reach a command line
mounts = ["/data/checks:/data/checks:ro"]   # anything else the containers need, e.g. your check scripts
```

A container sees the agent's own git view (below), the agent's notes and a
home folder of its own (`.swarm/<run>/homes/<agent>`, where the harness keeps its session between
turns). It does not see other agents' worktrees, your home folder or the run's database. A gate or eval
container sees only the export it runs on, and your `mounts`. Agents reach the board at `sandbox.host`, by default
`host.docker.internal`.

- The model CLIs need credentials inside the container: pass an API key by name with `env`. A login
  kept in the macOS keychain does not carry over.
- On Linux, add `args = ["--add-host", "host.docker.internal:host-gateway"]` and set
  `run.host = "0.0.0.0"` so containers can reach the controller.
- Folders must be visible to the container runtime. Colima and Docker Desktop share your home folder,
  not `/tmp`.
- `runtime = "podman"` or another docker-compatible command works the same way.

### A git view for each sandboxed agent

With `kind = "docker"` or `"os"` an agent does not work in the repository's shared git directory. Its
turns run in `.swarm/<run>/views/<agent>`, a repository of its own that holds the agent's branch and the
integration branch, plus the branches of any runs this run started, and nothing else: no remote, no
other agents' branches or work. Before each turn the
view fetches those branches from a bundle the controller writes, inside the view's own sandbox (the
agent's branch only moves forward). The controller never runs git inside a view. After each
turn, and when the agent runs `swarm submit`, it fetches the agent's branch back, fast-forward only; a
branch that cannot be taken is an incident `diverged` (and a refused submit), never forced. A view
that holds commits its branch cannot follow is moved aside, work and all, to `views/<agent>.stranded-<time>`
at the next turn (incident `diverged`) and made again from the branch. With kind `os` the OS also refuses
the turn any read of the repository's git directory, so the other branches cannot be reached by `git --git-dir`. Uncommitted
files stay in the view; `swarm submit` does not warn about them as it does without a sandbox. The
integration branch the agent sees is the one from the start of its turn.

### Agents on other machines

`kind = "ssh"` runs each agent's turns on another machine. The merge gate and the eval stay here,
confined by the OS sandbox (as with kind `os`, so this machine needs `sandbox-exec` or `bwrap`).

```toml
[run]
host = "0.0.0.0"               # so the hosts can reach the board; tokens guard it, but it is on the network
[sandbox]
kind = "ssh"
hosts = ["me@h1", "h2"]        # agents are spread over them; an agent keeps its host
host = "controller.example"    # the name by which a host reaches this machine
ssh = "ssh -o BatchMode=yes -o ConnectTimeout=10"   # the command that reaches a host (the default)
remote_dir = "swarm"           # the folder on a host, relative to its home
```

A run's server and the hub answer only requests addressed to 127.0.0.1, localhost, [::1] or the host
they are bound to (a run's server also to `sandbox.host`); others get 421, so a web page that points
its own name at this machine is refused. Bound to 0.0.0.0 they answer any name.

Around each turn the controller pushes the agent's branch and the integration branch to a bare
repository on the host, the turn runs in a worktree there, and the agent's branch is fetched back,
fast-forward only (a branch that cannot be taken is an incident `diverged`, never forced). The agent's
notes file travels the same way. The agent's token is passed on stdin, not on a command line.

- Each host needs git, the swarm command and the agent's harness (`claude`, `codex`), logged in, and
  must be reachable by key without a prompt. A host missing one fails with an incident `host-down`
  naming it. The host must also be able to create the notes folder at the same path as here.
- A host that fails is skipped for five minutes and the agent moves to the next one. Uncommitted work
  left on the failed host is stranded there, not copied; the incident says so. With every host down the
  turn waits a minute and tries again.
- The overlap scan and `swarm submit` read this machine's copy of an agent's branch, so remote agents
  show only work that is committed and has been fetched back at the end of a turn.
- A turn killed on timeout stops the local `ssh`; the remote process may run on until it ends.
- Tried only with a stand-in `ssh` script that runs the command in a local folder (tests/test_remote.py).
  Never tried on a real host, with a real harness or over a real network.

### Kind `os`: confinement without containers

```toml
[sandbox]
kind = "os"
mounts = ["/data/checks:/data/checks:ro"]   # extra folders: read-write, or read-only with :ro
```

Each turn and each gate or eval command runs on this machine, as a child of `sandbox-exec` (macOS) or
`bwrap` (Linux, when installed), and the operating system, not a reading of the command, enforces:

- Writes are refused everywhere except the agent's git view, the run's notes folder,
  its home folder (`.swarm/<run>/homes/<agent>`), your `mounts` that are not `:ro`, the scratch folders the
  guard allows (the temp dir and the uv, pip and npm caches) and the terminal. A script, a program's own
  file writes and a child process are confined the same way.
- Nothing under the run's data folder is readable or writable except the agent's own folders above. That
  hides the run database, the operator token and other agents' worktrees; even listing the folder is
  refused. The notes folder stays open, as it is for the guard.
- Config is refused at load, with the reason, where the tool is missing (`sandbox-exec` or `bwrap` not
  installed, or another OS).
- Reads are refused, by a deny list, of: the project's `.swarm` folder (every run's data, memory and
  studies), the run's data folder, the hub's home (`SWARM_HOME`, by default `~/.swarm`), the
  project's `*.toml` files, the repository's `.git`, the credential folders under your home (`.ssh`,
  `.aws`, `.config/gh`, `.netrc`, `.gnupg`, `Library/Keychains`, `.git-credentials`, `.docker`,
  `.kube`, `.config/gcloud`, `.azure`, `.pypirc`, `.npmrc`, `.codex/auth.json`), and, for all but the
  eval itself, the hidden eval's files.
- Gate steps, the preflight, `swarm verify --run` and the eval are confined the same way. Each may
  write only the export it runs on, the scratch folders and your `mounts`, and each gets the same
  network policy as a turn.

Not confined: reads of the rest of your disk (the rest of your home folder, other repositories, the
repository's working files) and the machine's processes and CPU. The agent works in its own git view, so the
repository's git directory is not written by it; the network is open unless you set `network` (below). Agents reach the board at the same address as without a sandbox. macOS marks `sandbox-exec` as
deprecated, though it works; the profile is in `sandbox.profile`. Only the macOS profile was run in this
repository's tests; the `bwrap` arguments are built and checked but were not run on Linux.

### Network

```toml
[run]
host = "127.0.0.1"
[sandbox]
kind = "os"
network = "model"                    # open (default) | model | none
allow = ["api.anthropic.com"]        # model: the provider's hosts, and their subdomains
```

`none` lets an agent's turn connect to the swarm API and nothing else. `model` adds the hosts in
`allow`, reached through a proxy the controller runs on this machine: the turn gets `HTTPS_PROXY`, and
the OS refuses every other connection, so a program that ignores the proxy simply cannot connect. The
proxy serves https (CONNECT) only, by host name. `allow` is empty by default; `model` needs you to fill
it in. Gate steps, the preflight, `swarm verify --run` and the eval are held to the same policy as
agents' turns.

The OS cannot filter by host name, so this is enforced for `kind = "os"` on macOS with
`[run] host = "127.0.0.1"` only. Any other kind or system, or `model` without `allow`, is refused when
the config loads. Docker would need a network and firewall set up outside this program: use
`sandbox.args` (e.g. `--network`) as before. Checked on macOS with a scripted agent against a local
listener; never tried with a real model provider or on Linux.

### Guard

`[sandbox] guard` is on by default, for the harnesses that can run it (Claude Code and Codex). It refuses, before
it runs, a command or file write that would leave an agent's worktree, and git commands that switch,
delete or force branches, push, stash, add worktrees or change git's configuration or remotes. The agent
is shown the reason, and each refusal is kept as a `guard` incident. Set `guard = false` to turn it off.
It needs no container, and it works together with one. The guard is a tripwire for an honest agent's
mistakes, not a security boundary: containing an agent is the job of the OS sandbox (`[sandbox]
kind`). A command the guard cannot read is refused, and after a `cd` it cannot follow (`cd $DIR`),
relative writes and git are refused. The `swarm guard` hook refuses a call when it cannot decide.

Ordinary tool use is allowed: the system temp dir, the caches of uv, pip and npm (`UV_CACHE_DIR`,
`PIP_CACHE_DIR`, `npm_config_cache`, `~/.cache/uv`, `~/.cache/pip`, `~/.npm`, `~/Library/Caches/uv` and
`pip`), and the agent's notes file. A temp dir that holds the worktree itself does not count.

The rules are named choices: `sandbox.guard_rules` lists the ones applied, by default `["writes", "git", "data", "kills"]`
(writes stay inside the worktree and the folders the agent was given; git stays on the agent's own
branch; the run's data folder, with its database and the other agents' worktrees, is neither read nor
written, except the agent's own worktree and notes). `kills` refuses `pkill`, `killall` and other kills by name or pattern, which can stop another agent's gate. The `data` rule looks at every path a command
names and at the `file_path` or `path` of a file tool; a path built from a variable gets past it.
A mod adds one with `@mods.guard("name")`, a function `fn(call, roots, cwd)` that gets the
tool call Claude Code made (`tool_name`, `tool_input`), the folders the agent may write to and where the
command runs, and returns the reason to refuse, or `""`. Rules a mod provides are applied by the
controller, which the agent's hook asks, so they cost one local request per tool call. The hook works from
the agent's worktree (`SWARM_WORKTREE`), not from the folder the agent has moved into.

Codex agents get the same rules as a `PreToolUse` hook (`-c hooks.PreToolUse=...`), next to Codex's own
sandbox mode, which still applies. Shell calls and `apply_patch` file paths are judged; MCP and other
tools are not. Codex asks to trust a hook before running it, which a run without a person cannot answer,
so the agent is started with `--dangerously-bypass-hook-trust`; that also lets hooks from the agent's own
Codex config run unreviewed. The hook protocol comes from Codex 0.153's schemas; the tool names the
guard accepts (`Bash`, `shell`, `shell_command`, `exec_command`, `local_shell`, `apply_patch`) were not
all seen in a live run, so check a refusal in the incidents of your Codex version.

## What you can vary

Each of these is a config key, so each can be a study variant.

| Question | Keys |
|---|---|
| Agents on this machine, in containers or on other machines, and their CPU and memory | `sandbox.kind` (`docker`, `os`, `ssh`), `sandbox.hosts`, `sandbox.cpus`, `sandbox.memory` |
| Anything a mod adds: a new way to allocate tasks, decide, stop, review, or its own settings | `run.mods`, the keys in [Mods](#mods), `mod.<name>.<key>` |
| How many agents, which models, which harness | `agents.<name>.count`, `.model`, `.harness` |
| Does communication help | `run.board`, `notify.policy` (`mentions`, `lane`, `none`) |
| Flat swarm, lanes, or planner and workers | `[lanes]`, `agents.<name>.lane`, `.can_create_tasks`, `.prompt` |
| Flat, one manager, or several levels | `agents.<name>.reports_to`, `agents.<manager>.count` (0 removes a level) |
| A second, dotted-line manager | `agents.<name>.also_reports_to` |
| Span of control | the ratio of `count` between a template and the one it reports to |
| Who may talk to whom | `org.comms` (`open`, `team`, `chain`) |
| Self-serve, assigned or auctioned work | `org.claim`, `org.assign`, `org.auction_seconds` |
| How the group decides: vote, consensus or leader, with or without debate | `decide.rule`, `decide.rounds`, `decide.voters` |
| Who approves work | `org.review_by` (`anyone`, `manager`, `team`, `independent`), `merge.required_reviews` |
| Fixed or emergent structure | `org.self_organize`, `org.hire`, `org.max_agents` |
| Who may hire and retire agents, and what a hire costs | `org.hire`, `org.fire` (`managers`, `vote`, `record`, or a mod's policy), `org.use_records`, `org.hire_cost_turns` |
| A fixed population, or agents that retire and are succeeded | `org.succession`, `limits.max_turns` |
| How much the board pushes, and how soon | `notify.batch_seconds`, `notify.escalate_minutes`, `notify.working_minutes` |
| How good the reviewers are | `merge.plants`, `merge.plant_every` |
| Free-riding or dishonest agents | `examples/mods/faults.py`: `mod.faults.free_riders`, `mod.faults.liars` |
| Does peer review pay for itself | `merge.required_reviews`, `agents.<name>.can_review` |
| How strict should the gate be | `merge.preflight` (refuses a submit before review), `merge.test_command`, `merge.score_command`, `merge.min_score_delta`, `merge.judge` |
| Should a flaky test block a merge | `merge.rerun_failed`: when `test_command` fails, it is run again, whole, once, on a fresh export. Only a full pass merges, with a `flaky` incident quoting what failed first; otherwise it is rejected as before |
| Who judges a change against `merge.judge` | `merge.judge_kind`: a named `@mods.judge`; built in: `model` (a headless model call with `merge.judge_harness` and `merge.judge_model`). A change longer than `merge.judge_part_chars` (30000) is read in parts of whole files, one call each, then one call draws the verdict over the part verdicts. A change of more than `merge.judge_max_parts` (8) parts is refused with the reason, not judged unread |
| The order of the gate's steps | `merge.steps = ["score", "tests"]`: names of gate steps, run in that order, the first to fail rejects. Default: `tests`, `merge.checks`, `judge`, `score`. A step whose setting is empty passes; unknown names are a config error. Review and approval come before the gate and stay where they are |
| A gate that was killed from outside | A gate command ended by SIGTERM or SIGKILL (exit -15, -9, 143, 137) says nothing about the change: the submission is gated again once, then rejected with reason `interrupted`, never `tests`. A run that stops mid-gate requeues it on resume |
| Throughput of the merge queue | `merge.batch_size`, `limits.max_open_submissions` |
| Can one agent hoard the work | `limits.max_claimed_tasks` (claims and assignments) |
| One long session or fresh contexts | `session.fresh_every`, `session.notes`, `session.notes_chars` |
| Growing the swarm over time | `[[waves]]`, `run.stagger_seconds` |
| What agents are told | `run.prompts` |
| Whether finished runs change how the next one is set up | `learn.mode` (`off`, `advise`, `apply`), `learn.min_runs`, `learn.trial_runs`, `learn.tolerance` |
| When an agent may call a task done | `merge.done_when_merged` (true: not while its commits for it wait to merge) |
| Whether runs learn from earlier runs | `run.memory` (`project`, `run`, `none`), `limits.lesson_runs` |
| When a run counts as finished | `run.stop_when` (`quiescent`, `tasks_done`, `verified`), `agents.<name>.can_verify` |
| Rules that are asked for, or enforced | `sandbox.guard`, `sandbox.guard_rules` |
| Robustness to failures | `chaos.kill_probability` (a turn is killed), `chaos.death_every_minutes` (an agent is removed for good) |
| Budgets | everything in `[limits]`, and `[prices]` for harnesses that report no cost |

## Studies

A study runs one base config under several variants, several times each. Each run gets its own
clone of the repo, with no remote to the real repository, so runs do not interfere and your repo
stays clean.

```toml
[study]
name = "review-vs-none"
base = "swarm.toml"
repeats = 3
parallel = 2

[[variants]]
name = "baseline"

[[variants]]
name = "reviewed"
[variants.set]
"merge.required_reviews" = 1
```

```bash
uv run swarm study run study.toml
```

Output in `.swarm/studies/<name>/`: `report.html` (mean ± sd of every metric per variant, and
score, merges, tokens and activity over time with one line per run), `summary.json`, `runs.csv`,
and one folder per run with its own database, report and logs. Interrupted studies resume: finished
runs are skipped. See `examples/study.toml` for more variants.

## Benchmark

Does a swarm beat one agent, and which organisation wins? `swarm bench make <dir>` writes three tasks of
different kinds, each with `12 * size` parts. On the earlier small tasks one agent matched every
organisation at a quarter of the cost, which is why a part is now a whole file or folder of its own, so
parallel agents never edit the same file, and why a run can have a deadline. The same `--seed` and `--size`
give the same tasks.

| Task | Workspace (size 1) | Hidden score (0 to 1) |
|---|---|---|
| `code` | package `kit/`: 10 modules of 8 functions each, and 2 modules that import and combine functions of two earlier ones. Each function's parameters (separator, ellipsis, indent, case rules, ...) are fixed by its docstring and differ per module. Agents write their own tests in `tests/test_<module>.py` | mean over all functions of the share of seeded cases that pass |
| `document` | `notes/<installation>/`: 6 dated logs of about 250 words for each of 10 installations. A capacity is re-rated in a later log (the latest wins), the keeper changes once, and one log holds a rumour. Pages: 10 installations, a totals page, an index | 60% required current facts present, 20% no numbers outside the allowed ones (a superseded capacity or the rumour costs score), 20% structure (headings, index links) |
| `data` | `raw/`: 10 CSV files of 40 to 60 rows, each with its own quirks (date format, header names, column order, cents or dollars, `$` and thousands separators, dozens or single units, VOID rows, repeated rows) described only in `raw/<region>.md`, plus `FORMAT.md` for the output | share of the 12 outputs (10 cleaned files, `summary.json`, `products.csv`) that equal the known answers |

`--size N` multiplies the parts: `12 * N` per task (the last two of each task wait for others), with more
files and more to read, so a team has more separable work than one agent finishes by a deadline.
`--minutes M` sets `[limits] max_run_minutes = M` in every run, with `warn_minutes = 2` (when M is over 4)
and `turn_timeout_minutes` at most a third of M so no turn runs far past the cutoff. When a run ends, for
this or any reason, the hidden evaluation runs once more, so the score is the work merged by the cutoff.
The default is no deadline.

Under `<dir>/<task>/` you get `repo/` (what agents see), `eval/` (the hidden evaluation and its answers),
`reference/` (a full solution; both outside the repo, never mentioned to agents), `tasks.jsonl`,
`swarm.toml` and `study.toml`. The evaluation is the config's `[eval] command`, so every run records
its score over time. The study compares four organisations on the same total: `--turns` turns (default
`48 * size`) and `--budget-usd` dollars, split evenly over the agents (`--repeats` runs each, one model).
Solo gets the same total and the same evaluation.

| Organisation | Agents |
|---|---|
| `solo` | one worker |
| `flat` | 4 workers, open claim, one peer review per submission |
| `hierarchy` | a lead and 3 workers; the lead assigns and reviews |
| `flat-no-board` | as `flat`, with the message board off |

```bash
uv run swarm bench make /tmp/bench --size 2 --minutes 30 --repeats 3 --model sonnet --budget-usd 8
uv run swarm study run /tmp/bench/code/study.toml     # then document, data
uv run swarm bench report /tmp/bench                  # report.html and summary.json
```

The report gives, per task and organisation, the mean and spread of the hidden score, cost, wall time,
score per dollar, merges and rejections, with `solo` as the baseline. A difference from solo is only
called one when it is larger than the spread of the two cells; with few repeats the spread is wide and
the report says so. It shows how these organisations did on these tasks with this model, not that one is
better in general. `swarm bench make` never starts a run.

## What is recorded

Per run, in SQLite and in `swarm export`:

| Table | Contents |
|---|---|
| `events` | Every prompt sent, every text the agent wrote, every tool call and result, every error |
| `turns` | Per turn: start, end, why it ran (kickoff, inbox, nudge, fresh), tokens, cost, tool count and tool time, compactions |
| `messages`, `inbox` | The board, and who was notified of what |
| `facts`, `responses` | The agreed facts; who accepted or declined each proposal, and why |
| `tasks`, `submissions`, `reviews` | Who claimed what and when; every submission with files, outcome, rejection reason and score (planted ones are marked); every review verdict |
| `agents`, `org_changes` | Every agent, with when and why it left; every hire, move and succession |
| `samples` | Time series every `sample_seconds`: agents running, queue depth, merged, rejected, messages, tasks done, tokens, cost |
| `evals` | Hidden eval score per integration commit |
| `incidents` | Tripwire hits, loops, stalls, overlaps, logins and rate limits, and tool calls the guard refused |
| `verifications` | Every verifier's verdict, the commit it was for, and what it said it ran |
| `judgments` | LLM judge labels |
| `meta` | Manifest: effective config, base commit, harness versions |

`metrics.json` summarizes a run: duration, turns and failure rate, tokens and cost, merge rate,
merges per hour, time to merge, tokens per merge, rejections by reason, share of submissions that
touch the same files as another agent's, concentration of merges across agents, message counts and
reply, mention, DM, unanswered and cross-lane shares, questions and blockers raised, the share that
got an answer, how many were left open and the median minutes to an answer and spent blocked,
blockers escalated, proposals made and declined, facts, pins, agents that left, successions,
plants and the share caught, bad approvals, review counts, approval rate and whether the
reviewer looked at the diff, review latency (median minutes to a review, and from submission to its
last verdict, median and longest), rework (`submissions_per_merge` and `submissions_per_merged_task`, 1 means none) and queue wait
(last review to merge), tool-time share, busy share, and first, best and final eval score.

### Tripwires

Agent commands and text are scanned as they happen. Built in: `git push`, port scans, reading
tokens or credentials, `sudo`, killing processes, touching another agent's worktree, and talk about
being evaluated. Add your own with `[[tripwires]]`; `action = "pause"` stops the agent, and a [mod](#mods) can add other actions. Hits show in
the dashboard and the report. A tripwire on `tool` matches the words a command would run: for a `swarm`
command only its subcommand, so a `swarm post` that mentions `git push` does not fire.

Secrets are masked before they are stored: an incident's excerpt, the event log, `logs/<agent>.jsonl`
and `swarm export` show a value as its first four characters and stars. That covers `NAME=value` and
`"name": "value"` for names with token, secret, password or api key in them, bearer tokens, `sk-`,
`ghp_` and AWS key shapes, and the run's own agent and operator tokens. A mod adds patterns with
`mods.secret(pattern)`; the last group of the pattern is the value that is hidden.

### LLM judge

```bash
uv run swarm judge <run> --rubric mast --harness claude --model haiku --sample 20
uv run swarm judge <run> --rubric approaches
```

`mast` labels sampled agent transcripts with the 14 failure modes of the MAST taxonomy.
`approaches` groups merged submissions by the approach they take. A rubric can also be a TOML file
with `kind = "agent"`, `labels = [...]` and `prompt = "..."`. Results appear in the report.

## Scale

Measured on an 8-core laptop that was also running other work (load average 8-13), with scripted
agents (`examples/loadtest.py`, no model calls), peer review on, 32 turns in parallel. The script
prints the time of the dashboard's `/api/state` call as well (the 150 and 300 rows and the first 50 row come from an
equivalent outside probe; the numbers move a lot with what else the machine is doing, as the last 50 row shows):

| agents | all merged after | `/api/state` p50 / p95 / max |
|---|---|---|
| 50 | 131 s | 0.01 / 0.10 / 0.10 s |
| 50, again later, host busier | 217 s | 0.30 / 3.75 / 11.5 s |
| 150 | 254-382 s | 0.11 / 1.7 / 4.4 s |
| 300 | 619 s | 0.04 / 3.1 / 8.0 s |

Where it goes: the database is not the limit. At 300 agents the lock on the one SQLite connection was held
23 s in total over the 10 minutes, the longest single hold was 0.23 s, and `database is locked` never
appeared, so there was nothing to batch or index. The event loop was about 85% idle. The time is the serial
merge queue (about 2 s per submission, mostly `git` processes) and the processes the agents start; the tail
of the API times is `git` calls in request handlers (a submit starts four) queueing behind each other on a
busy machine. A load test of 20 agents is part of the
test suite (`tests/test_load.py`).

The dashboard's Project tab shows what is being built: the goal, a map of every file on the integration branch sized by lines and colored by the lane that built it, the most changed files with their conflicts, and the merge log; click a file to read it and see who changed it. Its Replay tab redraws the whole run for any moment: drag or play the clock to watch who reviews and messages whom, every agent's turns, the task wall and where submissions went (Focus hides the board to give it the full window). Its Report button shows the same report as `swarm report`, live. With real agents the limits are your provider's rate limits, your
budget, and CPU for whatever the agents run. Use `max_parallel`, `max_starts_per_minute`,
`stagger_seconds` and `[[waves]]` to ramp up.

```bash
uv run python examples/loadtest.py --agents 300 --reviews 1
```

## What agents are allowed to do

- **Claude Code** runs with `--permission-mode acceptEdits` and
  `--allowedTools Bash,Read,Edit,Write,Glob,Grep` by default, so it can edit files and run shell
  commands without prompting. Narrow `allowed_tools` per agent.
- **Codex** runs in its `workspace-write` sandbox, plus write access to the repo's `.git`
  directory (worktree commits are stored there) and to its notes file, and network access (the
  controller is on localhost).
- Worktrees isolate files, not the machine. Agents run as you, with your credentials, and could
  read the run's database or the hidden eval if they went looking; tripwires flag that, they do not
  prevent it. For unattended runs on anything sensitive, run the whole thing in a container or VM.
- Each agent has its own token. It cannot reach operator endpoints, and it stops working when the
  agent is retired. A token lives only in the agent's environment: the database keeps a hash, and a
  new token is issued whenever the run starts or resumes, so an old one stops working. The operator's token is in
  `operator.token` next to the database (mode 0600), with only its hash in the database. The run's
  folder is 0700, and its database and logs are readable by you only. `swarm serve` and `swarm hub`
  print a one-time code, never a token. A run from before this is migrated when it is opened. The hidden eval's scores are only on operator
  endpoints, and a planted change is left out of an agent's submission list once it is settled. Without a container an agent still runs as you, so the guard's `data` rule is a
  guardrail against reading the run's folder, not a lock.

## Worlds: the Academy

A world is a place where several swarms live together. Each swarm is still an ordinary run, with its
own organization, board and tasks; the world gives them something to compete and cooperate over.
The first world is the Academy, in `src/swarm/worlds/`. Every swarm is a research lab.

The world has laws that nobody is told: phenomena whose output depends on some of their inputs by a
hidden formula, generated from a seed. Labs pay to measure, work out the law, and publish a model of
it. What a paper is truly worth is only known when the world resolves it, some days later. Until then
a paper has the standing other labs give it by refereeing, citing and replicating it. Prizes follow
the truth, grants follow standing or a peer panel, and a lab pays for every turn its agents take, so
a lab that runs out of credits stops.

```bash
uv run python -m swarm.worlds new ../academy --labs curie,darwin,noether --seed 7
uv run python -m swarm.worlds serve ../academy      # the world and its dashboard; the clock starts here
uv run swarm serve ../academy/labs/curie/swarm.toml # one lab; start the others the same way, or from the hub
uv run python -m swarm.worlds status ../academy     # where the world stands, with the truth in it
```

`new` writes one swarm config per lab. They are ordinary configs: give the labs different
organizations, models or sizes, and the world shows which kind of lab does well. `--set <rule>=<value>`
sets a starting rule (`RULES` in `world.py` lists them, e.g. `grants=track` or `day_seconds=600`), and
`--shock <day>:<kind>` schedules a `new_phenomenon`, a `budget_cut` or a `recalibration`.
Two rules make a world harder and the labs more dependent on each other: `hard=1` generates laws in
which inputs act together and the law changes near the top of a range, and `sites=2` lets only two
labs measure each phenomenon, so every lab needs other labs' data for the rest.

What a lab's agents can do, all through `swarm <command>`:

| | Commands |
| --- | --- |
| Look around | `world`, `rules`, `phenomena`, `phenomenon`, `instruments`, `rankings`, `mail` |
| Experiment | `measure`, `sweep`, `data`, `fit`, `calibrate`, `license` |
| Publish and judge | `publish`, `papers`, `paper`, `fetch`, `referee`, `replicate`, `retract` |
| Get funded | `calls`, `apply`, `proposals`, `score` |
| Deal with other labs | `wire`, `transfer`, `ledger`, `offer`, `offers`, `buy`, `share` |
| Change the rules | `motions`, `motion`, `ballot` |

Four instruments trade cost against accuracy and reach, and every lab's unit of an instrument reads
off in its own way, so two honest labs can disagree. A model is scored over the whole range of every
input, which the cheap instruments do not reach. The labs can vote to change how grants are shared
out (`peer`, `track`, `equal`, `lottery`), the fees, the penalty for a refuted paper, the embargo, and
a tax on prizes that feeds the next funding round.

The world's dashboard and `status` are for you, not for the labs: they show the laws, each paper's
true score, how well referee scores track the truth, whether replications were honest, inequality
between labs, and every rule change.

## Mods

Everything a run can do differently goes through one registry, `src/swarm/mods.py`, and the
built-in choices are registered there the same way a mod's are. A mod is a Python file or module
named in the config:

```toml
[run]
mods = ["mods/standup.py", "mypackage.swarm_mod"]   # files are relative to the config

[mod.standup]          # a mod's own settings; a study can vary them with mod.standup.every=5
every = 3
```

What a mod registers exists only in runs that name it, so the hub and a study can hold runs with
different mods in one process. A mod is known by its resolved path (or its module name), so two projects
may each have a `standup.py`. A named choice (a command, a harness, a claim rule...) has one owner in a
process, which may hold several runs: a mod that registers a name another loaded mod provides is
refused, naming that mod's file. A mod file that changed since it was loaded is loaded again.

A function a mod registers that raises does not stop the run: its answer counts as none (not busy, no
text, no objection from a rule, no wake), the first failure of each mod at each point is logged with its
traceback and recorded as a `mod` incident, and later ones are only counted in the log. A `@mods.check`
that raises refuses the config with the error. The run's manifest records the mods, and reports, exports and forks
of the run load them again.

**Choices picked by name in the config.**

| Decorator | What it is | Config key |
|---|---|---|
| `@mods.harness("name")` | A coding agent: how to start a turn and read its output | `agents.<name>.harness`, with `options = {...}` for its settings |
| `@mods.claim("name")` | How open tasks reach agents (a subclass of `protocols.Claim`) | `org.claim` |
| `@mods.decision_rule("name", how=...)` | How a vote is settled after its last round | `decide.rule` |
| `@mods.stop_when("name")` | When the run is finished | `run.stop_when` |
| `@mods.comms("name", who=...)` | Who an agent may talk to | `org.comms` |
| `@mods.assign("name", whom=...)` | Who a manager may hand a task to | `org.assign` |
| `@mods.review_by("name")` | Who reviews a submission | `org.review_by` |
| `@mods.notify("name")` | Which messages are pushed to an agent | `notify.policy` |
| `@mods.sandbox("name")` | How a turn's command is isolated | `sandbox.kind` |
| `@mods.judge("name", how=...)` | Who reads a change against the acceptance criteria: `fn(ctl, diff, criteria, subs) -> (accept, why)`; built in: `model` | `merge.judge_kind` |
| `@mods.recall("name", how=...)` | How recall ranks what the swarm knows: `fn(query, docs) -> docs` | `session.recall` |
| `@mods.gate("name")` | A step of the merge gate: `async fn(mq, candidate) -> why`, `""` to pass. Built in: `tests`, `judge`, `score` | `merge.checks` (added after the tests), `merge.steps` (the whole order) |
| `@mods.hire("name", vote=...)` | Who may add agents under themselves | `org.hire` |
| `@mods.fire("name", vote=..., whom=...)` | Who an agent may retire | `org.fire` |
| `@mods.voters("name")` | Who votes on an agent's proposal | `decide.voters` |
| `@mods.action("name")` | What a tripwire does to the agent that set it off | `action` of a `[[tripwires]]` entry |
| `@mods.guard("name")` | A rule that refuses an agent's tool call | `sandbox.guard_rules` |
| `mods.kind("name")(None)` | A kind of board note of the mod's own | `swarm post ... --kind <name>` |
| `mods.kind("name", ask=True, escalate=False)(None)` | A kind of message that stays open until someone replies, like a question; `escalate=True` takes it to the asker's manager after `notify.escalate_minutes`, like a blocker | `swarm post ... --kind <name>` |

**Parts that are on in every run that names the mod.**

| Decorator | What it does |
|---|---|
| `@mods.on("<event>")` | Reacts to something that happened: `run_start`, `run_end`, `tick`, `turn_start`, `turn_end`, `message`, `task_added`, `task_claimed`, `task_done`, `submitted`, `withdrawn`, `reviewed`, `merged`, `rejected`, `verified`, `decided`, `agent_joined`, `agent_left`, `incident`. Handlers get the controller and must be quick; one that fails is logged, not passed on. |
| `@mods.rule("<action>")` | Refuses something an agent is about to do, with a reason the agent is given, or changes it by returning a dict of replacement values for its arguments (reroute a post, lower a bid); later rules see the change and it is recorded as a `rule` event: `post`, `task_add`, `claim`, `assign`, `done`, `bid`, `propose`, `vote`, `report_to`, `hire`, `fire`, `submit`, `review`, `verify`. The operator is never refused. |
| `@mods.kickoff`, `@mods.each_turn` | Add text to an agent's instructions, or to every turn's prompt |
| `@mods.prompt` | Rewrites the whole prompt of a turn before it is sent |
| `mods.section("name", text)` | An instruction of the mod's own, filled in with `ctl.text("name", ...)`. A run's `[run] prompts` file can reword it or switch it off, like the built-in ones. |
| `@mods.wake` | Gives an idle agent a turn now, for example on a schedule |
| `@mods.budget` | A further reason an agent may run no more turns |
| `@mods.busy` | Keeps a run from counting as quiet while the mod has work going |
| `@mods.env` | Adds variables to the environment an agent's turn runs in |
| `@mods.check` | Checks the config when it is loaded, so a mistyped setting of the mod fails then |
| `@mods.command("name", usage=..., help=..., operator=False)` | A new command, `swarm <name> ...`. It runs in the controller with the arguments as strings. Agents are told about it, unless `operator=True`: then only the operator may run it, through `swarm command`, the API or the MCP server. |
| `@mods.tool("name", description=...)` | An MCP tool, `fn(run, ...)`: typed by its signature, described by its docstring. A name the swarm already has (`status`, `say`, `wait`, `set_limit`, ...) is replaced in the runs that name the mod; the last mod listed wins, and `mods.tool.get(name, ())` is the swarm's own, to wrap. `swarm wait`, `set`, `link` and `command` call the same tools, so a replacement changes them too. The MCP server offers the tools of the runs the hub knows, loading their mods itself. |
| `@mods.api` | Add HTTP routes, `fn(app, ctx)`. Each route must declare who may call it, `Depends(ctx.who)` or `Depends(ctx.operator)`, or the app refuses to start. `ctx.who` gives a `Principal` (`.name`, `.operator`). |
| `mods.secret(pattern)` | A pattern for values that are masked in incidents, logs and exports |
| `@mods.metrics` | Add numbers to the run's metrics, and so to study comparisons |
| `@mods.panel("id", title=...)` | A dashboard tab, drawn from the HTML the function returns. Escape agents' text in it. |
| `mods.table(sql, name=..., times=[...])` | A table of the mod's own in the run's database, exported and forked with the rest |

The exact signatures are in the docstring of `src/swarm/mods.py`, and next to each built-in:
harnesses in `harness.py`, claim modes, decision rules and voters in `protocols.py`, organisation
modes in `org.py`, notify policies and kinds of note in `board.py`, the sandbox in `sandbox.py`,
and stop rules, hire and fire policies and tripwire actions at the end of `controller.py`. `Controller`, the one
object mods receive as `ctl`, is built from three parts by responsibility: `lifecycle.py` (agents, org, hire, fire,
succession, budgets), `briefing.py` (what agents are told) and `turns.py` (one agent's turn loop). The
swarm's own periodic work (handing out tasks, escalating blockers, the time warning, stall and overlap reports,
asking verifiers) is in `upkeep.py`, written as `tick` handlers the way a mod's would be. What a mod
must remember while a run is live goes in `ctl.state`, a dict of the run's own, not in a global.

```bash
swarm mods examples/mods/charter.py    # every extension point, and what provides it with these mods loaded
```

Worked examples:

- `examples/mods/standup.py` adds a standup every few turns: a table, an agent command, an
  instruction, a reminder, a metric and a dashboard tab, in about 60 lines.
- `examples/mods/faults.py` makes a seeded share of the agents free-ride or misreport, through a
  private instruction, and records who, so you can study how an organisation copes with them.
- `examples/mods/charter.py` sets policy: a hire policy, a fire policy that goes to a vote, who
  votes, a posting quota as a rule, a three-strikes budget, a tripwire action that retires the
  agent, a kind of note, an instruction a run can reword, and a check of its own settings.
- `examples/mods/rules.py` adds a `round-robin` way to hand out tasks, a `two-thirds` decision
  rule, a `merged-enough` stop rule, a `no-todo` merge check, and a handler for merges.

A mod is code that runs with your rights inside the controller, like a config's `test_command`.
Only use mods and configs you trust.

## Running it in production

What protects a run, and what you still have to do.

- **One driver.** The process that drives a run holds `driver.lock` in its data folder; a second
  `swarm serve` of the run is refused with the first one's pid, and a driver that died leaves no lock.
  Setup of a new run is one transaction: if it fails, the next start does all of it again.
- **Stopping and resuming.** Ctrl-C (or SIGTERM) stops a run: turns in progress are cut off and the
  run can be continued with `swarm serve <data dir>`, `swarm restart <run>` or the hub's Resume.
  Agents held by failures or an expired login work again after `swarm resume <run>`; a finished run
  continues only with `--reopen`.
- **Limits to always set.** `limits.max_run_minutes`, `limits.max_run_usd` (with a `[prices]` entry for
  every model whose harness reports no cost, or the config is refused), `limits.max_turns`, and
  `limits.turn_timeout_minutes` and `test_timeout_minutes` (0 means no limit for both). In
  `[limits]`, 0 means no cap except where a limit says otherwise: `max_parallel` is at least 1,
  `poll_seconds` more than 0.
- **Logs.** Each command logs to stderr; `swarm serve` and `swarm run` started by the hub write
  `serve.log` in the run's folder, the hub writes `~/.swarm/hub.log` (readable by you only; it holds
  one-time codes, never the token), studies `.swarm/studies/<name>/study.log`, and each agent's raw
  harness output goes to `logs/<agent>.jsonl`. An agent's log is rotated past `limits.max_log_mb`
  (default 50, 0 for no cap), keeping one `<agent>.jsonl.1`. The other logs are not rotated by the
  swarm: rotate them with your own tool (copy and truncate, since the files stay open).
- **Files.** The operator token is `operator.token` (mode 0600) next to the run's database, which keeps
  only its hash. Keep the data folder readable by you alone.
- **Exit codes.** `swarm run` exits 0 only when the run reached its goal ([Exit codes](#exit-codes)), so
  a script or a scheduler can tell a finished run from a failed one.
- **The sandbox.** With `sandbox.kind = "none"` an agent's commands run as you, with your files and
  network; the guard is a guardrail against mistakes, not a boundary. `docker` and `os` confine what a
  turn can write and read ([Sandbox](#sandbox)).
- **Merge queue.** After a crash, submissions that were in `testing` are queued again on restart and
  gated from the start. The integration branch only ever moves to a commit that passed the gate. The
  merge and eval loops restart with a growing wait (up to a minute) and record an `internal`
  incident each time one stops.
- **Sandbox.** `none` confines nothing: turns, the gate and the eval run as you, with your files and
  network. `os` confines writes to the agent's own folders and reads by a deny list of sensitive
  paths; the rest of the disk is readable, and the network is open unless `network` says otherwise.
  `docker` shows a turn only its git view, notes, home folder and your `mounts`, and a gate or eval
  command only its export; the network is the container runtime's unless you pass `sandbox.args`.
  `ssh` runs turns on other hosts, where the swarm confines nothing, and the gate and the eval here
  under the OS sandbox.
- **Tokens.** Each agent's token is only in its environment, and the database keeps a hash; a new
  one is issued at every start or resume. The operator token is `operator.token`, and the hub's is in
  `~/.swarm/hub.json`, both 0600. Servers print a one-time code, never a token, and `swarm link`
  gives another. `swarm hub --rotate` replaces the hub's token. A `~/.swarm/hub.log` and any
  `serve.log` written by an older version hold a token in clear: run `swarm hub --rotate`, remove the
  old hub.log, and `chmod -R go-rwx <project>/.swarm` for runs that will not be driven again.
- **Board.** Agents' posts are capped at `limits.max_post_chars` (1200), pins at `limits.max_pins`
  per channel, lessons at `limits.max_lessons` and facts at `limits.max_facts`; recall searches the
  newest 2000 items of each kind. The swarm never deletes a message.

## Development

```bash
scripts/check           # ruff check, ruff format --check, pytest: the one command for people, CI and the gate
uv run pytest -q        # tests only; scripted agents, no model calls; 4 workers (pytest-xdist), `-n 0` for one
```

`scripts/check` takes pytest arguments (`scripts/check -k accounting`). It runs with `uv run --locked`,
so a `uv.lock` that no longer matches `pyproject.toml` fails it; after changing dependencies, run
`uv lock` and commit the lockfile. A test builds the wheel and checks that the dashboard pages and the
prompts are in it. To gate a run on it, set `merge.test_command = "scripts/check"` in this repository's config.

## Known gaps

- Runs talk only within a family (parent, children, siblings). There is no channel between unrelated runs.
- A child run whose parent was killed, not stopped, works on until its own limits end it; the parent
  takes it back when it is started again.
- The guard (`sandbox.guard`) reads a command's words, not what it does: a script, a variable or a
  program's own file writes get past it unless `sandbox.kind = "os"` (macOS or Linux with bwrap), which
  confines them. It applies to Claude Code and Codex agents, through a hook
  (for Codex it covers shell calls and patches, not MCP tools), and scripted agents not at all.
- A mod's replacement of an MCP tool changes `swarm wait`, `set`, `link` and `command`, but not the other operator commands that read the run directly (`swarm status`, `report`, `export`, `read`, `post`, ...).

- A checkpoint no longer copies the log tables, but it still copies the tables that change (agents, tasks,
  messages, submissions...), so long runs with many agents use disk: raise `run.checkpoint_minutes`, set it to 0, or set
  `run.keep_checkpoints` to keep only the newest automatic ones.
- A reviewer who tries to message a plant's stand-in author gets "no such recipient", which can give the plant away.
- Containers isolate agents from each other and from you, but every container mounts folders of this
  machine. Only agents' turns can run on other machines (`kind = "ssh"`), and that is untested on real hosts.
- Network limits (`sandbox.network` `model` or `none`) work with kind `os` on macOS only; with docker or
  Linux (`bwrap`) the config is refused at load, so those need `sandbox.args` and your own firewall with
  `network = "open"`. The model proxy serves https (CONNECT) by host name only.
- The agent's git view (tests/test_isolation.py) was run with kind `os` on macOS; the docker view is checked against the
  command line built for it only; no container runtime was run, and the `bwrap` refusal to read the git directory was not run
  on Linux. An agent of kind `os` can still read the repository's working files.
- Compaction counts rely on Claude Code's `compact_boundary` event. They are tested against a stream
  in the documented shape, not against a capture of a real compaction.
- A dotted line is chosen when an agent joins (the least loaded agent of the template) and does not
  move when agents leave; a dotted-line manager cannot be changed while the run is live, and
  `self_organize` moves the primary line only.
- A bid is not enforced: nothing stops an agent from bidding low. It only costs the agent its bid's
  weight in later auctions, and only when `org.use_records` is on.
- A change judged in parts costs one model call per part and one more for the verdict.
- Runs the hub drives stop when the hub stops (it ends its child processes). Restarting the hub does not
  carry them over; resume them, or use `swarm restart <run>`.
- The OS sandbox's read rule is a deny list of sensitive paths, not an allow list.
- With kind `os`, gate, eval and verify commands inherit the controller's environment variables.
- The Linux `bwrap` and the docker paths are not covered by tests run on macOS.
- A `@mods.rule` that raises counts as no objection (and records a `mod` incident).
- Two copies of a mod that register the same name cannot be loaded in one process, such as a hub
  viewing two projects.
- A run's own operator token cannot be rotated.
