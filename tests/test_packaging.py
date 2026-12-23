"""What an installed swarm needs is in the wheel, and the wheel is built from the locked project."""

import shutil
import subprocess
import zipfile
from pathlib import Path

import pytest
from conftest import swarm

ROOT = Path(__file__).parent.parent


@pytest.mark.skipif(not shutil.which("uv"), reason="uv builds the wheel")
def test_the_wheel_holds_the_pages_and_the_prompts(tmp_path):
    subprocess.run(
        ["uv", "build", "--wheel", "--quiet", "--out-dir", str(tmp_path), str(ROOT)],
        check=True,
        capture_output=True,
    )
    (wheel,) = tmp_path.glob("agent_swarm-*.whl")
    names = set(zipfile.ZipFile(wheel).namelist())
    for need in (
        "swarm/ui.html", "swarm/hub.html", "swarm/prompts.md", "swarm/worlds/academy.html",
        "swarm/skill/SKILL.md", "swarm/skill/swarm.toml",
    ):  # fmt: skip
        assert need in names, need


def test_install_skill_copies_or_links_the_skill_and_replaces_only_a_skill(tmp_path):
    skills = tmp_path / "skills"
    for _ in range(2):  # a second install replaces the first
        done = swarm("install-skill", "--dir", skills)
        assert done.returncode == 0 and "claude mcp add --scope user agent-swarm -- " in done.stdout
        assert (skills / "agent-swarm" / "SKILL.md").read_text().startswith("---\nname: agent-swarm")
        assert (skills / "agent-swarm" / "swarm.toml").is_file() and not (skills / "agent-swarm").is_symlink()
    assert swarm("install-skill", "--link", "--dir", skills).returncode == 0
    assert (skills / "agent-swarm").is_symlink() and (skills / "agent-swarm" / "SKILL.md").is_file()
    other = tmp_path / "other" / "agent-swarm"
    other.mkdir(parents=True)
    (other / "notes.txt").write_text("mine\n")
    refused = swarm("install-skill", "--dir", other.parent)
    assert refused.returncode == 1 and "is not a skill" in refused.stderr
    assert (other / "notes.txt").read_text() == "mine\n"
