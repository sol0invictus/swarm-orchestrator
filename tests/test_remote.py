import json
import time
import zlib

import pytest
from conftest import NEVER, serving
from test_failures import wait_for

from swarm.errors import SwarmError
from swarm.mergeq import git
from swarm.remote import ssh_argv

# Stands in for ssh: "host" is a folder of its own (its home), commands run there, and a host
# called `bad` refuses connections. A host called `nox` has no `swarm` command.
FAKE_SSH = """#!/bin/sh
host="$1"; shift
[ "$host" = bad ] && { echo "connection refused" >&2; exit 255; }
mkdir -p "{dir}/hosts/$host" && cd "{dir}/hosts/$host" || exit 1
export PATH="{dir}/bin:/usr/bin:/bin"
[ "$host" = nox ] && export PATH="/usr/bin:/bin"
exec sh -c "$*"
"""

TURN = """
cat > /dev/null
echo "$SWARM_URL $SWARM_AGENT" > url.txt
echo "$SWARM_TOKEN" > token.txt
echo "work $(date +%s%N)" >> work.txt
git add work.txt
git -c user.name=a -c user.email=a@b commit -qm "remote work"
"""


def hosts_run(make, tmp_path, hosts: list[str], agent: str = "a"):
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / "swarm").write_text("#!/bin/sh\n")
    (tmp_path / "bin" / "swarm").chmod(0o755)
    fake = tmp_path / "fakessh"
    made = make(
        NEVER
        + f'[sandbox]\nkind = "ssh"\nssh = "{fake}"\nhost = "controller.test"\nhosts = {hosts!r}\n'.replace(
            "'", '"'
        )
        + f'[[agents]]\nname = "{agent}"\nharness = "command"\ncommand = "bash {{dir}}/turn.sh"\n',
        {"turn.sh": TURN, "fakessh": FAKE_SSH.replace("{dir}", str(tmp_path))},
    )
    fake.chmod(0o755)
    return made


def test_a_turn_runs_on_a_host_and_its_commits_come_back(make, tmp_path):
    cfg, db, ctl = hosts_run(make, tmp_path, ["h1", "h2"])
    with serving(cfg, db, ctl):
        wait_for(lambda: db.agent("a")["turns"] >= 1, 60)
    host = ctl.hosts.pick("a")
    remote = tmp_path / "hosts" / host
    wt = remote / "swarm" / "t" / "wt" / "a"
    assert (wt / "url.txt").read_text().split()[0].startswith(f"http://controller.test:{cfg.run.port}")
    assert db.whose((wt / "token.txt").read_text().strip()) == "a"  # the issued token, not the stored hash
    assert not (tmp_path / "hosts" / ({"h1", "h2"} - {host}).pop()).exists()  # an agent keeps its host
    # The commit is on the controller's branch and in its worktree.
    log = git(cfg.worktree("a"), "log", "--format=%s", cfg.branch("a"))
    assert "remote work" in log.splitlines()
    assert (cfg.worktree("a") / "work.txt").read_text().startswith("work ")


def test_a_host_that_fails_is_skipped_and_reported(make, tmp_path):
    name = next(n for n in "abcdefgh" if zlib.crc32(n.encode()) % 2 == 0)  # its own host is the first, `bad`
    cfg, db, ctl = hosts_run(make, tmp_path, ["bad", "h2"], name)
    with serving(cfg, db, ctl):
        wait_for(lambda: db.agent(name)["turns"] >= 1, 60)
    incident = db.one("SELECT * FROM incidents WHERE rule='host-down'")
    assert incident["agent"] == name and "bad:" in incident["excerpt"] and "not copied" in incident["excerpt"]
    assert (tmp_path / "hosts" / "h2" / "swarm" / "t" / "wt" / name / "work.txt").exists()
    assert ctl.hosts.down["bad"] > time.time() + 200  # left alone for a while


def test_a_host_without_the_swarm_command_fails_with_a_clear_incident(make, tmp_path):
    cfg, db, ctl = hosts_run(make, tmp_path, ["nox"])
    with serving(cfg, db, ctl):
        wait_for(lambda: db.val("SELECT COUNT(*) FROM incidents WHERE rule='host-down'") == 1, 60)
        wait_for(lambda: db.agent("a")["note"] == "no host is up")
    assert "swarm is not installed" in db.val("SELECT excerpt FROM incidents WHERE rule='host-down'")
    assert db.agent("a")["turns"] == 0 and db.agent("a")["not_before"] > time.time() + 30


@pytest.mark.parametrize(
    ("hosts", "folder"),
    [
        (["-oProxyCommand=touch /tmp/x"], "swarm"),
        (["h1 -v"], "swarm"),
        (["h1;id"], "swarm"),
        (["h1"], 'x"$(id)'),
    ],
)
def test_a_host_or_folder_that_would_inject_options_or_shell_is_refused(make, tmp_path, hosts, folder):
    toml = (
        NEVER + f'[sandbox]\nkind = "ssh"\nhosts = {json.dumps(hosts)}\nremote_dir = {json.dumps(folder)}\n'
    )
    with pytest.raises(SwarmError, match="sandbox"):
        make(toml + '[[agents]]\nname = "a"\nharness = "command"\ncommand = "true"\n')


def test_plain_ssh_never_prompts_and_gives_up_on_a_host_that_does_not_answer():
    assert ssh_argv("ssh -i key") == ["ssh", "-i", "key", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10"]
    assert ssh_argv("/usr/bin/ssh -o ConnectTimeout=3 -o batchmode=no") == [
        "/usr/bin/ssh", "-o", "ConnectTimeout=3", "-o", "batchmode=no",
    ]  # fmt: skip
    assert ssh_argv("/opt/fakessh") == ["/opt/fakessh"]  # another program's options are its own
