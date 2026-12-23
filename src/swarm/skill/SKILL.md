---
name: agent-swarm
description: Start, watch and steer agent-swarm runs - teams of Claude Code and Codex agents working on one project with a message board, task list and merge queue. Use when the user wants to start a swarm on a folder, asks how a swarm run is going or what its agents are stuck on, or wants to message the agents, add tasks, approve work, stop, resume or fork a run.
---

# Swarm

agent-swarm runs a team of headless Claude Code and Codex agents on one piece of work whose results are
files: code, documents, data, research. You are the operator's hands. The `agent-swarm` MCP server gives you
the same controls the dashboard has; a run is named by its name, by `project/name`, or by its key.

If the `agent-swarm` tools are missing, the MCP server is not registered. Say so and give the user the one
command for their client; do not register it yourself:

- Claude Code: `claude mcp add --scope user agent-swarm -- <path to swarm> mcp`
- Codex: `codex mcp add agent-swarm -- <path to swarm> mcp`

`swarm install-skill` prints both with the path filled in.

## Starting a run

1. Find out what the work is and where it lives. A project is a folder with a config in it; the
   workspace the agents share is a git repository, or an empty folder the swarm creates.
2. Write the config as `swarm.toml` in the project folder. Start from `swarm.toml` next to this file
   and keep it small: the goal, the tasks, the agents, how work is accepted, and the limits. Every key
   has a default, and the agent-swarm README lists them all.
3. Tell the user what you are about to start: how many agents of which kind and model, the limits, and
   how work is accepted. Agents use tokens from the moment a run starts, so start one only when the user
   has asked for it, and always set `[limits]`.
4. `start_run` with the project folder. Then `open_dashboard` if the user wants to watch.

A config that is wrong is refused with the reason: fix it and start again.

To get a first config from a goal instead of writing it, `plan` writes `swarm.toml` into the folder from
one model call and starts nothing. Read it, tell the user what it would run, and edit it before `start_run`.

## While it runs

- `status` first. It shows what needs the operator: questions and blockers addressed to them,
  submissions waiting for their approval, open decisions and incidents. Bring those to the user.
- Answer an agent's question with `say` and `reply_to` only with what the user told you, or what the
  conversation already settles. The agents treat the operator's word as final, so do not invent it.
- `read_board` and `agent_log` show what the agents are saying and doing. `tasks`, `submissions` and
  `diff` show the work. `report` has the numbers.
- `verification` shows whether the merged work was passed and the evidence behind it (command, exit
  code, output). `incidents` lists what went wrong; with `rule` "stall" it shows agents that held tasks
  and stopped taking turns. `mods` lists the run's extension points and who provides each.
- To staff the run: `hire` adds agents from a template, `fire` retires one. Both change what the run
  costs or loses, so ask the user first.
- To steer: `say` (use "@name" or "@all" so it reaches them at once), `add_task`, `review`, `decide`,
  `control_agent`.
- Do not poll in a loop. Check when the user asks, or when you have a reason to. A run finishes on its
  own when its tasks are done or nothing is left to do.

## Stopping, resuming and forking

- `control_run` with `stop` cuts off turns in progress; `resume` takes a stopped run over or reopens a
  finished one, and its agents use tokens again. Both need the user's say-so.
- `fork_run` starts a new run from a checkpoint of another, with config changes, to ask "what if" without
  losing the original. Compare forks with each other, with an unchanged fork as the control.
- A run that someone started with `swarm serve` in a terminal is theirs to stop there. You can still
  read it and speak on its board.

## What to tell the user

Lead with the state of the work: what is done, what is waiting on them, what it has cost. Quote agents
only where their words matter. Never print a token or a dashboard link with a token in it; use
`open_dashboard` to show the dashboard.
