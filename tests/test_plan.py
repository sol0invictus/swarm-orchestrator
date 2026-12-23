import subprocess
import sys

import pytest

from swarm import cli, plan

ANSWER = {
    "name": "notes",
    "agents": [
        {"name": "writer", "prompt": "Write."},
        {"name": "checker", "prompt": "Check.", "can_verify": True},
    ],
    "tasks": [{"title": "edit chapters/one.md"}],
}


def git(repo, *args):
    subprocess.run(["git", "-C", str(repo), "-c", "user.email=a@b", "-c", "user.name=a", *args], check=True)


@pytest.fixture
def book(tmp_path):
    repo = tmp_path / "book"
    (repo / "chapters").mkdir(parents=True)
    (repo / "README.md").write_text("# A book about tides\nChapters live in chapters/.\n")
    for i in range(100):
        (repo / "chapters" / f"c{i:03}.md").write_text("text")
    git(repo, "init", "-q")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "first chapters")
    return repo


def test_workspace_summary_is_bounded_and_not_about_code(book):
    text = plan.workspace(book)
    assert "101 files" in text and ".md x101" in text
    assert "chapters/c000.md" in text and "chapters/c099.md" not in text and "and 41 more" in text
    assert "A book about tides" in text and "first chapters" in text
    assert "tested" not in text
    (book / "pytest.ini").write_text("")
    git(book, "add", ".")
    assert "how it seems to be tested: pytest" in plan.workspace(book)


def test_workspace_summary_of_an_empty_folder(tmp_path):
    assert "nothing exists yet" in plan.workspace(tmp_path)


def test_plan_shows_the_planner_the_workspace(book, monkeypatch):
    asked = []
    monkeypatch.setattr("swarm.judge.ask", lambda h, m, prompt: asked.append(prompt) or ANSWER)
    out = book.parent / "swarm.toml"
    plan.propose("Finish the book", out, "book", "claude", "", 4, 10)
    assert "chapters/c000.md" in asked[0] and "A book about tides" in asked[0]
    assert "[limits]" in out.read_text()


def go(monkeypatch, book, *args, answer=""):
    monkeypatch.setattr("swarm.judge.ask", lambda h, m, prompt: ANSWER)
    served = []
    monkeypatch.setattr("swarm.cliutil.serve", lambda a, headless: served.append(a.config))
    monkeypatch.setattr("builtins.input", lambda prompt: answer)
    out = str(book.parent / "swarm.toml")
    monkeypatch.setattr(sys, "argv", ["swarm", "go", "Finish", "--out", out, "--repo", "book", *args])
    return out, served


def test_go_asks_before_it_serves(book, monkeypatch, capsys):
    _, served = go(monkeypatch, book, answer="n")
    with pytest.raises(SystemExit, match="not started"):
        cli.main()
    assert served == [] and "writer" in capsys.readouterr().out


def test_go_serves_on_yes(book, monkeypatch, capsys):
    out, served = go(monkeypatch, book, "--yes")
    cli.main()
    assert served == [out]
    shown = capsys.readouterr().out
    assert "[[tasks]]" in shown and "[limits]" in shown


@pytest.mark.parametrize(
    ("answer", "said"),
    [
        (
            {"agents": [{"name": "w", "count": 40}, {"name": "c", "can_verify": True}]},
            "41 agents, and at most 2",
        ),
        ({"tasks": [{"title": "a", "deps": [2]}, {"title": "b", "deps": [1]}]}, "2 is not an earlier task"),
        (
            {"agents": [{"name": "w"}, {"name": "c", "can_verify": True}, {"name": "d", "can_verify": True}]},
            "exactly one verifier",
        ),
    ],
)
def test_a_plan_that_does_not_fit_the_request_is_refused(book, monkeypatch, answer, said):
    monkeypatch.setattr("swarm.judge.ask", lambda h, m, prompt: {**ANSWER, **answer})
    out = book.parent / "swarm.toml"
    with pytest.raises(ValueError, match=said):
        plan.propose("Finish the book", out, "book", "claude", "", 2 if "41" in said else 4, 10)
    assert not out.exists()


def test_a_template_with_count_0_is_kept(book, monkeypatch):
    spare = {"agents": [*ANSWER["agents"], {"name": "spare", "count": 0, "prompt": "Stand by."}]}
    monkeypatch.setattr("swarm.judge.ask", lambda h, m, prompt: {**ANSWER, **spare})
    out = book.parent / "swarm.toml"
    plan.propose("Finish the book", out, "book", "claude", "", 4, 10)
    assert 'name = "spare"\nharness = "claude"\ncount = 0' in out.read_text()
