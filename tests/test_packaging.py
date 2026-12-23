"""What an installed swarm needs is in the wheel, and the wheel is built from the locked project."""

import shutil
import subprocess
import zipfile
from pathlib import Path

import pytest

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
    for need in ("swarm/ui.html", "swarm/hub.html", "swarm/prompts.md", "swarm/worlds/academy.html"):
        assert need in names, need
