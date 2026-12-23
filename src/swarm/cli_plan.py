"""`swarm plan` and `swarm go`: propose a config for a goal, and for go, start it."""

import argparse
import sys
from pathlib import Path


def add(sub) -> None:
    for name, text in (
        ("plan", "propose a team and tasks for a goal, as a config to read and then start"),
        ("go", "plan for a goal, show the team, tasks and limits, and on a yes serve it"),
    ):
        p = sub.add_parser(name, help=text)
        p.add_argument("goal")
        p.add_argument("--out", default="swarm.toml", help="where to write the config (default: swarm.toml)")
        p.add_argument(
            "--repo", default=".", help="the workspace, relative to the config (default: its folder)"
        )
        p.add_argument(
            "--harness", default="claude", choices=["claude", "codex"], help="plans, and runs the agents"
        )
        p.add_argument("--model", default="")
        p.add_argument("--agents", type=int, default=6, help="the most agents to propose")
        p.add_argument("--max-turns", type=int, default=20, help="each agent's turn budget")
        p.add_argument("--explore", action="store_true", help="let the planner read the files (read-only)")
        p.add_argument("--explore-usd", type=float, default=1.0, help="the most the exploring may cost")
    go = sub.choices["go"]
    go.add_argument(
        "--explore-over", type=int, default=200, help="explore when the workspace has more files (0: never)"
    )
    go.add_argument("--yes", action="store_true", help="start without asking")


def run(a) -> None:
    from . import cli
    from .plan import propose

    args = (a.goal, Path(a.out), a.repo, a.harness, a.model, a.agents, a.max_turns)
    try:
        print(propose(*args, a.explore, getattr(a, "explore_over", 0), a.explore_usd))
    except (ValueError, OSError) as e:
        sys.exit(f"swarm: {e}")
    if a.cmd == "go":
        print(Path(a.out).read_text())
        if not a.yes and input("Start this? [y/N] ").strip().lower() not in ("y", "yes"):
            sys.exit(f"swarm: not started. Change {a.out} if you like, then: swarm serve {a.out}")
        cli.serve(argparse.Namespace(config=a.out, set=None, data_dir=None), headless=False)
