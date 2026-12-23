import asyncio

import pytest
from conftest import serving
from test_mcp import IDLE, hub_home  # noqa: F401

from swarm import cli, mods
from swarm import mcp_server as m

TOOL_MOD = """
from swarm import mods
from swarm import mcp_server

builtin_set = mods.tool.get("set_limit", ())


@mods.tool("set_limit")
def set_limit(run: str, setting: str) -> str:
    \"\"\"The mod's own `set`: refuses a limit change, else the swarm's.\"\"\"
    if "max_run_minutes" in setting:
        raise ValueError("limits are frozen by the mod")
    return "wrapped " + builtin_set(run, setting)


@mods.tool("tally", description="Count the words of a text.")
def tally(run: str, text: str, twice: bool = False) -> int:
    return len(text.split()) * (2 if twice else 1)
"""


def test_the_run_picks_the_last_listed_provider_and_the_swarms_own_is_kept():
    mods.tool.stack.pop("probe", None)
    try:
        for owner, value in (("swarm", 1), ("first", 2), ("second", 3)):
            mods._loading = owner
            mods.tool("probe")(lambda value=value: value)
        mods._loading = "swarm"
        pick = lambda *active: mods.tool.get("probe", active)()
        assert (pick(), pick("first"), pick("first", "second"), pick("second", "first")) == (1, 2, 3, 2)
        assert mods.tool.owner("probe", ("first", "second")) == "second"
        mods.tool.forget("second")
        assert mods.tool.get("probe", ("first", "second"))() == 2
        assert "probe (first)" in mods.describe(("first",))
    finally:
        mods._loading = "swarm"
        mods.tool.stack.pop("probe", None)


def test_other_registries_still_refuse_a_name_that_is_taken():
    mods._loading = "other"
    try:
        with pytest.raises(mods.ModError, match="already provided by swarm"):
            mods.harness("claude")(lambda: None)
    finally:
        mods._loading = "swarm"


@pytest.mark.usefixtures("hub_home")
def test_a_mod_replaces_wraps_and_adds_tools_for_mcp_and_the_cli(make, tmp_path, monkeypatch):
    (tmp_path / "tools.py").write_text(TOOL_MOD)
    cfg, db, ctl = make(IDLE.replace('stop_when = "never"', 'stop_when = "never"\nmods = ["{dir}/tools.py"]'))
    with serving(cfg, db, ctl):
        m.http(*m.hub(), "POST", "/api/hub/projects", {"path": str(tmp_path)})
        assert m.call("tally", "served", "a b c", twice=True) == 6
        with pytest.raises(ValueError, match="frozen"):
            m.call("set_limit", "served", "limits.max_run_minutes=5")
        assert m.call("set_limit", "served", "limits.warn_minutes=3") == "wrapped limits.warn_minutes: 0 -> 3"

        # An MCP client is offered the mod's tool, typed, and the replaced one with the mod's text.
        app = m.server()
        tools = {t.name: t for t in asyncio.run(app.list_tools())}
        assert tools["tally"].description == "Count the words of a text."
        assert tools["tally"].input_schema["properties"]["twice"]["type"] == "boolean"
        assert "mod's own" in tools["set_limit"].description
        assert {t.__name__ for t in m.TOOLS} <= set(tools)
        with pytest.raises(Exception, match="frozen"):
            asyncio.run(app.call_tool("set_limit", {"run": "served", "setting": "limits.max_run_minutes=5"}))
        result = asyncio.run(app.call_tool("tally", {"run": "served", "text": "x y"}))
        assert "2" in str(result.content)

        # The operator's own command goes through the same registry.
        monkeypatch.setattr("sys.argv", ["swarm", "set", "served", "limits.max_run_minutes=5"])
        with pytest.raises(SystemExit, match="frozen"):
            cli.main()


@pytest.mark.usefixtures("hub_home")
def test_a_run_without_the_mod_keeps_the_swarms_tools(make, tmp_path):
    cfg, db, ctl = make(IDLE)
    with serving(cfg, db, ctl):
        m.http(*m.hub(), "POST", "/api/hub/projects", {"path": str(tmp_path)})
        assert m.active("served") == ()
        assert m.call("set_limit", "served", "limits.warn_minutes=3") == "limits.warn_minutes: 0 -> 3"
        with pytest.raises(ValueError, match="run served has no tool tally"):
            m.call("tally", "served", "a b")
        (tmp_path / "othertools.py").write_text(TOOL_MOD)
        mods.activate(
            [str(tmp_path / "othertools.py")], tmp_path
        )  # another run's mod, loaded in this process
        with pytest.raises(Exception, match="run served has no tool tally"):  # as an MCP client sees it
            asyncio.run(m.server().call_tool("tally", {"run": "served", "text": "a"}))
