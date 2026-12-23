"""`swarm spawn`, `swarm runs`, `swarm tell`: runs that start runs, and messages between them (family.py)."""

from .cliutil import api


def add(sub) -> None:
    p = sub.add_parser("spawn", help="start a run of your own, where this run lets you")
    p.add_argument("name")
    p.add_argument("--goal", required=True, help="what the new run is for")
    p.add_argument("--task", action="append", default=[], help="a task for it (repeat for more)")
    p.add_argument(
        "--agents", action="append", default=[], metavar="TEMPLATE=N", help="its team (default: one like you)"
    )
    p.add_argument("--minutes", type=float, default=0, help="its time limit")
    p.add_argument("--usd", type=float, default=0, help="its cost limit, out of this run's own")
    sub.add_parser("runs", help="the runs related to this one: parent, children, siblings")
    p = sub.add_parser("tell", help="send a message to a related run")
    p.add_argument("run")
    p.add_argument("text")


def run(a) -> None:
    if a.cmd == "spawn":
        team = {}
        for item in a.agents:
            template, _, n = item.partition("=")
            team[template] = int(n or 1)
        body = {
            "name": a.name,
            "goal": a.goal,
            "tasks": a.task,
            "agents": team,
            "minutes": a.minutes,
            "usd": a.usd,
        }
        r = api("POST", "/api/runs", body, slow=True)
        print(
            f"run {r['name']} is working. You will be told when it finishes; its work will be on branch "
            f'{r["branch"]}. `swarm tell {r["name"]} "<text>"` reaches its agents.'
        )
    elif a.cmd == "runs":
        rows = api("GET", "/api/runs")
        for r in rows:
            print(f"{r['name']} ({r['relation']}, {r['state']}) branch {r['branch']}: {r['goal'][:200]}")
        if not rows:
            print("this run has no related runs")
    else:
        api("POST", f"/api/runs/{a.run}/tell", {"text": a.text})
        print(f"told run {a.run}")
