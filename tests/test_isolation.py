import asyncio
import platform
import shutil
import socket
import threading

import pytest
from conftest import HEAD, WORKERS, commit, run_to_finish, statuses

from swarm import gitview, netproxy, sandbox, upkeep
from swarm.config import ConfigError, load
from swarm.mergeq import SwarmError, git

ON_MAC = platform.system() == "Darwin" and shutil.which("sandbox-exec")
MAC_ONLY = pytest.mark.skipif(not ON_MAC, reason="runs sandbox-exec, which only macOS has")


def test_a_view_holds_the_agents_branch_and_the_integration_branch_only(make):
    cfg, _, _ = make(HEAD + WORKERS.format(n=2))
    git(cfg.run.repo, "branch", "secret-of-someone-else")
    commit(cfg, "w2", "theirs.txt", "not for w1\n")
    view = gitview.prepare(cfg, "w1")
    branches = git(view, "branch", "--format=%(refname:short)").split()
    assert sorted(branches) == sorted([cfg.branch("w1"), cfg.integration_branch])
    assert git(view, "remote") == "" and (view / ".git").is_dir()
    assert git(view, "cat-file", "-t", "HEAD") == "commit"
    assert git(view, "log", "--all", "--format=%s") == "init"  # nothing of w2's work


def test_commits_in_a_view_reach_the_branch_and_nothing_else_does(make):
    cfg, _, _ = make(HEAD + WORKERS.format(n=1))
    view = gitview.prepare(cfg, "w")
    (view / "a.txt").write_text("a\n")
    git(view, "add", "a.txt")
    git(view, "commit", "-q", "-m", "work in the view")
    assert "work in the view" not in git(cfg.run.repo, "log", "--all", "--format=%s")
    gitview.collect(cfg, "w")
    assert git(cfg.run.repo, "log", "-1", "--format=%s", cfg.branch("w")) == "work in the view"
    assert gitview.prepare(cfg, "w") == view  # fetching again changes nothing


def test_a_view_that_diverged_is_refused_not_forced(make):
    cfg, _, _ = make(HEAD + WORKERS.format(n=1))
    view = gitview.prepare(cfg, "w")
    (view / "a.txt").write_text("a\n")
    git(view, "add", "a.txt")
    git(view, "commit", "-q", "-m", "in the view")
    commit(cfg, "w", "b.txt", "b\n")  # the branch moved on in the repository
    with pytest.raises(SwarmError, match="fast-forward|diverge|not possible"):
        gitview.collect(cfg, "w")
    assert "in the view" not in git(cfg.run.repo, "log", "--format=%s", cfg.branch("w"))


@MAC_ONLY
def test_the_swarm_commands_in_a_turn_submit_what_the_view_holds(make):
    script = (
        "cat > /dev/null\n"
        "[ -f a.txt ] && exit 0\n"
        'git branch --format="%(refname:short)" > branches.txt\n'
        "echo x > a.txt; git add -A; git commit -qm 'from the view'\n"
        'swarm submit "from the view"\n'
    )
    cfg, db, ctl = make(
        HEAD
        + '[sandbox]\nkind = "os"\nguard = false\n'
        + WORKERS.format(n=1).replace('"true"', '"bash {dir}/s.sh"'),
        {"s.sh": script},
    )
    run_to_finish(cfg, db, ctl, timeout=240)
    assert statuses(db) == ["merged"]
    shown = git(cfg.run.repo, "show", f"{cfg.integration_branch}:branches.txt").split()
    assert sorted(shown) == sorted([cfg.branch("w"), cfg.integration_branch])


def test_a_view_that_cannot_follow_its_branch_is_put_aside_and_made_again(make):
    cfg, db, ctl = make(HEAD + WORKERS.format(n=1))
    view = gitview.prepare(cfg, "w")
    (view / "a.txt").write_text("a\n")
    git(view, "add", "a.txt")
    git(view, "commit", "-q", "-m", "in the view")
    commit(cfg, "w", "b.txt", "b\n")  # the branch moved on without it
    fresh = asyncio.run(ctl._view("w", 1))
    assert fresh == view and git(fresh, "log", "-1", "--format=%s") == "w edits b.txt"
    (kept,) = view.parent.glob("w.stranded-*")
    assert git(kept, "log", "-1", "--format=%s") == "in the view"
    assert [r["rule"] for r in db.q("SELECT rule FROM incidents")] == ["diverged"]


def test_the_overlap_scan_reads_the_view_of_a_sandboxed_agent(make):
    cfg, _, ctl = make(HEAD + '[sandbox]\nkind = "docker"\n' + WORKERS.format(n=1))
    (gitview.prepare(cfg, "w") / "new.txt").write_text("x\n")
    assert upkeep.changed_files(ctl, "w") == {"new.txt"}


def test_the_allowlist_names_a_host_and_its_subdomains():
    allow = ["api.example.com"]
    assert netproxy.allowed("api.example.com", allow) and netproxy.allowed("eu.API.example.com.", allow)
    assert not netproxy.allowed("example.com", allow) and not netproxy.allowed("evilapi.example.com", allow)


def connect(proxy: int, target: str) -> bytes:
    """What the proxy answers to CONNECT, and the bytes the far end echoes when it let it through."""

    async def go() -> bytes:
        r, w = await asyncio.open_connection("127.0.0.1", proxy)
        w.write(f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n\r\n".encode())
        head = await r.readuntil(b"\r\n\r\n")
        if b" 200 " in head:
            w.write(b"ping")
            return head + await r.readexactly(4)
        return head

    return asyncio.run(go())


def test_the_proxy_connects_to_named_hosts_only():
    far = socket.create_server(("127.0.0.1", 0))

    def echo() -> None:
        conn, _ = far.accept()
        conn.sendall(conn.recv(4))

    threading.Thread(target=echo, daemon=True).start()
    port = far.getsockname()[1]

    async def with_proxy(allow: list[str], target: str) -> bytes:
        server = await netproxy.serve(allow)
        try:
            return await asyncio.to_thread(connect, server.sockets[0].getsockname()[1], target)
        finally:
            server.close()

    assert b" 403 " in asyncio.run(with_proxy(["localhost"], "elsewhere.invalid:443"))
    assert asyncio.run(with_proxy(["localhost"], f"localhost:{port}")).endswith(b"ping")
    far.close()


def toml(extra: str, kind: str = "os") -> str:
    return HEAD + f'[sandbox]\nkind = "{kind}"\n{extra}\n' + WORKERS.format(n=1)


def refused(tmp_path, monkeypatch, system: str, kind: str, extra: str, host: str = "127.0.0.1") -> str:
    monkeypatch.setattr(platform, "system", lambda: system)
    text = (
        toml(extra, kind).replace("{port}", "1").replace('repo = "repo"', f'repo = "fresh"\nhost = "{host}"')
    )
    (tmp_path / "s.toml").write_text(text)
    try:
        load(tmp_path / "s.toml", {})
    except ConfigError as e:
        return str(e)
    return ""


def test_a_network_setting_the_sandbox_cannot_enforce_is_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/" + name)
    allow = 'allow = ["a.example"]'
    assert 'kind = "os" on macOS only' in refused(
        tmp_path, monkeypatch, "Darwin", "docker", 'network = "none"'
    )
    assert "macOS only" in refused(tmp_path, monkeypatch, "Linux", "os", 'network = "none"')
    assert "macOS only" in refused(tmp_path, monkeypatch, "Darwin", "none", f'network = "model"\n{allow}')
    assert "needs allow" in refused(tmp_path, monkeypatch, "Darwin", "os", 'network = "model"')
    assert 'must be "open"' in refused(tmp_path, monkeypatch, "Darwin", "os", 'network = "maybe"')
    assert 'host = "127.0.0.1"' in refused(
        tmp_path, monkeypatch, "Darwin", "os", 'network = "none"', "0.0.0.0"
    )
    for ok in ('network = "none"', f'network = "model"\n{allow}', 'network = "open"'):
        assert refused(tmp_path, monkeypatch, "Darwin", "os", ok) == ""
    assert refused(tmp_path, monkeypatch, "Linux", "docker", "") == ""  # the default stays as it was


def test_the_profile_opens_only_the_named_ports_of_this_machine(tmp_path):
    shut = sandbox.profile(tmp_path, [], [], [8787, 4000])
    assert "(deny network-outbound)" in shut
    assert shut.index("(deny network-outbound)") < shut.index('(remote ip "localhost:8787")')
    assert '(remote ip "localhost:4000")' in shut
    assert "network" not in sandbox.profile(tmp_path, [], [])


def test_the_profile_hides_a_folder_after_opening_the_agents_own(tmp_path):
    p = sandbox.profile(tmp_path, [str(tmp_path / "view")], [], None, [str(tmp_path / "repo" / ".git")])
    assert p.index("allow file-read* file-write*") < p.index(
        f'(deny file-read* file-write* (subpath "{tmp_path.resolve()}/repo/.git"))'
    )
    assert "--tmpfs" in sandbox.bwrap_args(tmp_path, [], [], [str(tmp_path / "repo" / ".git")])


@MAC_ONLY
def test_a_turn_cannot_read_the_repositorys_git_directory(make, tmp_path):
    script = (
        "cat > /dev/null\n"
        "[ -f seen.txt ] && exit 0\n"
        f"git --git-dir={tmp_path}/repo/.git branch -a > /dev/null 2>&1 && echo read > seen.txt || echo refused > seen.txt\n"
        "git add -A; git commit -qm probe; swarm submit probe\n"
    )
    cfg, db, ctl = make(
        HEAD
        + '[sandbox]\nkind = "os"\nguard = false\n'
        + WORKERS.format(n=1).replace('"true"', '"bash {dir}/s.sh"'),
        {"s.sh": script},
    )
    run_to_finish(cfg, db, ctl, timeout=240)
    assert git(cfg.run.repo, "show", f"{cfg.integration_branch}:seen.txt") == "refused"


PROBE = """
cat > /dev/null
[ -f probe.txt ] && exit 0
python3 - <<'PY' > probe.txt
import os, socket, urllib.request
def reach(port):
    try:
        socket.create_connection(("127.0.0.1", port), timeout=3).close()
        return "allowed"
    except OSError:
        return "denied"
proxy = os.environ.get("HTTPS_PROXY", "")
print("direct", reach({far}))
print("proxy-set", "yes" if proxy else "no")
if proxy:
    p = int(proxy.rsplit(":", 1)[1])
    for target in ("localhost:{far}", "elsewhere.invalid:443"):
        s = socket.create_connection(("127.0.0.1", p), timeout=5)
        s.sendall(f"CONNECT {target} HTTP/1.1\\r\\nHost: {target}\\r\\n\\r\\n".encode())
        print("via-proxy", target.split(":")[0], s.recv(64).split()[1].decode())
PY
git add probe.txt && git commit -qm probe && swarm submit "probe"
"""


@MAC_ONLY
@pytest.mark.parametrize("mode", ["none", "model"])
def test_a_turn_reaches_only_the_swarm_api_and_the_named_hosts(make, mode):
    far = socket.create_server(("127.0.0.1", 0))
    cfg, db, ctl = make(
        toml(f'network = "{mode}"\nallow = ["localhost"]\nguard = false').replace(
            '"true"', '"bash {dir}/probe.sh"'
        ),
        {"probe.sh": PROBE.replace("{far}", str(far.getsockname()[1]))},
    )
    try:
        run_to_finish(cfg, db, ctl, timeout=240)
    finally:
        far.close()
    assert statuses(db) == ["merged"]  # `swarm submit` reached the API
    got = git(cfg.run.repo, "show", f"{cfg.integration_branch}:probe.txt").splitlines()
    assert got[0] == "direct denied"
    if mode == "none":
        assert got[1] == "proxy-set no"
    else:
        assert got[1:] == ["proxy-set yes", "via-proxy localhost 200", "via-proxy elsewhere.invalid 403"]
