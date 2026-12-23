"""A gate that fails on a test nobody's change touched: run the failed ones again, alone, once."""

import re
import shlex
from typing import TYPE_CHECKING

from . import mods

if TYPE_CHECKING:
    from .mergeq import MergeQueue


@mods.failed_kind("pytest")
def pytest_failures(out: str) -> list[str]:
    """The `FAILED <nodeid>` lines of pytest's short summary."""
    names = re.findall(r"^FAILED (.+?)(?: - .*)?$", out, re.MULTILINE)
    return list(dict.fromkeys(names))


async def second_look(mq: "MergeQueue", out: str) -> bool:
    """The gate command failed with `out`: True when only the failed tests were run again and passed.
    A `flaky` incident then names them. No names parsed means no rerun."""
    m = mq.cfg.merge
    if not (m.rerun_failed and m.rerun_command):
        return False
    names = mods.failed_kind.get(m.failed_kind)(out)
    if not names:
        return False
    rc, _ = await mq._run(m.rerun_command.replace("{failed}", " ".join(shlex.quote(n) for n in names)))
    if rc:
        return False
    if mq.ctl:
        mq.ctl.incident("merge-bot", 0, "flaky", "failed, then passed alone: " + ", ".join(names))
    return True
