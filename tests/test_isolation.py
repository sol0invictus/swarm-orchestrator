import asyncio
import platform
import shutil
import socket
import threading

import pytest
from conftest import HEAD, WORKERS, commit, run_to_finish, statuses

from swarm import gitview, netproxy, sandbox, upkeep
from swarm.config import ConfigError, load
from swarm.errors import SwarmError
from swarm.mergeq import git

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


def test_the_overlap_scan_reads_what_a_sandboxed_agent_handed_back(make):
    cfg, _, ctl = make(HEAD + WORKERS.format(n=1))
    view = gitview.prepare(cfg, "w")
    (view / "new.txt").write_text("x\n")
    git(view, "add", "new.txt")
    git(view, "commit", "-qm", "new")
    (view / "draft.txt").write_text("x\n")  # not read: git in the view would run the agent's hooks
    cfg.sandbox.kind = "docker"
    assert upkeep.changed_files(ctl, "w") == set()
    gitview.collect(cfg, "w")
    assert upkeep.changed_files(ctl, "w") == {"new.txt"}


HOOK = "#!/bin/sh\necho ran >> {marker} 2> /dev/null\ntrue\n"
QUIET = ("-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false")  # the test's own git calls


@MAC_ONLY
def test_git_the_agent_sets_up_in_its_view_never_runs_outside_its_sandbox(make):
    cfg, _, _ = make(HEAD + '[sandbox]\nkind = "os"\nguard = false\n' + WORKERS.format(n=1))
    view = gitview.prepare(cfg, "w")
    marker = cfg.data_dir / "ESCAPED"
    hooks = view / ".git" / "hooks"
    for name in ("post-checkout", "post-merge", "reference-transaction", "fsmonitor"):
        (hooks / name).write_text(HOOK.format(marker=marker))
        (hooks / name).chmod(0o755)
    git(view, "config", "core.fsmonitor", str(hooks / "fsmonitor"))
    (view / "a.txt").write_text("a\n")
    git(view, *QUIET, "add", "a.txt")
    git(view, *QUIET, "commit", "-qm", "in the view")
    gitview.collect(cfg, "w")
    tree = git(cfg.run.repo, "rev-parse", f"{cfg.integration_branch}^{{tree}}")
    moved = git(cfg.run.repo, "commit-tree", tree, "-p", cfg.integration_branch, "-m", "moved on")
    git(cfg.run.repo, "update-ref", f"refs/heads/{cfg.integration_branch}", moved)
    gitview.prepare(cfg, "w")  # the view's git runs, in the sandbox, which cannot write the data folder
    assert not marker.exists()
    assert git(cfg.run.repo, "log", "-1", "--format=%s", cfg.branch("w")) == "in the view"
    assert git(view, *QUIET, "rev-parse", cfg.integration_branch) == moved


def test_a_view_replaced_by_a_link_is_refused(make, tmp_path):
    cfg, _, _ = make(HEAD + WORKERS.format(n=1))
    view = gitview.prepare(cfg, "w")
    shutil.rmtree(view)
    view.symlink_to(tmp_path / "repo")
    with pytest.raises(SwarmError, match="is a link"):
        gitview.collect(cfg, "w")
    with pytest.raises(SwarmError, match="is a link"):
        gitview.prepare(cfg, "w")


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
    assert "network must be one of open, model, none, not 'maybe'" in refused(
        tmp_path, monkeypatch, "Darwin", "os", 'network = "maybe"'
    )
    assert 'host = "127.0.0.1"' in refused(
        tmp_path, monkeypatch, "Darwin", "os", 'network = "none"', "0.0.0.0"
    )
    for ok in ('network = "none"', f'network = "model"\n{allow}', 'network = "open"'):
        assert refused(tmp_path, monkeypatch, "Darwin", "os", ok) == ""
    assert refused(tmp_path, monkeypatch, "Linux", "docker", "") == ""  # the default stays as it was


def test_the_profile_opens_only_the_named_ports_of_this_machine(tmp_path):
    shut = sandbox.profile(sandbox.Policy([], [], [], [8787, 4000]))
    assert "(deny network-outbound)" in shut
    assert shut.index("(deny network-outbound)") < shut.index('(remote ip "localhost:8787")')
    assert '(remote ip "localhost:4000")' in shut
    assert "network" not in sandbox.profile(sandbox.Policy([], [], [], None))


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


def test_the_proxy_closes_idle_tunnels_and_caps_how_many_are_open(monkeypatch):
    monkeypatch.setattr(netproxy, "IDLE_SECONDS", 0.6)
    monkeypatch.setattr(netproxy, "MAX_TUNNELS", 1)

    async def echo(r, w):
        while data := await r.read(100):
            w.write(data)
            await w.drain()
        w.close()

    async def go():
        far = await asyncio.start_server(echo, "127.0.0.1", 0)
        proxy = await netproxy.serve(["localhost"])
        target, port = f"localhost:{far.sockets[0].getsockname()[1]}", proxy.sockets[0].getsockname()[1]

        async def tunnel():
            r, w = await asyncio.open_connection("127.0.0.1", port)
            w.write(f"CONNECT {target} HTTP/1.1\r\n\r\n".encode())
            return r, w, await r.readuntil(b"\r\n\r\n")

        try:
            r, w, head = await tunnel()
            assert b" 200 " in head
            for _ in range(5):  # traffic keeps it open past the idle time
                w.write(b"ping")
                assert await r.readexactly(4) == b"ping"
                await asyncio.sleep(0.25)
            assert b" 503 " in (await tunnel())[2]  # one is open: no second
            assert await asyncio.wait_for(r.read(), 5) == b""  # idle: closed by the proxy
            await asyncio.sleep(0.1)
            assert b" 200 " in (await tunnel())[2]  # its place is free again
        finally:
            proxy.close()
            far.close()

    asyncio.run(go())
