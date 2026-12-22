from pathlib import Path

import swarm


def test_no_module_is_longer_than_600_lines():
    src = Path(swarm.__file__).parent
    long = {p.name: n for p in src.glob("*.py") if (n := len(p.read_text().splitlines())) > 600}
    assert not long, f"split these by responsibility: {long}"
