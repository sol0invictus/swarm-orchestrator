"""Who is asked to review: someone free before someone in the middle of a turn, and never only agents
that cannot take another turn. A review that waits on such agents is put to others (`reassign`)."""

from . import mods

GONE = "(state='exhausted' OR hold='retired')"  # takes no more turns


def ready(db, picked: list[str]) -> list[str]:
    """`picked`, those free now first, then those busy with a turn, then those out of budget or time."""
    rank = {
        r["name"]: 2 if r["gone"] else int(r["state"] == "running")
        for r in db.q(f"SELECT name, state, {GONE} AS gone FROM agents")
    }
    return sorted(picked, key=lambda n: rank.get(n, 2))


@mods.on("tick")
def reassign(ctl) -> None:
    """Ask others when nobody who was asked about a submission, and has not answered, can still answer."""
    db, mq = ctl.db, ctl.mq
    subs = db.q("SELECT * FROM submissions WHERE status='in_review' AND reviewers!='' ORDER BY id")
    if not subs:
        return
    gone = {r["name"] for r in db.q(f"SELECT name FROM agents WHERE {GONE}")}
    for s in subs:
        done = {r["reviewer"] for r in db.q("SELECT reviewer FROM reviews WHERE sub=?", s["id"])}
        waiting = set(s["reviewers"].strip(",").split(",")) - done
        others = [n for n in mq._reviewers(s["agent"]) if n not in gone | done]
        if waiting <= gone and others:
            mq._ask_review(s["id"], s["agent"], s["title"], others)
