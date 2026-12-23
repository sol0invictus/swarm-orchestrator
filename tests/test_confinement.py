"""What a confined command (a turn, a gate step, the eval) may read and reach on this machine."""

import platform
import shutil
import socket
import subprocess

import pytest
from conftest import HEAD, WORKERS

from swarm import sandbox
from swarm.config import ConfigError, load

MAC_ONLY = pytest.mark.skipif(
    not (platform.system() == "Darwin" and shutil.which("sandbox-exec")), reason="runs sandbox-exec"
)
PROBE = 'for f in "$@"; do cat "$f" > /dev/null 2>&1 && echo "read $f" || echo "denied $f"; done'


@pytest.fixture
def secrets(tmp_path, monkeypatch):
    """A home folder with credentials, a hub home, another run's token and a hidden eval."""
    home, hub = tmp_path / "home", tmp_path / "hub"
    for path in (home / ".ssh/id_ed25519", home / ".aws/credentials", home / ".netrc", hub / "hub.json"):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("secret\n")
    (tmp_path / "hidden").mkdir()
    (tmp_path / "hidden" / "score.py").write_text("EXPECTED = 42\n")
    (tmp_path / "hidden" / "answers.json").write_text("[42]\n")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("SWARM_HOME", str(hub))
    return home, hub


def probe(cfg, label, paths, env=None):
    wt = cfg.worktree("w")
    argv, full = sandbox.wrap(cfg, label, ["sh", "-c", PROBE, "sh", *map(str, paths)], wt, [wt], env or {})
    out = subprocess.run(argv, env=full, cwd=wt, capture_output=True, text=True, check=False).stdout
    return dict(reversed(line.split(" ", 1)) for line in out.splitlines())


@MAC_ONLY
def test_a_turn_cannot_read_the_swarms_state_the_config_the_eval_or_credentials(make, tmp_path, secrets):
    home, hub = secrets
    cfg, _, _ = make(
        HEAD
        + '[eval]\ncommand = "python3 {dir}/hidden/score.py"\n[sandbox]\nkind = "os"\n'
        + WORKERS.format(n=1)
    )
    other = tmp_path / ".swarm" / "other-run"
    other.mkdir()
    (other / "operator.token").write_text("token\n")
    mine = cfg.worktree("w") / "README"
    paths = [
        tmp_path / "swarm.toml", tmp_path / "hidden/score.py", tmp_path / "hidden/answers.json",
        other / "operator.token", cfg.data_dir / "operator.token", hub / "hub.json",
        home / ".ssh/id_ed25519", home / ".aws/credentials", home / ".netrc", tmp_path / "repo/.git/HEAD", mine,
    ]  # fmt: skip
    got = probe(cfg, "w-1", paths, {"SWARM_URL": "http://127.0.0.1:1"})
    assert got.pop(str(mine)) == "read" and set(got.values()) == {"denied"}, got
    # The eval itself reads its own files, and nothing else of the list.
    got = probe(cfg, "eval", paths[1:4])
    assert [got[str(p)] for p in paths[1:4]] == ["read", "read", "denied"]


@MAC_ONLY
@pytest.mark.parametrize("label", ["gate", "preflight", "eval"])
def test_commands_on_the_agents_work_get_the_turns_network(make, label):
    far = socket.create_server(("127.0.0.1", 0))
    cfg, _, _ = make(HEAD + '[sandbox]\nkind = "os"\nnetwork = "none"\n' + WORKERS.format(n=1))
    wt = cfg.worktree("w")
    reach = (
        f"python3 -c \"import socket; socket.create_connection(('127.0.0.1', {far.getsockname()[1]}), 3)\""
    )
    argv, full = sandbox.wrap(cfg, label, ["sh", "-c", reach], wt, [wt], {})
    try:
        assert subprocess.run(argv, env=full, cwd=wt, capture_output=True, check=False).returncode != 0
        assert "(deny network-outbound)" in argv[2] and f'"localhost:{cfg.run.port}"' in argv[2]
    finally:
        far.close()


def test_ssh_needs_the_os_sandbox_here_for_the_gate(tmp_path, monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda name: None)
    monkeypatch.setattr(platform, "system", lambda: "Linux")
    (tmp_path / "s.toml").write_text(
        '[run]\nname = "t"\nrepo = "."\n[sandbox]\nkind = "ssh"\nhosts = ["h1"]\n' + WORKERS.format(n=1)
    )
    with pytest.raises(
        ConfigError, match=r'kind = "ssh" runs the merge gate and the eval here.*needs `bwrap`'
    ):
        load(tmp_path / "s.toml", {})


def test_with_ssh_the_gate_is_confined_by_the_os(tmp_path, monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/" + name)
    (tmp_path / "s.toml").write_text(
        '[run]\nname = "t"\nrepo = "fresh"\n[sandbox]\nkind = "ssh"\nhosts = ["h1"]\n' + WORKERS.format(n=1)
    )
    cfg = load(tmp_path / "s.toml", {})
    argv, _ = sandbox.wrap(cfg, "gate", ["true"], tmp_path, [tmp_path], {})
    assert argv[0] in ("sandbox-exec", "bwrap") and argv[-1] == "true"
