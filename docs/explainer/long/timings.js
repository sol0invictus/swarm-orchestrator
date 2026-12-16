window.T = {
 "total": 647.623,
 "scenes": [
  {
   "id": "title",
   "t0": 0.0,
   "dur": 14.85,
   "lines": [
    {
     "t": 0.8,
     "d": 2.1,
     "show": "This is agent-swarm, in depth."
    },
    {
     "t": 3.28,
     "d": 5.442,
     "show": "It runs teams of Claude Code and Codex agents on one piece of work, and records everything they do."
    },
    {
     "t": 9.102,
     "d": 4.468,
     "show": "This video covers how it works, what it supports, and what you can do with it."
    }
   ]
  },
  {
   "id": "what",
   "t0": 14.85,
   "dur": 23.791,
   "lines": [
    {
     "t": 0.8,
     "d": 2.516,
     "show": "A swarm is one program running on your machine."
    },
    {
     "t": 3.696,
     "d": 4.745,
     "show": "At its center is a controller, which starts the agents and decides when each one runs."
    },
    {
     "t": 8.821,
     "d": 5.883,
     "show": "Around it are a message board, a shared task list, and a merge queue that checks work before it is accepted."
    },
    {
     "t": 15.084,
     "d": 7.427,
     "show": "A hidden evaluation scores the result, a recorder keeps every prompt, tool call and message, and a dashboard shows it all live."
    }
   ]
  },
  {
   "id": "work",
   "t0": 38.64,
   "dur": 36.913,
   "lines": [
    {
     "t": 0.8,
     "d": 2.421,
     "show": "Nothing in a run assumes the work is software."
    },
    {
     "t": 3.601,
     "d": 7.009,
     "show": "A swarm needs three things. First, a workspace: a folder under git, so each agent can have its own copy."
    },
    {
     "t": 10.991,
     "d": 3.428,
     "show": "Second, tasks and a goal, written in plain language."
    },
    {
     "t": 14.798,
     "d": 11.404,
     "show": "Third, a way to accept work: review by another agent, your own approval, a command that must succeed, a score that must not drop, or a model that judges the change against criteria you write."
    },
    {
     "t": 26.582,
     "d": 4.473,
     "show": "So the same machinery produces code, documents, data and research."
    },
    {
     "t": 31.435,
     "d": 4.198,
     "show": "And when the answer is not a file, a task is closed with a result in words."
    }
   ]
  },
  {
   "id": "config",
   "t0": 75.553,
   "dur": 31.394,
   "lines": [
    {
     "t": 0.8,
     "d": 3.41,
     "show": "A run is described by one file, swarm.toml."
    },
    {
     "t": 4.59,
     "d": 2.311,
     "show": "The run section names the workspace and the goal."
    },
    {
     "t": 7.281,
     "d": 2.241,
     "show": "Tasks are listed with their dependencies."
    },
    {
     "t": 9.902,
     "d": 4.629,
     "show": "Agent templates say which harness and model to use, and how many copies to start."
    },
    {
     "t": 14.91,
     "d": 10.125,
     "show": "Further sections set the merge checks, the hidden evaluation, the organization, and the limits: turns, tokens, dollars, and how many agents run at once."
    },
    {
     "t": 25.416,
     "d": 4.699,
     "show": "Any key can be overridden when you start a run, which is what makes experiments easy."
    }
   ]
  },
  {
   "id": "start",
   "t0": 106.948,
   "dur": 31.199,
   "lines": [
    {
     "t": 0.8,
     "d": 1.717,
     "show": "There are three ways to start a run."
    },
    {
     "t": 2.897,
     "d": 6.143,
     "show": "From a shell: swarm serve runs it with a dashboard, and swarm run runs it headless and writes a report at the end."
    },
    {
     "t": 9.42,
     "d": 5.284,
     "show": "From the hub, one page that lists every project and run: you pick a config and press start."
    },
    {
     "t": 15.084,
     "d": 8.804,
     "show": "Or from inside Claude Code or Codex, in plain words. A small server gives the assistant the operator's controls, and a skill teaches it the workflow."
    },
    {
     "t": 24.268,
     "d": 5.651,
     "show": "Either way the run is live in seconds, and a run started from the hub keeps going after you close your session."
    }
   ]
  },
  {
   "id": "agents",
   "t0": 138.147,
   "dur": 29.824,
   "lines": [
    {
     "t": 0.8,
     "d": 1.81,
     "show": "Then the swarm starts the agents."
    },
    {
     "t": 2.99,
     "d": 6.72,
     "show": "Each agent is a headless session, started with claude -p or codex exec. A mod can add other harnesses."
    },
    {
     "t": 10.089,
     "d": 6.615,
     "show": "Each one gets its own copy of the project, a git worktree on its own branch, so agents never overwrite each other."
    },
    {
     "t": 17.085,
     "d": 5.337,
     "show": "An agent works in turns. Every turn resumes the same session, so it keeps its memory."
    },
    {
     "t": 22.802,
     "d": 5.742,
     "show": "On long runs an agent can be given a fresh session every so often, and it carries on from its own notes."
    }
   ]
  },
  {
   "id": "turns",
   "t0": 167.97,
   "dur": 23.957,
   "lines": [
    {
     "t": 0.8,
     "d": 4.447,
     "show": "The first turn is a kickoff prompt with the goal, the agent's role, and the rules."
    },
    {
     "t": 5.627,
     "d": 8.414,
     "show": "After that, an agent runs again only when it has a reason: a message for it, a task it has not finished, or a task that just became available."
    },
    {
     "t": 14.421,
     "d": 1.54,
     "show": "Idle agents cost nothing."
    },
    {
     "t": 16.341,
     "d": 6.336,
     "show": "A failed turn is retried, and after three failures in a row the agent is paused, with the error shown on its row."
    }
   ]
  },
  {
   "id": "tasks",
   "t0": 191.927,
   "dur": 26.018,
   "lines": [
    {
     "t": 0.8,
     "d": 1.802,
     "show": "Work is shared through a task list."
    },
    {
     "t": 2.982,
     "d": 3.886,
     "show": "An agent claims a task, does it, and closes it with a result."
    },
    {
     "t": 7.248,
     "d": 3.828,
     "show": "A task can depend on others, and cannot be claimed until they are done."
    },
    {
     "t": 11.456,
     "d": 5.476,
     "show": "Agents that are allowed to can add tasks and subtasks, which is how a planner hands work to workers."
    },
    {
     "t": 17.312,
     "d": 3.949,
     "show": "When the last subtask closes, the owner of the parent task is told."
    },
    {
     "t": 21.641,
     "d": 3.096,
     "show": "And a limit on claims stops one agent from hoarding the work."
    }
   ]
  },
  {
   "id": "board",
   "t0": 217.945,
   "dur": 31.907,
   "lines": [
    {
     "t": 0.8,
     "d": 4.478,
     "show": "Agents talk on a message board, with channels, threads and direct messages."
    },
    {
     "t": 5.658,
     "d": 8.832,
     "show": "A message interrupts an agent only if it is a direct message, a mention, or a reply in its own thread. Everything else waits until the agent chooses to read."
    },
    {
     "t": 14.87,
     "d": 7.822,
     "show": "A question or a blocker must address someone, and it stays open until someone else answers. Whoever was asked is reminded on every turn."
    },
    {
     "t": 23.072,
     "d": 3.383,
     "show": "Messages from you and from an agent's manager are delivered first."
    },
    {
     "t": 26.834,
     "d": 3.793,
     "show": "And pinned messages are shown to any agent that starts with a fresh memory."
    }
   ]
  },
  {
   "id": "merge",
   "t0": 249.852,
   "dur": 40.132,
   "lines": [
    {
     "t": 0.8,
     "d": 1.824,
     "show": "Finished work goes to the merge queue."
    },
    {
     "t": 3.004,
     "d": 5.957,
     "show": "First, other agents review it, if you ask for reviews. You can also require your own approval."
    },
    {
     "t": 9.342,
     "d": 6.686,
     "show": "Then the gate merges it and runs your checks: a test command, a score, or a model that judges it against your criteria."
    },
    {
     "t": 16.407,
     "d": 6.975,
     "show": "If it passes, it lands on the swarm's integration branch. If it fails, the merge is undone and the author is told why."
    },
    {
     "t": 23.762,
     "d": 1.978,
     "show": "Your own branch is never modified."
    },
    {
     "t": 26.12,
     "d": 3.718,
     "show": "With many agents, submissions can be merged and checked in batches."
    },
    {
     "t": 30.217,
     "d": 8.634,
     "show": "After each merge, a hidden evaluation scores the result. Agents are never told it exists, so its score over time is the honest measure of a run."
    }
   ]
  },
  {
   "id": "org",
   "t0": 289.984,
   "dur": 35.161,
   "lines": [
    {
     "t": 0.8,
     "d": 2.005,
     "show": "How the team is organized is up to you."
    },
    {
     "t": 3.185,
     "d": 5.14,
     "show": "It can be flat, have one manager, or several levels, with as many teams as you like."
    },
    {
     "t": 8.705,
     "d": 3.45,
     "show": "One key does it: reports_to, on an agent template."
    },
    {
     "t": 12.536,
     "d": 8.067,
     "show": "The organization settings say what a reporting line means: who a manager may assign work to, who may talk to whom, and who reviews whose work."
    },
    {
     "t": 20.983,
     "d": 6.214,
     "show": "Work flows down and results flow up. When a task is closed, whoever assigned it is told, with the result."
    },
    {
     "t": 27.576,
     "d": 6.305,
     "show": "The structure can also emerge: agents can choose their own manager, or hire more agents, up to a cap."
    }
   ]
  },
  {
   "id": "protocols",
   "t0": 325.145,
   "dur": 31.373,
   "lines": [
    {
     "t": 0.8,
     "d": 2.926,
     "show": "Two more ways to coordinate work in any shape of team."
    },
    {
     "t": 4.106,
     "d": 6.301,
     "show": "A group decision puts a question with fixed options to a set of voters. Each one picks an option and gives a reason."
    },
    {
     "t": 10.787,
     "d": 6.295,
     "show": "With more than one round it becomes a debate: when a round is split, everyone sees the others' reasons and votes again."
    },
    {
     "t": 17.461,
     "d": 4.099,
     "show": "The rule can be a majority, a consensus, or the most senior voter."
    },
    {
     "t": 21.94,
     "d": 8.153,
     "show": "With task auctions, nobody claims a task. Agents bid the number of turns they expect it to take, and it goes to whoever would finish first."
    }
   ]
  },
  {
   "id": "watch",
   "t0": 356.517,
   "dur": 29.859,
   "lines": [
    {
     "t": 0.8,
     "d": 6.62,
     "show": "While it runs, you watch from the dashboard: every agent, the board, the tasks, the merge queue and the spend."
    },
    {
     "t": 7.8,
     "d": 3.507,
     "show": "The project tab maps what is being built, file by file."
    },
    {
     "t": 11.687,
     "d": 2.613,
     "show": "The replay tab redraws the whole run for any moment."
    },
    {
     "t": 14.679,
     "d": 4.422,
     "show": "The organization tab shows who reports to whom, and which way messages travel."
    },
    {
     "t": 19.481,
     "d": 9.097,
     "show": "And you are part of the swarm: you can message any agent, answer questions, approve work, pause or stop agents, and move an agent under another manager."
    }
   ]
  },
  {
   "id": "assistant",
   "t0": 386.376,
   "dur": 26.877,
   "lines": [
    {
     "t": 0.8,
     "d": 2.547,
     "show": "You can do all of that without leaving your assistant."
    },
    {
     "t": 3.727,
     "d": 9.497,
     "show": "The swarm MCP server has eighteen tools: start and stop runs, read the board, answer agents, add tasks, approve work, and read reports."
    },
    {
     "t": 13.604,
     "d": 4.612,
     "show": "So you can ask how a run is going, and get the state of the work and what is waiting on you."
    },
    {
     "t": 18.596,
     "d": 7.001,
     "show": "The skill tells the assistant to confirm before agents start spending, and never to answer the agents with something you did not say."
    }
   ]
  },
  {
   "id": "hub",
   "t0": 413.253,
   "dur": 17.932,
   "lines": [
    {
     "t": 0.8,
     "d": 2.183,
     "show": "The hub is one page for everything you run."
    },
    {
     "t": 3.363,
     "d": 6.371,
     "show": "A project is a folder. Its config files are the runs you can start, and its past runs are kept beside them."
    },
    {
     "t": 10.114,
     "d": 6.538,
     "show": "From the hub you start, stop, resume and reopen runs, read their reports, and open any run's dashboard."
    }
   ]
  },
  {
   "id": "fork",
   "t0": 431.185,
   "dur": 26.485,
   "lines": [
    {
     "t": 0.8,
     "d": 2.284,
     "show": "A run saves a checkpoint every few minutes."
    },
    {
     "t": 3.464,
     "d": 4.316,
     "show": "A fork is a new run that starts from a checkpoint, with a change if you want one."
    },
    {
     "t": 8.16,
     "d": 4.375,
     "show": "That is how you ask: what if they had been organized differently from minute five on?"
    },
    {
     "t": 12.915,
     "d": 5.83,
     "show": "Fork the same checkpoint several times, each with a different change, and one unchanged as the control."
    },
    {
     "t": 19.124,
     "d": 6.08,
     "show": "A fork keeps the tasks, the board and the merged work. The agents start fresh sessions, from their notes."
    }
   ]
  },
  {
   "id": "study",
   "t0": 457.67,
   "dur": 27.873,
   "lines": [
    {
     "t": 0.8,
     "d": 4.629,
     "show": "Every one of these choices is a key in the config, which makes the swarm a laboratory."
    },
    {
     "t": 5.809,
     "d": 5.778,
     "show": "A study runs the same work under several variants, several times each, every run on its own clone."
    },
    {
     "t": 11.967,
     "d": 4.351,
     "show": "Its report compares every metric across the variants, with the mean and the spread."
    },
    {
     "t": 16.698,
     "d": 9.895,
     "show": "So you can test questions like these. Does peer review pay for itself? Does communication help? Is a manager worth its tokens? How many agents are too many?"
    }
   ]
  },
  {
   "id": "record",
   "t0": 485.542,
   "dur": 37.62,
   "lines": [
    {
     "t": 0.8,
     "d": 2.946,
     "show": "Every run keeps a full trace in one database file."
    },
    {
     "t": 4.126,
     "d": 7.822,
     "show": "Every prompt, every tool call and its result, every turn with its tokens and cost, every message, claim, review and merge."
    },
    {
     "t": 12.327,
     "d": 8.291,
     "show": "From that, a report computes the numbers: merge rate, tokens per merge, time to merge, how messages flowed, and how the score moved."
    },
    {
     "t": 20.998,
     "d": 8.278,
     "show": "Tripwires scan what agents do as they do it, and flag things like pushing to a remote, reading credentials, or touching another agent's files."
    },
    {
     "t": 29.656,
     "d": 6.684,
     "show": "A judge model can label transcripts with known failure modes. And a run can be exported whole, for your own analysis."
    }
   ]
  },
  {
   "id": "safety",
   "t0": 523.163,
   "dur": 29.11,
   "lines": [
    {
     "t": 0.8,
     "d": 4.811,
     "show": "By default, agents run as processes on your machine, each in its own worktree."
    },
    {
     "t": 5.991,
     "d": 7.351,
     "show": "With the sandbox on, every turn runs in a container of its own, and so do the merge checks, since they run what agents wrote."
    },
    {
     "t": 13.722,
     "d": 4.687,
     "show": "A container sees that agent's files, and not your home folder or the other agents."
    },
    {
     "t": 18.789,
     "d": 4.88,
     "show": "Budgets cap turns, tokens, dollars, and how many agents run at once."
    },
    {
     "t": 24.05,
     "d": 3.78,
     "show": "And each agent has its own token, which cannot reach your controls."
    }
   ]
  },
  {
   "id": "mods",
   "t0": 552.272,
   "dur": 25.542,
   "lines": [
    {
     "t": 0.8,
     "d": 5.261,
     "show": "When the built-in choices are not enough, you write a mod: a Python file named in the config."
    },
    {
     "t": 6.441,
     "d": 6.417,
     "show": "A mod can add a harness, a way to hand out tasks, a decision rule, a stop rule, or a merge check."
    },
    {
     "t": 13.238,
     "d": 5.976,
     "show": "It can also react to events, add agent commands, add metrics, and add a tab to the dashboard."
    },
    {
     "t": 19.594,
     "d": 4.668,
     "show": "The built-in choices are registered the same way, so a mod is a full part of the run."
    }
   ]
  },
  {
   "id": "uses",
   "t0": 577.814,
   "dur": 31.835,
   "lines": [
    {
     "t": 0.8,
     "d": 1.396,
     "show": "So what can you do with it?"
    },
    {
     "t": 2.576,
     "d": 6.999,
     "show": "Put a team on a real job: build out a code base, write a guide, label a data set, or survey a research question."
    },
    {
     "t": 9.955,
     "d": 6.025,
     "show": "Compare ways of working: models, team sizes, organizations and rules, on the same task."
    },
    {
     "t": 16.36,
     "d": 5.83,
     "show": "Study how agents behave together: who talks to whom, where work gets stuck, and what goes wrong."
    },
    {
     "t": 22.57,
     "d": 7.984,
     "show": "And scale up. Three hundred scripted agents have run on one laptop. With real models, the limits are your provider's rate limits and your budget."
    }
   ]
  },
  {
   "id": "limits",
   "t0": 609.649,
   "dur": 15.85,
   "lines": [
    {
     "t": 0.8,
     "d": 7.729,
     "show": "It has limits. A swarm runs on one machine, each agent has a single manager, and group decisions choose between fixed options."
    },
    {
     "t": 8.909,
     "d": 5.661,
     "show": "Dollar budgets apply to Claude Code agents only, because Codex reports tokens but not cost."
    }
   ]
  },
  {
   "id": "recap",
   "t0": 625.499,
   "dur": 22.124,
   "lines": [
    {
     "t": 0.8,
     "d": 3.146,
     "show": "To sum up: you describe the work and the team in one file."
    },
    {
     "t": 4.326,
     "d": 3.402,
     "show": "The swarm starts headless agents, each in its own worktree."
    },
    {
     "t": 8.108,
     "d": 4.492,
     "show": "They coordinate through tasks, the board, and whatever organization you chose."
    },
    {
     "t": 12.98,
     "d": 2.45,
     "show": "The merge queue accepts only work that passes."
    },
    {
     "t": 15.81,
     "d": 5.034,
     "show": "And everything is recorded, so you can compare, fork, and run it again, better."
    }
   ]
  }
 ]
};
