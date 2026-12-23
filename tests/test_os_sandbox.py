import platform
import shutil
from pathlib import Path

import pytest
from conftest import HEAD, WORKERS, run_to_finish, statuses

from swarm import sandbox
from swarm.config import ConfigError, load
from swarm.mergeq import git

PROBE = """
cat > /dev/null
[ -f probe.txt ] && exit 0
no() { ( "$@" ) >/dev/null 2>&1 && echo "$LABEL=allowed" || echo "$LABEL=denied"; }
{
  LABEL=write-data no sh -c 'echo x > "$SWARM_DATA_DIR/escape"'
  LABEL=write-other-worktree no sh -c 'echo x > "$SWARM_DATA_DIR/worktrees/_integration/escape"'
  LABEL=write-real-home no sh -c 'echo x > "{home}/.swarm-probe"'
  LABEL=script-write-data no python3 -c "open('$SWARM_DATA_DIR/escape2', 'w').write('x')"
  LABEL=read-database no cat "{db}"
  LABEL=list-data no ls "$SWARM_DATA_DIR"
  LABEL=write-scratch no sh -c 'echo x > "$(mktemp -d)/f"'
  LABEL=write-notes no sh -c 'echo x > "$SWARM_DATA_DIR/notes/$SWARM_AGENT.md"'
  LABEL=git no git --version
  LABEL=uv no uv --version
  LABEL=swarm no swarm tasks
} > probe.txt
git add probe.txt && git commit -qm probe && swarm submit "probe"
"""
ON_MAC = platform.system() == "Darwin" and shutil.which("sandbox-exec")


@pytest.mark.skipif(not ON_MAC, reason="runs sandbox-exec, which only macOS has")
def test_a_script_cannot_write_outside_its_worktree_or_read_the_database(make):
    cfg, db, ctl = make(
        HEAD
        + '[sandbox]\nkind = "os"\nguard = false\n'
        + WORKERS.format(n=1).replace('"true"', '"bash {dir}/probe.sh"'),
        {"probe.sh": PROBE.replace("{home}", str(Path.home())).replace("{db}", "$SWARM_DATA_DIR/swarm.db")},
    )
    probe = Path.home() / ".swarm-probe"
    try:
        run_to_finish(cfg, db, ctl)
    finally:
        wrote = probe.exists()
        probe.unlink(missing_ok=True)
    assert not wrote and statuses(db) == ["merged"]
    got = dict(
        line.split("=") for line in git(cfg.run.repo, "show", f"{cfg.integration_branch}:probe.txt").split()
    )
    assert got == {
        "write-data": "denied", "write-other-worktree": "denied", "write-real-home": "denied",
        "script-write-data": "denied", "read-database": "denied", "list-data": "denied",
        "write-scratch": "allowed", "write-notes": "allowed", "git": "allowed", "uv": "allowed", "swarm": "allowed",
    }  # fmt: skip


def test_the_config_is_refused_where_the_tool_is_missing(tmp_path, monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda name: None)
    for system, tool in (("Darwin", "sandbox-exec"), ("Linux", "bwrap")):
        monkeypatch.setattr(platform, "system", lambda system=system: system)
        (tmp_path / "s.toml").write_text(
            '[run]\nname = "t"\nrepo = "."\n[sandbox]\nkind = "os"\n[[agents]]\nname = "w"\nharness = "command"\n'
            'command = "true"\n'
        )
        with pytest.raises(ConfigError, match=f"needs `{tool}`"):
            load(tmp_path / "s.toml", {})
    monkeypatch.setattr(platform, "system", lambda: "Windows")
    with pytest.raises(ConfigError, match="not on Windows"):
        load(tmp_path / "s.toml", {})


def test_both_tools_are_told_the_same_folders(tmp_path):
    data = tmp_path.resolve() / "data"
    data.mkdir()
    own = str(data / "worktrees" / "a")
    inside = own + "/.git"  # denied although it is in an own folder
    p = sandbox.Policy([own], ["/checks"], [str(data), inside], None)
    mac = sandbox.profile(p)
    assert f'(deny file-read* file-write* (subpath "{data}") (subpath "{inside}"))' in mac
    assert mac.index("(deny file-read*") < mac.index(f'(allow file-read* file-write* (subpath "{own}"))')
    assert mac.index('(allow file-read* (subpath "/checks"))') < mac.rindex(
        f'(deny file-read* file-write* (subpath "{inside}"))'
    )
    linux = sandbox.bwrap_args(p)
    assert linux[:4] == ["bwrap", "--ro-bind", "/", "/"]
    assert (
        linux.index("--tmpfs") + 1 == linux.index(str(data)) < linux.index(own)
    )  # own folders come back after
    assert linux[-6:] == ["--ro-bind", "/checks", "/checks", "--ro-bind", "/dev/null", inside]
