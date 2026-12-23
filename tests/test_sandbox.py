import os
import sys
from pathlib import Path

from conftest import HEAD, SOLO, WORKERS, serving, statuses, wait_for

from swarm import gitview
from swarm.mergeq import git

# Stands in for docker: records the call, then runs the command on this machine.
FAKE_DOCKER = """#!/bin/bash
echo "$@" >> {dir}/docker.log
[ "$1" = run ] || exit 0
shift
while [ $# -gt 0 ]; do
  case "$1" in
    --rm|-i|--init) shift;;
    -e) [[ "$2" == *=* ]] && export "$2"; shift 2;;
    --name|-v|--cpus|--memory) shift 2;;
    -w) cd "$2"; shift 2;;
    *) break;;
  esac
done
shift
export PATH={bin}:$PATH
exec "$@"
"""


def test_turns_and_the_gate_run_in_containers(make, tmp_path):
    cfg, db, ctl = make(
        HEAD.replace("quiet_seconds = 3", "quiet_seconds = 600")
        + '[merge]\ntest_command = "test -f w.txt"\n[limits]\nmax_turns = 2\n'
        + '[sandbox]\nkind = "docker"\nruntime = "{dir}/docker"\nhost = "127.0.0.1"\nmemory = "1g"\n'
        + 'mounts = ["{dir}:{dir}:ro"]\nenv = ["SWARM_TEST_SECRET", "NOT_SET_HERE"]\n'
        + WORKERS.format(n=1).replace('"true"', '"bash {dir}/solo.sh"'),
        {"solo.sh": SOLO.replace('"$SWARM_AGENT" >', '"$HOME $GIT_AUTHOR_NAME" >'), "docker": ""},
    )
    (tmp_path / "docker").write_text(
        FAKE_DOCKER.replace("{dir}", str(tmp_path)).replace("{bin}", str(Path(sys.executable).parent))
    )
    (tmp_path / "docker").chmod(0o755)
    os.environ["SWARM_TEST_SECRET"] = "hunter2"
    try:
        with serving(cfg, db, ctl):
            wait_for(lambda: statuses(db) == ["merged"])
    finally:
        del os.environ["SWARM_TEST_SECRET"]
    assert statuses(db) == ["merged"]
    home, wt = cfg.data_dir / "homes" / "w", gitview.path(cfg, "w")
    assert git(cfg.run.repo, "show", f"{cfg.integration_branch}:w.txt") == f"{home} w"
    turn, gate = (tmp_path / "docker.log").read_text().splitlines()[:2]
    assert turn.startswith("run --rm -i --init --name swarm-t-w-1-") and f"-w {wt} -v {wt}:{wt}" in turn
    assert f"-v {home}:{home}" in turn and f"-v {tmp_path}:{tmp_path}:ro" in turn
    assert f"-e SWARM_AGENT=w -e HOME={home} " in turn and "--memory 1g agent-swarm bash -c" in turn
    # Values stay out of the command line, and a variable this machine does not have is not passed.
    assert "-e SWARM_TOKEN -e SWARM_TEST_SECRET --memory" in turn
    assert "hunter2" not in turn and "NOT_SET_HERE" not in turn
    assert "--name swarm-t-gate-" in gate and gate.endswith("agent-swarm bash -c test -f w.txt")
    assert f"-w {cfg.worktree('_integration')} " in gate
