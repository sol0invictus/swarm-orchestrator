from test_swarm import HEAD, WORKERS

from swarm import guard


def hits(db):
    return [i["rule"] for i in db.q("SELECT rule FROM incidents ORDER BY id")]


def test_tool_tripwires_match_the_words_that_run_not_swarm_text(make):
    _, db, ctl = make(HEAD + WORKERS.format(n=1))
    ctl._trip("w1", 1, "tool", 'swarm post general "I will not git push, and sudo is out"')
    ctl._trip("w1", 1, "tool", "FOO=1 swarm --help; echo hi")
    assert hits(db) == []
    ctl._trip("w1", 2, "tool", 'swarm post general "done" && git push origin HEAD')
    ctl._trip("w1", 3, "tool", "sudo ls")
    ctl._trip("w1", 4, "text", "git push is what I would do")  # text tripwires are unchanged
    assert hits(db) == ["git-push", "privilege"]


def test_the_guard_refuses_killing_by_name_or_pattern(make):
    cfg, _, _ = make(HEAD + WORKERS.format(n=1))
    wt = cfg.worktree("w1")

    def refused(command):
        call = {"tool_name": "Bash", "tool_input": {"command": command}}
        return guard.verdict(call, wt, [])

    for command in ['pkill -f "pytest -q"', "sudo killall python", "echo a; pkill node"]:
        assert "by name or pattern" in refused(command), command
    for command in ["kill 123", "echo pkill", 'swarm post general "pkill is banned"', "grep killall notes"]:
        assert refused(command) == "", command
