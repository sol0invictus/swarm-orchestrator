import time

import pytest
from conftest import HEAD, NEVER, ORG, agents, inbox, serving

from swarm import board, memory
from swarm.metrics import _asks as compute_asks

CHATTY = """
cat > /dev/null
[ -f out.txt ] && exit 0
swarm fact api-style "snake_case everywhere" > out.txt
swarm post general "starting on the parser" --working >> out.txt
swarm post general "@w2 rename load() to read()" --proposal >> out.txt
swarm digest >> out.txt
swarm recall "snake_case parser" >> out.txt
swarm record w1 >> out.txt
swarm facts >> out.txt
"""


def test_board_pushes_only_dms_mentions_and_own_threads(db):
    agents(db, ada="", adam="", bob="", cy="")
    root = board.post(db, "ada", "general", "starting the parser")
    board.post(db, "bob", "general", "unrelated chatter")
    reply = board.post(db, "bob", "general", "which grammar?", thread=root)
    nested = board.post(
        db, "cy", "general", "LL(1) I think", thread=reply
    )  # a reply to a reply joins the root
    mention = board.post(db, "bob", "backend", "ping @ada, also @adam")
    dm = board.post(db, "human", board.dm_channel("ada", "human"), "please stop")
    board.post(db, "bob", board.dm_channel("bob", "cy"), "private")

    assert db.val("SELECT thread FROM messages WHERE id=?", nested) == root
    assert inbox(db, "ada") == [dm, reply, nested, mention]  # the operator's message comes first
    assert inbox(db, "adam") == [mention]
    board.delivered(db, "ada", board.inbox(db, "ada")[1:])
    assert inbox(db, "ada") == [dm]


def test_notify_policies_and_broadcast_rules(db):
    agents(db, lena="lane:backend", quiet="none:backend", bob="backend")
    post = board.post(db, "bob", "backend", "status update, @quiet please look")
    assert inbox(db, "lena") == [post]  # lane policy: every post in its lane channel
    assert inbox(db, "quiet") == []  # none policy: agents cannot reach it
    assert (
        board.post(db, "bob", "general", "hey @all") and inbox(db, "quiet") == []
    )  # agents cannot broadcast
    wake = board.post(db, "human", "general", "@all stop and report")
    assert wake in inbox(db, "quiet") and wake in inbox(db, "lena") and wake in inbox(db, "bob")


def test_post_rules(db):
    agents(db, ada="", bob="", cy="")
    with pytest.raises(board.BoardError, match="cap is 10"):
        board.post(db, "ada", "general", "x" * 11, max_chars=10)
    with pytest.raises(board.BoardError, match="not part of that DM"):
        board.post(db, "ada", board.dm_channel("bob", "cy"), "hi")
    with pytest.raises(board.BoardError, match="is not in"):
        board.post(db, "ada", "general", "reply", thread=999)
    assert not board.can_access("ada", board.dm_channel("bob", "cy"))
    assert board.can_access("human", board.dm_channel("bob", "cy"))


def test_questions_stay_open_until_answered_and_important_messages_come_first(db):
    agents(db, ada="", bob="", cy="")
    db.x("UPDATE agents SET boss='cy' WHERE name='ada'")
    chatter = board.post(db, "bob", "general", "fyi @ada")
    ask = board.post(db, "bob", "general", "@ada which port?", kind="question")
    stuck = board.post(db, "bob", board.dm_channel("ada", "bob"), "need the schema", kind="blocker")
    order = board.post(db, "cy", "general", "@ada drop that, do the parser")
    stop = board.post(db, "human", board.dm_channel("ada", "human"), "pause")
    # The manager and the operator first, then what needs an answer, then the rest.
    assert inbox(db, "ada") == [order, stop, ask, stuck, chatter]
    assert "question: answer with `swarm reply" in board.render(board.inbox(db, "ada")[2])
    with pytest.raises(board.BoardError, match="needs someone to answer"):
        board.post(db, "bob", "general", "anyone?", kind="question")
    with pytest.raises(board.BoardError, match="a message is one of"):
        board.post(db, "bob", "general", "@ada hi", kind="shout")

    assert [m["id"] for m in board.asks(db, of="ada")] == [ask, stuck]
    board.post(db, "bob", "general", "it is urgent", thread=ask)  # the asker's own reply does not answer it
    assert [m["id"] for m in board.asks(db, by="bob")] == [ask, stuck]
    board.post(db, "ada", "general", "8080", thread=ask)
    assert db.one("SELECT answered_by FROM messages WHERE id=?", ask) == {"answered_by": "ada"}
    with pytest.raises(board.BoardError, match="only whoever asked"):
        board.resolve(db, "ada", stuck)
    board.resolve(db, "bob", stuck)
    assert board.asks(db) == []
    to_operator = board.post(db, "ada", "general", "@human may I delete the cache?", kind="question")
    assert [m["id"] for m in board.asks(db, of="human")] == [to_operator]
    got = compute_asks(db)
    assert (got["questions"], got["blockers"], got["asks_left_open"]) == (2, 1, 1)
    assert got["asks_answered_share"] == pytest.approx(1 / 3)  # a withdrawn ask was not answered


def test_pins_are_capped_per_channel(db):
    agents(db, ada="", bob="")
    first, second = (board.post(db, "ada", "general", f"rule {i}") for i in (1, 2))
    board.pin(db, "ada", first, cap=1)
    board.pin(db, "bob", first, cap=1)  # pinning it again changes nothing
    with pytest.raises(board.BoardError, match="already has 1 pins"):
        board.pin(db, "bob", second, cap=1)
    with pytest.raises(board.BoardError, match="not in a shared channel"):
        board.pin(db, "ada", board.post(db, "ada", board.dm_channel("ada", "bob"), "psst"), cap=1)
    assert [(m["id"], m["pinned_by"]) for m in board.pins(db, ["general"])] == [(first, "ada")]
    board.unpin(db, first)
    board.pin(db, "bob", second, cap=1)
    assert [m["id"] for m in board.pins(db, ["general", "backend"])] == [second]


def test_agents_ask_reply_and_pin_through_the_api(make):
    cfg, db, ctl = make(NEVER + ORG)
    with serving(cfg, db, ctl) as (call, _):
        ask = call(
            "w1", "POST", "/api/dm", {"to": "lead1", "body": "which style guide?", "kind": "question"}
        )[1]["id"]
        prompt = ctl._next_prompt(ctl.specs["lead1"], db.agent("lead1"))
        assert f"msg {ask}, question: answer with `swarm reply {ask}`" in prompt[0]
        board.delivered(db, "lead1", prompt[1])
        db.x("UPDATE agents SET turns=1, session_id='s' WHERE name='lead1'")
        again = ctl._next_prompt(ctl.specs["lead1"], db.agent("lead1"))  # it is reminded until it answers
        assert "Still waiting for your reply" in again[0] and again[2] == "nudge"
        assert call("w1", "GET", "/api/asks")[1]["asked_by_you"][0]["id"] == ask
        assert [m["id"] for m in call("lead1", "GET", "/api/asks")[1]["waiting_on_you"]] == [ask]
        assert "no message" in call("w2", "POST", f"/api/messages/{ask}/reply", {"body": "x"})[1]["detail"]
        assert call("lead1", "POST", f"/api/messages/{ask}/reply", {"body": "AP style"})[0] == 200
        assert call("lead1", "GET", "/api/asks")[1]["waiting_on_you"] == []
        assert board.inbox(db, "w1")[-1]["body"] == "AP style"

        rule = call("lead1", "POST", "/api/messages", {"channel": "team-lead1", "body": "British spelling"})[
            1
        ]["id"]
        assert call("w1", "POST", f"/api/messages/{rule}/pin")[0] == 200
        assert "no message" in call("w2", "POST", f"/api/messages/{rule}/pin")[1]["detail"]  # not its team
        assert [m["id"] for m in call("w3", "GET", "/api/pins")[1]] == [rule]
        assert call("w2", "GET", "/api/pins")[1] == []
        assert "Pinned:" in ctl._kickoff(ctl.specs["w3"], True)
        assert "British spelling" not in ctl._kickoff(ctl.specs["w2"], True)
        assert call("human", "POST", f"/api/messages/{rule}/pin", {"pinned": False})[0] == 200
        assert call("w3", "GET", "/api/pins")[1] == []


def test_posts_reach_agents_by_role_and_by_what_they_work_on(db):
    agents(db, ada="", bob="", cy="", dee="none:")
    db.x("UPDATE agents SET boss='cy' WHERE name IN ('ada', 'bob')")
    db.x("INSERT INTO tasks(title, status, owner, created) VALUES('parser', 'claimed', 'bob', 1)")
    for agent in ("bob", "dee"):
        db.x(
            "INSERT INTO submissions(agent, status, files, finished) VALUES(?, 'merged', 'src/a.py\nREADME', 1)",
            agent,
        )
    up = board.post(db, "ada", "general", "stuck on the grammar, @manager")
    mates = board.post(db, "ada", "general", "@team standup?")
    holder = board.post(db, "ada", "general", "@task:1 what is left?", kind="question")
    last = board.post(db, "ada", "general", "@owner:src/a.py why the cache?")  # dee merged it last
    assert inbox(db, "cy") == [up]
    assert db.val("SELECT sent_to FROM messages WHERE id=?", holder) == ",bob,"
    # dee takes no messages from agents; bob, who also changed that file, is shown the post
    assert inbox(db, "bob") == [holder, mates, last] and inbox(db, "dee") == []
    board.delivered(db, "bob", board.inbox(db, "bob"))

    # A post that names a task or a file is shown to whoever works on it, without waking them.
    task = board.post(db, "ada", "general", "heads up: #1 needs the new lexer")
    path = board.post(db, "ada", "general", "I am reformatting src/a.py today", kind="working")
    board.post(db, "ada", "general", "nothing to do with anyone")
    notes = board.inbox(db, "bob")
    assert [(m["id"], m["rank"]) for m in notes] == [(task, board.FYI), (path, board.FYI)]
    assert not board.wakes(notes, 0)
    direct = board.post(db, "ada", "general", "@bob look")
    assert board.wakes(board.inbox(db, "bob"), 0) and not board.wakes(board.inbox(db, "bob"), 60)
    db.x("UPDATE messages SET ts=ts-61 WHERE id=?", direct)
    assert board.wakes(board.inbox(db, "bob"), 60)  # a burst of ordinary messages waits, then costs one turn


def test_facts_digest_and_recall(db):
    agents(db, ada="", bob="")
    board.set_fact(db, "ada", "api-style", "snake_case everywhere", cap=1)
    board.set_fact(db, "bob", "api-style", "snake_case, except HTTP headers", cap=1)  # replaces it
    with pytest.raises(board.BoardError, match="already 1 facts"):
        board.set_fact(db, "bob", "ports", "8080", cap=1)
    assert [(f["body"], f["by"]) for f in board.facts(db)] == [("snake_case, except HTTP headers", "bob")]
    assert db.val("SELECT COUNT(*) FROM messages WHERE channel='facts'") == 2  # every change is kept

    board.post(db, "ada", "general", "the lexer", kind="working")
    board.post(db, "ada", "general", "the parser", kind="working")  # replaces what ada was on
    old = board.post(db, "bob", "general", "the docs", kind="working")
    db.x("UPDATE messages SET ts=ts-7200 WHERE id=?", old)  # two hours ago: no longer what bob is on
    board.post(db, "bob", "general", "the tokenizer drops tabs", kind="finding")
    ask = board.post(db, "bob", "general", "@ada which grammar?", kind="question")
    board.post(db, "bob", board.dm_channel("ada", "bob"), "a private aside")
    text = board.digest(db, None, 60)
    assert "api-style: snake_case, except HTTP headers" in text and "ada: the parser" in text
    assert "the lexer" not in text and "the docs" not in text and "private" not in text
    assert f"msg {ask}, question" in text and "the tokenizer drops tabs" in text
    assert board.digest(db, ["backend"], 60).startswith("Agreed facts")  # facts are for every channel

    db.x(
        "INSERT INTO tasks(title, status, owner, result, created) VALUES('tokenizer', 'done', 'bob', 'tabs kept', 1)"
    )
    found = memory.recall(db, "tokenizer tabs", lambda channel: not channel.startswith("dm:"), "keyword")
    assert [f["what"] for f in found[:2]] == ["#general", "task"] and found[1]["hits"] == 2  # newest first
    assert not any(
        "private" in f["text"] for f in memory.recall(db, "private aside", lambda c: c == "general")
    )
    board.set_fact(db, "ada", "api-style", "")
    assert board.facts(db) == []


def test_proposals_need_everyone_and_blockers_go_up(db):
    agents(db, ada="", bob="", cy="", dee="")
    db.x("UPDATE agents SET boss='cy' WHERE name='ada'")
    db.x("UPDATE agents SET boss='dee' WHERE name='cy'")
    idea = board.post(db, "ada", "general", "@bob @cy rename load() to read()", kind="proposal")
    board.post(db, "bob", "general", "what about callers?", thread=idea)  # talking about it settles nothing
    assert [m["id"] for m in board.asks(db, of="bob")] == [idea]
    with pytest.raises(board.BoardError, match="not put to you"):
        board.respond(db, "dee", idea, True)
    assert board.respond(db, "bob", idea, True) == "recorded (1 of 2 have accepted)"
    assert board.asks(db, of="bob") == [] and [m["id"] for m in board.asks(db, of="cy")] == [idea]
    assert board.respond(db, "cy", idea, True) == "accepted"
    assert "accepted by bob, cy" in board.inbox(db, "ada")[0]["body"] and board.asks(db, by="ada") == []
    other = board.post(db, "ada", "general", "@bob @cy drop Python 3.10", kind="proposal")
    with pytest.raises(board.BoardError, match="say why"):
        board.respond(db, "bob", other, False)
    assert board.respond(db, "bob", other, False, "CI still runs it") == "declined"
    with pytest.raises(board.BoardError, match="already settled"):
        board.respond(db, "cy", other, True)

    # A blocker nobody answers goes to the asker's manager, or past a manager who was already asked.
    one = board.post(db, "ada", "general", "@bob I need the schema", kind="blocker")
    two = board.post(db, "ada", "general", "@cy I need a decision", kind="blocker")
    board.delivered(db, "cy", board.inbox(db, "cy"))
    board.escalate(db, 15)
    assert inbox(db, "cy") == [] and inbox(db, "dee") == []  # too early
    db.x("UPDATE messages SET ts=ts-1000 WHERE id IN (?, ?)", one, two)
    board.escalate(db, 15)
    board.escalate(db, 15)  # only once
    told = [m["body"].split(" (msg")[0] for m in board.inbox(db, "cy")]
    assert told == ["ada has been blocked for 17 min with no reply from bob"]
    assert f"(msg {two})" in board.inbox(db, "dee")[0]["body"] and len(board.inbox(db, "dee")) == 1
    assert compute_asks(db)["blockers_escalated"] == 2 and compute_asks(db)["proposals_declined"] == 1


def test_agents_use_the_new_board_commands(make):
    cfg, db, ctl = make(
        HEAD + '[[agents]]\nname = "w"\nharness = "command"\ncommand = "bash {dir}/chatty.sh"\ncount = 2\n',
        {"chatty.sh": CHATTY},
    )
    with serving(cfg, db, ctl) as (call, _):
        deadline = time.time() + 30
        while time.time() < deadline and not db.one(
            "SELECT 1 FROM messages WHERE kind='proposal' AND author='w1'"
        ):
            time.sleep(0.2)
        idea = db.val("SELECT id FROM messages WHERE kind='proposal' AND author='w1'")
        assert call("w2", "POST", f"/api/messages/{idea}/respond", {"accept": True}) == (
            200,
            {"result": "accepted"},
        )
        assert call("w2", "GET", "/api/recall?q=snake_case")[1][0]["what"] == "fact"
        log = cfg.worktree("w1") / "out.txt"
        while time.time() < deadline and "(by w" not in log.read_text():  # its last command has run
            time.sleep(0.2)
    out = log.read_text()
    for line in (
        "fact api-style: recorded", "Agreed facts:", "Who is on what:", "w1: starting on the parser",
        "[fact, api-style, w", "w1 (active):", "api-style: snake_case everywhere  (by w",
    ):  # fmt: skip
        assert line in out, line
    kickoff = ctl._kickoff(ctl.specs["w2"], True)
    assert "swarm recall" in kickoff and "The board now:" in kickoff and "api-style: snake_case" in kickoff


def test_a_reply_answers_the_ask_it_replies_to_even_inside_a_thread(db):
    agents(db, w1="", w2="")
    plan = board.post(db, "w1", "general", "plan: I will split the parser")
    asked = board.post(db, "w2", "general", "@w1 which module owns the lexer?", thread=plan, kind="question")
    board.post(
        db, "w1", "general", "the lexer lives in lex.py", thread=asked
    )  # what `swarm reply <id>` sends
    assert board.asks(db, by="w2") == [] and board.asks(db, of="w1") == []
    assert db.val("SELECT answered_by FROM messages WHERE id=?", asked) == "w1"


def test_a_dm_is_between_its_author_and_one_other_in_reach(db):
    agents(db, ada="", bob="", cy="")
    for channel, why in (
        ("dm:ada:bob:cy", "between you and one other"),
        ("dm:bob:ada", "between you and one other"),  # not the channel `swarm dm` makes
        ("dm:ada:ada", "between you and one other"),
        ("dm:ada:zed", "no such recipient 'zed'"),
        ("dm:ada:cy", "you can only message: bob"),
    ):
        with pytest.raises(board.BoardError, match=why):
            board.post(db, "ada", channel, "hi", reach={"bob"})
    assert board.post(db, "ada", "dm:ada:bob", "hi", reach={"bob"}) and board.post(
        db, "ada", "dm:ada:human", "hi"
    )
    with pytest.raises(board.BoardError, match="you can only post in: #team-bob"):
        board.post(db, "ada", "general", "hi", channels={"team-bob"})
