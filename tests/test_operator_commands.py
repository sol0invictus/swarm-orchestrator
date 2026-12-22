import pytest
from conftest import serving
from test_mcp import IDLE, hub_home  # noqa: F401

from swarm import cli
from swarm import mcp_server as m

OPERATOR_MOD = """
from swarm import mods


@mods.command("ping", usage="ping <word>", help="say pong", operator=True)
def ping(ctl, me, args):
    return f"pong {' '.join(args)} for {me}"


@mods.command("hello", usage="hello", help="say hello")
def hello(ctl, me, args):
    return f"hello {me}"
"""


@pytest.mark.usefixtures("hub_home")
def test_a_mod_command_for_the_operator_is_in_the_cli_the_api_and_mcp(
    make,
    tmp_path,
    monkeypatch,
    capsys,
):
    (tmp_path / "opcmds.py").write_text(OPERATOR_MOD)
    cfg, db, ctl = make(
        IDLE.replace('stop_when = "never"', 'stop_when = "never"\nmods = ["{dir}/opcmds.py"]')
    )
    assert "swarm ping" not in ctl._kickoff(ctl.specs["quiet"], False)  # agents are not told about it
    assert "swarm hello" in ctl._kickoff(ctl.specs["quiet"], False)
    with serving(cfg, db, ctl) as (call, _):
        assert call("human", "POST", "/api/commands/ping", {"args": ["a", "b"]})[1] == {
            "text": "pong a b for human"
        }
        code, refused = call("quiet", "POST", "/api/commands/ping", {"args": []})
        assert code == 400 and "no `swarm ping`" in refused["detail"]
        assert call("quiet", "POST", "/api/commands/hello")[1] == {"text": "hello quiet"}
        assert call("quiet", "GET", "/api/commands")[0] == 403
        listed = {c["name"]: c["operator"] for c in call("human", "GET", "/api/commands")[1]}
        assert listed == {"ping": True, "hello": False}

        m.http(*m.hub(), "POST", "/api/hub/projects", {"path": str(tmp_path)})
        assert m.run_command("served", "ping", ["y"]) == "pong y for human"
        assert [c["name"] for c in m.operator_commands("served")] == ["ping", "hello"]

        monkeypatch.setattr("sys.argv", ["swarm", "command", "served", "ping", "x"])
        cli.main()
        monkeypatch.setattr("sys.argv", ["swarm", "command", "served"])
        cli.main()
        out = capsys.readouterr().out
        assert "pong x for human" in out and "ping <word>" in out and "say hello" in out
