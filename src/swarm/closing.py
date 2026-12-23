"""When an agent may call its task done (`merge.done_when_merged`): not while commits it made for it
are not merged. Closing early would free its claim, and unblock the tasks that need the work, before
the work is there."""


def only_task(mq, agent: str) -> int:
    """The task a submission without `--task` is for: the one its author holds, if it is just one."""
    held = mq.db.q("SELECT id FROM tasks WHERE status='claimed' AND owner=?", agent)
    return held[0]["id"] if mq.cfg.merge.done_when_merged and len(held) == 1 else 0


def unmerged(mq, task: dict) -> str:
    """Why the owner cannot close its task yet, or ''. A task that needed no commits is not held."""
    from .mergeq import PENDING, git

    cfg, me = mq.cfg, task["owner"]
    if not cfg.merge.done_when_merged or not me or not task["claimed"]:
        return ""
    beyond = f"{cfg.integration_branch}..{cfg.branch(me)}"
    stamps = git(cfg.run.repo, "log", "--no-merges", "--format=%ct", beyond, check=False).split()
    n = sum(int(ts) >= int(task["claimed"]) for ts in stamps)
    if not n:
        return ""
    marks = ",".join("?" * len(PENDING))
    waiting = mq.db.val(
        f"SELECT MAX(id) FROM submissions WHERE agent=? AND plant=0 AND status IN ({marks})", me, *PENDING
    )
    hint = (
        f"wait for submission {waiting} to merge, then close it"
        if waiting
        else f'run `swarm submit "<title>" --task {task["id"]}`, and the task closes when that merges'
    )
    return f"task {task['id']} has {n} commit(s) of yours that are not merged: {hint}"
