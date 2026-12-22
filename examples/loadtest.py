"""Load test with scripted agents: no model calls, no tokens.

Each agent claims a task, posts on the board, commits one file, submits it, and approves the
reviews it is asked for. Use it to see how many agents your machine and the merge queue handle.

    uv run python examples/loadtest.py --agents 200
    uv run python examples/loadtest.py --agents 300 --reviews 1 --serve   # keep the dashboard up
"""

import argparse
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

AGENT = r"""
prompt=$(cat)
for id in $(grep "Reviewers:.*@$SWARM_AGENT\b" <<<"$prompt" | grep -o "Submission [0-9]*" | grep -o "[0-9]*"); do
  swarm diff "$id" > /dev/null && swarm approve "$id" "scripted reviewer read the diff" || true
done
git log --oneline -1 | grep -q "work by $SWARM_AGENT$" && exit 0
sleep "0.$((RANDOM % 9))"
id=$(swarm tasks | grep -m1 " open" | sed 's/^#\([0-9]*\).*/\1/')
[ -n "$id" ] && swarm claim "$id" > /dev/null 2>&1 || id=""
swarm post "$(swarm agents | grep "^$SWARM_AGENT " | sed 's/.*lane //')" "$SWARM_AGENT is adding its file${id:+ for task $id}" > /dev/null
echo "$SWARM_AGENT" > "$SWARM_AGENT.txt"
git add "$SWARM_AGENT.txt" && git commit -qm "work by $SWARM_AGENT"
swarm submit "file from $SWARM_AGENT" > /dev/null
[ -n "$id" ] && swarm done "$id" > /dev/null
exit 0
"""


def probe(root: Path, port: int, stop: threading.Event, seen: list[float]) -> None:
    """Fetch the dashboard's main call once a second, as an open dashboard does, and time it."""
    db = root / ".swarm" / "load" / "swarm.db"
    while not stop.wait(1):
        try:
            token = (
                sqlite3.connect(db).execute("SELECT value FROM meta WHERE key='operator_token'").fetchone()[0]
            )
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/state", headers={"Authorization": f"Bearer {token}"}
            )
            t = time.time()
            urllib.request.urlopen(req, timeout=60).read()
            seen.append(time.time() - t)
        except (OSError, sqlite3.Error, TypeError):  # the run is not up yet, or is over
            continue


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--agents", type=int, default=100)
    ap.add_argument("--parallel", type=int, default=32)
    ap.add_argument("--batch", type=int, default=25)
    ap.add_argument("--reviews", type=int, default=0)
    ap.add_argument("--lanes", type=int, default=1, help="spread agents and tasks over this many lanes")
    ap.add_argument("--port", type=int, default=8799)
    ap.add_argument("--serve", action="store_true", help="keep running with the dashboard instead of exiting")
    a = ap.parse_args()

    root = Path(tempfile.mkdtemp(prefix="swarm-load-"))
    repo = root / "repo"
    repo.mkdir()
    (repo / "README").write_text("load test\n")
    for cmd in (
        ["init", "-q", "-b", "main"],
        ["add", "-A"],
        ["-c", "user.name=load", "-c", "user.email=load@example.invalid", "commit", "-q", "-m", "init"],
    ):
        subprocess.run(["git", "-C", str(repo), *cmd], check=True)
    (root / "agent.sh").write_text(AGENT)
    lanes = ["alpha", "beta", "gamma", "delta", "epsilon", "zeta", "eta", "theta"][: max(1, min(a.lanes, 8))]
    tasks = "".join(
        f'[[tasks]]\ntitle = "task {i}"\nlane = "{lanes[i % len(lanes)]}"\n' for i in range(1, a.agents + 1)
    )
    per = a.agents // len(lanes)
    agents = "".join(
        f'[[agents]]\nname = "{lane[0]}"\nharness = "command"\ncommand = "bash {root}/agent.sh"\nlane = "{lane}"\n'
        f"count = {per + (a.agents - per * len(lanes) if i == 0 else 0)}\n"
        for i, lane in enumerate(lanes)
    )
    (root / "swarm.toml").write_text(f"""
[run]
name = "load"
repo = "repo"
port = {a.port}
quiet_seconds = 5
[merge]
test_command = "test -f README"
batch_size = {a.batch}
required_reviews = {a.reviews}
[eval]
command = "ls | wc -l"
every_merges = 25
[limits]
max_turns = 30
max_parallel = {a.parallel}
{agents}
{tasks}""")
    t0, seen, stop = time.time(), [], threading.Event()
    threading.Thread(target=probe, args=(root, a.port, stop, seen), daemon=True).start()
    cmd = [sys.executable, "-m", "swarm.cli", "serve" if a.serve else "run", str(root / "swarm.toml")]
    rc = subprocess.run(cmd, check=False).returncode
    stop.set()
    api = sorted(seen)
    if api:
        print(
            f"dashboard /api/state: p50 {statistics.median(api):.2f}s, p95 {api[int(len(api) * 0.95)]:.2f}s, max {api[-1]:.2f}s"
        )
    print(f"{a.agents} agents, {time.time() - t0:.0f}s wall clock, data in {root / '.swarm' / 'load'}")
    sys.exit(rc)


if __name__ == "__main__":
    main()
