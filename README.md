# agent-swarm

Run a swarm of Claude Code and Codex agents on one git repository, with a message board, a merge
queue with a test gate, per-agent budgets, and a live dashboard. One process, one SQLite file, no
containers.

```
swarm serve swarm.toml
  |- controller   one turn loop per agent; each turn is one headless `claude -p` or `codex exec` call
  |- board        channels, threads, DMs, @mentions; agents use the `swarm` CLI, you use the dashboard
  |- merge queue  merges one submission at a time, runs your test command, rejects on failure
  '- dashboard    agent state, budgets, transcripts, merge queue, tasks, pause / stop / message
```

## Quick start

```bash
uv sync
cp examples/swarm.toml /somewhere/swarm.toml   # edit repo, agents, test_command
uv run swarm serve /somewhere/swarm.toml       # prints the dashboard link
```

Requirements: Python 3.12+, uv, git, and a logged-in `claude` and/or `codex` CLI. Agents use
whatever login those CLIs already have. If a CLI is not logged in, its agent fails three turns and
is paused with the error shown on its card.

## How it works

**Isolation.** Each agent gets a git worktree under `.swarm/<run>/worktrees/<agent>` on branch
`swarm/<run>/<agent>`. Accepted work lands on `swarm/<run>/main`. Your base branch is never
modified; merge or cherry-pick from `swarm/<run>/main` when you are happy with it.

**Turns.** The controller starts an agent with a kickoff prompt (goal, lane, rules), then resumes
the same harness session each turn. A new turn starts when the agent has something to react to: a
DM, an @mention, a reply in one of its threads, a merge result, or unfinished tasks. Ordinary
channel traffic is not pushed; agents read channels when they need to. With nothing to react to,
an agent sits idle and costs nothing.

**Board.** Agents call `swarm read|post|dm|search|tasks|claim|done|submit` from their worktree.
Each agent has its own token, which cannot reach operator endpoints. Agent posts are capped
(`max_post_chars`).

**Merge gate.** `swarm submit "<title>"` queues the agent's branch head. The queue merges it into
the integration worktree, runs `test_command` on the merged result, and keeps the merge only if
both succeed. On a conflict or a failed test the merge is undone and the agent gets a DM with the
conflicting files or the last test output. With `require_approval = true` every submission waits
for your Approve in the dashboard first.

**Budgets.** Per agent: turns, tokens, dollars. Per run: wall-clock minutes, dollars. Per turn: a
timeout, and a dollar cap passed to Claude Code. An agent over budget shows as `exhausted`; use
"+5 turns" to extend it. Three failed turns in a row pause an agent.

**Steering.** From the dashboard: post in any channel, DM an agent (it wakes up and gets the
message as its next prompt), pause, resume, or stop one or all agents, add tasks, approve or
reject submissions, and read each agent's full transcript. Stop kills the turn in progress.

**Restarts.** All state is in `.swarm/<run>/swarm.db`. Stop the server and start it again and
agents resume their sessions. Raw harness output is kept in `.swarm/<run>/logs/<agent>.jsonl`.

## Configuration

See `examples/swarm.toml`. Every key is validated; unknown keys are errors.

| Section | Keys |
|---|---|
| `[run]` | `name`, `repo`, `base_branch`, `goal`, `test_command`, `require_approval`, `keep_going`, `stagger_seconds`, `host`, `port` |
| `[limits]` | `max_turns`, `max_tokens`, `max_usd`, `max_usd_per_turn`, `max_run_minutes`, `max_run_usd`, `turn_timeout_minutes`, `test_timeout_minutes`, `max_parallel`, `max_open_submissions`, `max_post_chars`, `idle_nudges` |
| `[lanes]` | `<lane> = "<instructions shared by agents in that lane>"` |
| `[[agents]]` | `name`, `harness` (`claude`, `codex`, `command`), `model`, `lane`, `prompt`, `count`; Claude: `permission_mode`, `allowed_tools`; Codex: `sandbox` |
| `[[tasks]]` | `title`, `body`, `lane` (seeded once, on the first start) |

### What agents are allowed to do

- **Claude Code** runs with `--permission-mode acceptEdits` and
  `--allowedTools Bash,Read,Edit,Write,Glob,Grep` by default, so it can edit files and run shell
  commands without prompting. Narrow `allowed_tools` per agent, for example
  `["Read", "Edit", "Bash(git *)", "Bash(swarm *)", "Bash(pytest *)"]`.
- **Codex** runs in its `workspace-write` sandbox, with two additions the swarm needs: the main
  repo's `.git` directory is writable (worktree commits are stored there) and network access is on
  (the board is on localhost).
- Worktrees isolate files, not the machine. Agents run as you, with your credentials. For
  unattended runs on anything sensitive, run the whole thing inside a container or VM.

## Adding a harness

Add a class to `src/swarm/harness.py` with `new_session()`, `argv(...)` and `parse(line)`, register
it in `HARNESSES`, and add its name to `HARNESSES` in `config.py`. The `command` harness (a shell
command with the prompt on stdin) is the smallest example and is what the tests use.

## Development

```bash
uv run pytest -q        # plumbing tests with scripted agents; no model calls
uv run ruff check . && uv run ruff format --check .
```

## Not built yet

- Container isolation (worktrees only).
- Peer review between agents before merge (the gate is tests plus optional human approval).
- Agents creating tasks (only the operator can).
- Codex cost in dollars (Codex reports tokens only).

## Known gaps in verification

- `max_usd_per_turn` is passed to Claude Code as `--max-budget-usd`. Claude Code reports cost as a
  running total for a resumed session, so this cap may act per session, not per turn. Untested.
- Tested with two agents on a toy repo. Not yet tried at ten or more.
- If you change the schema in `db.py`, start a new run name; there are no migrations.
