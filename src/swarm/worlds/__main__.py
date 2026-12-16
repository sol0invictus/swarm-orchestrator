"""Run an Academy world.

    python -m swarm.worlds new <folder> --labs curie,darwin,noether [--seed 7] [--agents 2]
            [--set <rule>=<value>] [--shock <day>:<kind>]
        makes the world and one ready-to-run swarm config per lab, in <folder>/labs/<lab>/swarm.toml
    python -m swarm.worlds serve <folder>     the world itself, with its dashboard
    python -m swarm.worlds status <folder>    where the world stands, with the truth in it
    python -m swarm.worlds report <folder>    writes <folder>/report.json

Start the world, then each lab with `swarm serve <folder>/labs/<lab>/swarm.toml` or from the hub."""

import argparse
import json
import secrets
import sys
import threading
import time
from pathlib import Path

from .world import World, WorldError, report

PAGE = Path(__file__).with_name("academy.html")
LAB = """# The lab "{lab}" of the Academy in {folder}. How this lab is organised is yours to change:
# reporting lines, [org], [decide], models and counts are ordinary swarm settings.
[run]
name = "{lab}"
repo = "work"
port = {port}
mods = ["swarm.worlds.academy"]
goal = \"\"\"You are the research lab "{lab}". Make it the leading lab of the Academy: find the laws behind
the phenomena, publish models of them that hold up, and keep the lab solvent.\"\"\"

[mod.academy]
world = "http://127.0.0.1:{world_port}"
lab = "{lab}"
key = "{key}"

[limits]
max_turns = 40
max_parallel = 4

[[agents]]
name = "pi"
harness = "claude"
can_create_tasks = true
prompt = \"\"\"You lead the lab. Decide what it works on and what it spends, deal with the other labs and
the Academy, and hand work to your researchers as tasks.\"\"\"

[[agents]]
name = "researcher"
harness = "claude"
count = {agents}
reports_to = "pi"
prompt = "You are a researcher of the lab: design experiments, analyse the data, and write up what holds."
"""


def new(a) -> None:
    from swarm.config import parse_override

    folder, labs = Path(a.folder).resolve(), [x.strip() for x in a.labs.split(",") if x.strip()]
    if folder.exists() and any(folder.iterdir()):
        sys.exit(f"academy: {folder} is not empty")
    if len(labs) < 2 or len(set(labs)) < len(labs):
        sys.exit("academy: name 2 or more different labs")
    shocks = [{"day": int(day), "kind": kind} for day, _, kind in (x.partition(":") for x in a.shock or [])]
    folder.mkdir(parents=True, exist_ok=True)
    w = World.create(folder / "world.db", labs, a.seed, dict(parse_override(x) for x in a.set or []), shocks)
    w.set_meta("port", a.port)
    for i, row in enumerate(w.q("SELECT name, key FROM labs ORDER BY name")):
        lab = folder / "labs" / row["name"]
        lab.mkdir(parents=True)
        (lab / "swarm.toml").write_text(
            LAB.format(
                lab=row["name"], folder=folder, key=row["key"], port=a.port + 1 + i, world_port=a.port,
                agents=a.agents,
            )
        )  # fmt: skip
    print(f"world: {folder}")
    print("labs:  " + ", ".join(labs) + f"; each lab's swarm is set up in {folder / 'labs'}/<lab>/swarm.toml")
    print(f"next:  python -m swarm.worlds serve {folder}   (the world's clock starts then)")


def create_app(w: World):
    from fastapi import Body, Depends, FastAPI, Header, HTTPException
    from fastapi.responses import HTMLResponse, JSONResponse

    app = FastAPI(docs_url=None, redoc_url=None)

    @app.exception_handler(ValueError)
    async def bad_request(_, exc: ValueError):
        return JSONResponse({"detail": str(exc)}, status_code=400)

    def lab(authorization: str = Header("")) -> str:
        token = authorization.removeprefix("Bearer ").strip()
        row = w.one("SELECT name FROM labs WHERE key=?", token) if token else None
        if not row:
            raise HTTPException(401, "missing or invalid lab key")
        return row["name"]

    @app.post("/act")
    def act(body: dict = Body(...), me: str = Depends(lab)):
        return {
            "text": w.act(me, str(body.get("agent", "")), body["cmd"], [str(x) for x in body.get("args", [])])
        }

    @app.post("/upkeep")
    def upkeep(body: dict = Body(...), me: str = Depends(lab)):
        w.upkeep(me, str(body.get("agent", "")))
        return {"ok": True}

    @app.get("/lab")
    def state(me: str = Depends(lab)):
        return w.lab_state(me)

    @app.get("/api/report")
    def full(authorization: str = Header("")):
        if not secrets.compare_digest(authorization.removeprefix("Bearer ").strip(), w.meta("token")):
            raise HTTPException(401, "operator only")
        return report(w)

    @app.get("/", response_class=HTMLResponse)
    async def page():
        return PAGE.read_text()

    return app


def serve(a) -> None:
    import uvicorn

    folder = Path(a.folder).resolve()
    w = World(folder / "world.db")
    port = w.meta("port")
    w.start()

    def clock() -> None:
        while True:
            w.tick()
            time.sleep(1)

    threading.Thread(target=clock, daemon=True).start()
    print(f"academy:   {folder} ({len(w.labs())} labs, day {w.day})")
    print(f"dashboard: http://127.0.0.1:{port}/#token={w.meta('token')}")
    for name in w.labs():
        print(f"lab:       swarm serve {folder / 'labs' / name / 'swarm.toml'}")
    sys.stdout.flush()
    uvicorn.run(create_app(w), host="127.0.0.1", port=port, log_level="warning")


def status(a) -> None:
    r = report(World(Path(a.folder).resolve() / "world.db"))
    if a.cmd == "report":
        out = Path(a.folder).resolve() / "report.json"
        out.write_text(json.dumps(r, indent=2))
        return print(out)
    for key, value in r["summary"].items():
        print(f"  {key:<28} {value}")
    for x in r["labs"]:
        print(
            f"  lab {x['name']:<12} {x['balance']:>8g} credits, standing {x['standing']:g}, {x['papers']} papers, {x['refuted']} refuted"
        )
    for p in r["phenomena"]:
        if p["opened"] is not None:
            print(
                f"  {p['id']} best published {p['best_published']:.2f}, best resolved {p['best_resolved']:.2f}; the law: {p['law']}"
            )


def main() -> None:
    ap = argparse.ArgumentParser(prog="python -m swarm.worlds", description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("new", help="make a world and a swarm config for each lab")
    p.add_argument("folder")
    p.add_argument("--labs", required=True, help="comma-separated lab names")
    p.add_argument("--seed", type=int, default=1, help="the universe: the same seed gives the same laws")
    p.add_argument("--port", type=int, default=8900)
    p.add_argument("--agents", type=int, default=2, help="researchers in each lab, besides its lead")
    p.add_argument("--set", action="append", metavar="RULE=VALUE", help="a starting rule, e.g. grants=track")
    p.add_argument(
        "--shock", action="append", metavar="DAY:KIND", help="new_phenomenon, budget_cut or recalibration"
    )
    for name, text in (
        ("serve", "run the world"),
        ("status", "where the world stands"),
        ("report", "write report.json"),
    ):
        sub.add_parser(name, help=text).add_argument("folder")
    a = ap.parse_args()
    try:
        {"new": new, "serve": serve, "status": status, "report": status}[a.cmd](a)
    except (WorldError, OSError, KeyError) as e:
        sys.exit(f"academy: {e}")


if __name__ == "__main__":
    main()
