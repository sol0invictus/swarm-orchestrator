"""A quick load test: 20 scripted agents on one run (examples/loadtest.py). No model is called."""

import subprocess
import sys
from pathlib import Path

from conftest import free_port

LOADTEST = Path(__file__).parent.parent / "examples" / "loadtest.py"


def test_twenty_scripted_agents_all_merge_without_database_errors():
    run = subprocess.run(
        [sys.executable, str(LOADTEST), "--agents", "20", "--reviews", "1", "--port", str(free_port())],
        capture_output=True, text=True, timeout=600, check=False,
    )  # fmt: skip
    out = run.stdout + run.stderr
    assert run.returncode == 0, out[-2000:]
    assert "20 merged, 0 rejected" in out
    assert "database is locked" not in out
    assert "Traceback" not in out
