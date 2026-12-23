"""The built-in acceptance judge of the merge gate: a headless model reads the change against the
criteria. A change too long for one call is read in parts, then one verdict is drawn over the parts."""

import subprocess

from . import board, judge, mods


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
    m = ctl.cfg.merge
    parts = split(diff, m.judge_part_chars) or [diff]
    read, unread = parts[: m.judge_max_parts], len(parts[m.judge_max_parts :])
    try:
        if len(parts) == 1:
            verdict = judge.ask(m.judge_harness, m.judge_model, _prompt(ctl, criteria, subs, diff))
        else:
            seen = []
            for i, part in enumerate(read, 1):
                v = judge.ask(
                    m.judge_harness, m.judge_model,
                    _prompt(ctl, criteria, subs, f"Part {i} of {len(parts)} of the change:\n{part}"),
                )  # fmt: skip
                seen.append(
                    f"Part {i}: {'accept' if v.get('accept') is True else 'reject'}. {v.get('feedback', '')}"
                )
            tail = f"\n{unread} further parts were not read." if unread else ""
            body = "A reader judged each part of the change on its own:\n" + "\n".join(seen) + tail
            verdict = judge.ask(m.judge_harness, m.judge_model, _prompt(ctl, criteria, subs, body))
    except (ValueError, OSError, subprocess.TimeoutExpired) as e:
        return False, f"the judge could not be run ({e}); submit again"
    why = verdict.get("feedback", "")
    if unread:
        note = f"The judge read {len(read)} of {len(parts)} parts of this change (merge.judge_max_parts)."
        board.post(ctl.db, "merge-bot", "merges", note)
        why = f"{why} {note}".strip()
    return verdict.get("accept") is True, why
