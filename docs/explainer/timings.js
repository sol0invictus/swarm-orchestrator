window.T = {
 "total": 223.504,
 "scenes": [
  {
   "id": "title",
   "t0": 0.0,
   "dur": 11.534,
   "lines": [
    {
     "t": 0.8,
     "d": 1.287,
     "show": "This is agent-swarm."
    },
    {
     "t": 2.467,
     "d": 7.787,
     "show": "It puts a team of Claude Code and Codex agents on one piece of work, and records everything they do, so you can study how the team behaved."
    }
   ]
  },
  {
   "id": "what",
   "t0": 11.534,
   "dur": 23.652,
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
     "d": 7.288,
     "show": "A hidden evaluation scores the result, and a recorder keeps every prompt, tool call and message in one database file per run."
    }
   ]
  },
  {
   "id": "start",
   "t0": 35.186,
   "dur": 27.189,
   "lines": [
    {
     "t": 0.8,
     "d": 3.634,
     "show": "To start one from inside Claude Code, you ask in plain words."
    },
    {
     "t": 4.814,
     "d": 4.642,
     "show": "Claude runs one command in the background: swarm serve, with a config file."
    },
    {
     "t": 9.836,
     "d": 5.504,
     "show": "The config names the workspace, the goal, the tasks, and how many agents of which kind."
    },
    {
     "t": 15.719,
     "d": 2.903,
     "show": "The command prints a dashboard link, and the run is live."
    },
    {
     "t": 19.002,
     "d": 6.906,
     "show": "There is no slash command or skill for this yet. It is an ordinary terminal command, so it works the same from your own shell."
    }
   ]
  },
  {
   "id": "agents",
   "t0": 62.375,
   "dur": 23.412,
   "lines": [
    {
     "t": 0.8,
     "d": 3.354,
     "show": "Then the direction reverses: the swarm starts Claude Code."
    },
    {
     "t": 4.534,
     "d": 4.885,
     "show": "Each agent is a headless session, started with claude -p or codex exec."
    },
    {
     "t": 9.799,
     "d": 6.615,
     "show": "Each one gets its own copy of the project, a git worktree on its own branch, so agents never overwrite each other."
    },
    {
     "t": 16.794,
     "d": 5.337,
     "show": "An agent works in turns. Every turn resumes the same session, so it keeps its memory."
    }
   ]
  },
  {
   "id": "turns",
   "t0": 85.786,
   "dur": 15.813,
   "lines": [
    {
     "t": 0.8,
     "d": 3.019,
     "show": "The first turn is a kickoff prompt with the goal and the rules."
    },
    {
     "t": 4.199,
     "d": 8.414,
     "show": "After that, an agent runs again only when it has a reason: a message for it, a task it has not finished, or a task that just became available."
    },
    {
     "t": 12.993,
     "d": 1.54,
     "show": "Idle agents cost nothing."
    }
   ]
  },
  {
   "id": "board",
   "t0": 101.599,
   "dur": 24.161,
   "lines": [
    {
     "t": 0.8,
     "d": 4.246,
     "show": "Agents coordinate with a small command line tool, also called swarm."
    },
    {
     "t": 5.426,
     "d": 3.656,
     "show": "They claim tasks from the shared list, and close them with a result."
    },
    {
     "t": 9.461,
     "d": 3.76,
     "show": "They talk on the board, in channels, threads and direct messages."
    },
    {
     "t": 13.602,
     "d": 5.871,
     "show": "A message interrupts an agent only if it is a direct message, a mention, or a reply in its own thread."
    },
    {
     "t": 19.853,
     "d": 3.028,
     "show": "Questions and blockers stay open until someone answers."
    }
   ]
  },
  {
   "id": "merge",
   "t0": 125.76,
   "dur": 28.945,
   "lines": [
    {
     "t": 0.8,
     "d": 1.824,
     "show": "Finished work goes to the merge queue."
    },
    {
     "t": 3.004,
     "d": 8.999,
     "show": "First, another agent reviews it. Then the gate merges it and runs your checks: a test command, a score, or a model that judges it against your criteria."
    },
    {
     "t": 12.383,
     "d": 6.975,
     "show": "If it passes, it lands on the swarm's integration branch. If it fails, the merge is undone and the author is told why."
    },
    {
     "t": 19.738,
     "d": 1.978,
     "show": "Your own branch is never modified."
    },
    {
     "t": 22.096,
     "d": 5.569,
     "show": "After each merge, the hidden evaluation scores the result. Agents are never told it exists."
    }
   ]
  },
  {
   "id": "org",
   "t0": 154.705,
   "dur": 17.421,
   "lines": [
    {
     "t": 0.8,
     "d": 2.005,
     "show": "How the team is organized is up to you."
    },
    {
     "t": 3.185,
     "d": 3.364,
     "show": "It can be flat, have one manager, or several levels."
    },
    {
     "t": 6.929,
     "d": 5.285,
     "show": "Work can be self-serve, assigned by managers, or auctioned to the agent who would finish first."
    },
    {
     "t": 12.594,
     "d": 3.548,
     "show": "And the group can settle a question by vote, with rounds of debate."
    }
   ]
  },
  {
   "id": "study",
   "t0": 172.127,
   "dur": 19.923,
   "lines": [
    {
     "t": 0.8,
     "d": 4.629,
     "show": "Every one of these choices is a key in the config, which makes the swarm a laboratory."
    },
    {
     "t": 5.809,
     "d": 5.326,
     "show": "A study runs the same work under several variants, several times each, and compares them."
    },
    {
     "t": 11.515,
     "d": 3.642,
     "show": "A fork restarts a run from a checkpoint, with one thing changed."
    },
    {
     "t": 15.537,
     "d": 3.107,
     "show": "And mods add rules of your own, without touching the core."
    }
   ]
  },
  {
   "id": "watch",
   "t0": 192.05,
   "dur": 13.612,
   "lines": [
    {
     "t": 0.8,
     "d": 7.56,
     "show": "While it runs, you watch from the dashboard: every agent, the board, the tasks, the spend, and a replay of the whole run."
    },
    {
     "t": 8.74,
     "d": 3.591,
     "show": "You can pause, stop, or message the swarm at any time."
    }
   ]
  },
  {
   "id": "recap",
   "t0": 205.662,
   "dur": 17.842,
   "lines": [
    {
     "t": 0.8,
     "d": 2.777,
     "show": "So: you ask Claude Code to start a swarm."
    },
    {
     "t": 3.957,
     "d": 3.402,
     "show": "The swarm starts headless agents, each in its own worktree."
    },
    {
     "t": 7.739,
     "d": 2.379,
     "show": "They coordinate through the board and the task list."
    },
    {
     "t": 10.498,
     "d": 2.45,
     "show": "The merge queue accepts only work that passes."
    },
    {
     "t": 13.328,
     "d": 3.234,
     "show": "And everything is recorded, so the next run can be better."
    }
   ]
  }
 ]
};
