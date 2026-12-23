"""`swarm guard`: the hook a harness runs before each tool call. Exit 2 refuses the call and shows the
agent the reason. Any other failure would let the call through, so a guard that cannot decide refuses."""

import json
import os
import sys
from pathlib import Path

from . import guard
from .cliutil import api

REFUSED = 2


def _verdict() -> tuple[dict, str]:
    """(the tool call on stdin, why the guard refuses it or '')."""
    call = json.load(sys.stdin)
    extra = [d for d in os.environ.get("SWARM_GUARD_DIRS", "").split(os.pathsep) if d]
    rules = [r for r in os.environ.get("SWARM_GUARD_RULES", "").split(",") if r] or None
    root = guard.worktree(Path.cwd())
    why = guard.verdict(call, Path.cwd(), extra, root, rules)
    if not why and rules and (mod_rules := guard.unknown(rules)):
        if "SWARM_URL" not in os.environ:
            raise ValueError(f"rule {mod_rules[0]} comes from a mod, and SWARM_URL is not set to ask the run")
        body = {"call": call, "cwd": str(Path.cwd()), "roots": [str(r) for r in guard.roots(root, extra)]}
        why = api("POST", "/api/guard/rules", {**body, "rules": mod_rules})["why"]
    return call, why


def run() -> int:
    call = {}
    try:
        call, why = _verdict()
    except (Exception, SystemExit) as e:  # noqa: BLE001 - whatever fails, the guard did not decide
        why = f"the guard could not decide, so the call is refused: {' '.join(str(e).split()) or type(e).__name__}"
    if not why:
        return 0
    if "SWARM_URL" in os.environ:
        try:
            api("POST", "/api/guard", {"why": why, "call": call.get("tool_input")})
        except (Exception, SystemExit):  # noqa: BLE001, S110 - the refusal stands without its record
            pass
    print(f"swarm guard: {why}", file=sys.stderr)
    return REFUSED
