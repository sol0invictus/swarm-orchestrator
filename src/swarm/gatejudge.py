"""The built-in acceptance judge of the merge gate: a headless model reads the change against the
criteria. A change too long for one call is read in parts, then one verdict is drawn over the parts."""

import subprocess
import time

from . import judge, mods


def split(diff: str, size: int) -> list[str]:
    """Parts of at most `size` characters: whole files packed together, a file longer than that cut."""
    parts, cur = [], ""
    for chunk in ("diff --git " + f for f in diff.split("diff --git ") if f):
        for piece in (chunk[i : i + size] for i in range(0, len(chunk), size)):
            if cur and len(cur) + len(piece) > size:
                parts.append(cur)
                cur = ""
            cur += piece
    return parts + [cur] if cur else parts


def _prompt(ctl, criteria: str, subs: list[dict], body: str) -> str:
    return (
        "You are the acceptance gate of a project. Decide whether the change below may be merged.\n\n"
        f"The project's goal:\n{ctl.cfg.run.goal}\n\nAcceptance criteria:\n{criteria}\n\n"
        f"The change: {'; '.join(s['title'] for s in subs)}\n\n{body}\n\n"
        'Answer with JSON only: {"accept": true or false, "feedback": "<one or two sentences>"}'
    )


@mods.judge(
    "model",
    how="a headless model (merge.judge_harness, merge.judge_model) reads the change in parts of merge.judge_part_chars",
)
def model_judge(ctl, diff: str, criteria: str, subs: list[dict]) -> tuple[bool, str]:
    """A change longer than merge.judge_max_parts parts is refused unread: the judge accepts only what
    it read whole. A judge that cannot be run, or does not answer within the gate's time, says nothing
    about the change (Interrupted)."""
    from .mergeq import Interrupted

    m, limit = ctl.cfg.merge, ctl.cfg.limits.test_timeout_minutes * 60
    parts = split(diff, m.judge_part_chars) or [diff]
    if len(parts) > m.judge_max_parts:
        return False, (
            f"It is {len(parts)} parts of {m.judge_part_chars} characters and the judge reads at most "
            f"{m.judge_max_parts} (merge.judge_max_parts), so it cannot accept it. Submit it in smaller pieces."
        )
    deadline = time.monotonic() + (limit or float("inf"))

    def ask(body: str) -> dict:
        left = deadline - time.monotonic()
        if left <= 0:
            raise Interrupted(f"the judge did not finish within the gate's {limit / 60:g} minutes")
        try:
            return judge.ask(
                m.judge_harness, m.judge_model, _prompt(ctl, criteria, subs, body), min(300, left)
            )
        except (ValueError, OSError, subprocess.TimeoutExpired) as e:
            raise Interrupted(f"the judge could not be run ({e})") from None

    if len(parts) == 1:
        verdict = ask(diff)
    else:
        seen = []
        for i, part in enumerate(parts, 1):
            v = ask(f"Part {i} of {len(parts)} of the change:\n{part}")
            seen.append(
                f"Part {i}: {'accept' if v.get('accept') is True else 'reject'}. {v.get('feedback', '')}"
            )
        verdict = ask("A reader judged each part of the change on its own:\n" + "\n".join(seen))
    return verdict.get("accept") is True, str(verdict.get("feedback", ""))
