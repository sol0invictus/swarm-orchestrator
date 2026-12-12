"""Generate a writing task for a swarm: a field guide to the solar system, one page per task.

Nothing here is code for the agents to write. It shows the same platform running document work:
the workspace starts empty, each task is one Markdown page, the merge gate is a format check,
another agent reviews every page, and a hidden evaluation scores coverage and a fact per page.

    python examples/make_guide.py /tmp/guide            # 20 pages, 3 index pages, 6 agents
    swarm serve /tmp/guide/swarm.toml

With --org the same guide becomes an experiment on organisation. There is no task list: a director
gets the brief, hands each section to a lead, and the leads split it into pages for their writers.
A study file next to the config runs that three-level organisation against a single manager and
against a flat swarm, from the same config, by changing only how many managers there are.

    python examples/make_guide.py /tmp/org --org --per-lane 4
    swarm serve /tmp/org/swarm.toml                     # the three-level organisation, live
    swarm study run /tmp/org/study.toml                 # three levels vs one manager vs flat
"""

import argparse
import json
from pathlib import Path

# lane -> (what the lane covers, [(page subject, a fact the hidden evaluation expects the page to mention)])
PAGES = {
    "planets": (
        "The eight planets.",
        [("Mercury", "crater"), ("Venus", "carbon dioxide"), ("Earth", "ocean"), ("Mars", "Olympus Mons"),
         ("Jupiter", "Great Red Spot"), ("Saturn", "ring"), ("Uranus", "tilt"), ("Neptune", "wind")],
    ),
    "moons": (
        "Notable moons.",
        [("The Moon", "tide"), ("Io", "volcan"), ("Europa", "ice"), ("Ganymede", "largest"),
         ("Titan", "methane"), ("Enceladus", "plume")],
    ),
    "missions": (
        "Spacecraft that explored the solar system.",
        [("Voyager 1", "interstellar"), ("Apollo 11", "Armstrong"), ("Cassini", "Saturn"),
         ("New Horizons", "Pluto"), ("Curiosity", "Gale"), ("Juno", "Jupiter")],
    ),
}  # fmt: skip

CHECK = '''"""{doc} Run from the workspace root."""
import pathlib
import re
import sys

EXPECTED = {expected!r}  # page path -> a fact it should mention; empty when only the format is checked


def problems(path: pathlib.Path) -> list[str]:
    text = path.read_text()
    words = len(re.findall(r"\\w+", text))
    return [
        why
        for bad, why in (
            (not text.startswith("# "), "must start with a '# Title' line"),
            ("## Summary" not in text, "needs a '## Summary' section"),
            ("## Key facts" not in text, "needs a '## Key facts' section"),
            (words < 120, f"has {{words}} words, needs at least 120"),
            ("TODO" in text, "still contains TODO"),
        )
        if bad
    ]


if EXPECTED:  # hidden evaluation: the share of expected pages that exist, are well formed and mention their fact
    good = 0
    for name, fact in EXPECTED.items():
        page = pathlib.Path(name)
        good += page.exists() and not problems(page) and fact.lower() in page.read_text().lower()
    print(good / len(EXPECTED))
else:  # merge gate: every page that exists must be well formed
    failed = [f"{{p}}: {{why}}" for p in sorted(pathlib.Path("pages").rglob("*.md")) for why in problems(p)]
    print("\\n".join(failed) or "all pages are well formed")
    sys.exit(1 if failed else 0)
'''


MANAGER = """You are a manager. Do not write pages yourself. Turn what you are responsible for into tasks
(at the lowest level, one page per task, with the path and what the page must cover), hand them to
your reports with `swarm assign`, review their submissions when you are asked to, and close your own
task with a result once your reports have delivered. If you report to nobody you are responsible for
the whole guide: finish by checking that every required page is merged."""

STUDY = """# The same brief under three organisations. Only the number of managers changes.
[study]
name = "org-shapes"
base = "swarm.toml"
repeats = 1
parallel = 1

[[variants]]
name = "three-levels"      # director -> one lead per section -> writers

[[variants]]
name = "one-manager"       # the director manages every writer directly
[variants.set]
{no_leads}

[[variants]]
name = "flat"              # no managers: the writers organise themselves on the board
[variants.set]
"agents.director.count" = 0
{no_leads}
"""


def slug(name: str) -> str:
    return name.lower().replace(" ", "-")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("dir")
    ap.add_argument("--per-lane", type=int, default=8, help="pages per lane, up to 8")
    ap.add_argument("--agents-per-lane", type=int, default=2)
    ap.add_argument("--org", action="store_true", help="no task list: managers split and assign the work")
    ap.add_argument("--manager-model", default="sonnet")
    ap.add_argument(
        "--protocols", action="store_true",
        help="a flat swarm that first debates a style question, then auctions the tasks",
    )  # fmt: skip
    a = ap.parse_args()
    root = Path(a.dir).resolve()
    root.mkdir(parents=True)
    tasks, expected = [], {}
    for lane, (_, pages) in PAGES.items():
        first = len(tasks) + 1
        for name, fact in pages[: a.per_lane]:
            path = f"pages/{lane}/{slug(name)}.md"
            expected[path] = fact
            tasks.append({
                "title": f"Write {path}: {name}", "lane": lane,
                "body": f"A page about {name} for a curious adult. Say what it is, what makes it notable and what is still unknown.",
            })  # fmt: skip
        tasks.append({
            "title": f"Write pages/{lane}/README.md: the index for {lane}", "lane": lane,
            "deps": list(range(first, len(tasks) + 1)),
            "body": "Read every page in this folder as merged, then write an index with a one-line description and a link for each. It follows the same page format.",
        })  # fmt: skip
    (root / "check_pages.py").write_text(
        CHECK.format(doc="Merge gate: every page is well formed.", expected={})
    )
    (root / "hidden_eval.py").write_text(
        CHECK.format(doc="Hidden evaluation of the guide.", expected=expected)
    )
    with open(root / "tasks.jsonl", "w") as f:
        f.writelines(json.dumps(t) + "\n" for t in tasks)
    lanes = "".join(f'{lane} = "{note}"\n' for lane, (note, _) in PAGES.items())
    agents = "".join(
        f'\n[[agents]]\nname = "{lane}"\nharness = "claude"\nmodel = "haiku"\nlane = "{lane}"\ncount = {a.agents_per_lane}\n'
        + (f'reports_to = "{lane}-lead"\ncan_create_tasks = true\n' if a.org else "")
        for lane in PAGES
    )
    brief, work, stop, org = "Each task is one page.", 'tasks_file = "tasks.jsonl"', "tasks_done", ""
    if a.org:
        manager = f"harness = \"claude\"\nmodel = \"{a.manager_model}\"\nprompt = '''{MANAGER}'''\n"
        agents += f'\n[[agents]]\nname = "director"\n{manager}' + "".join(
            f'\n[[agents]]\nname = "{lane}-lead"\nlane = "{lane}"\nreports_to = "director"\n{manager}'
            for lane in PAGES
        )
        brief = (
            "The guide needs these pages, and an index README.md in each folder once its pages are merged:\n"
            + "\n".join(f"  {path}" for path in expected)
        )
        work, stop = "", "quiescent"
        org = """
[org]
claim = "assigned"       # an agent with a manager works on what it is assigned
comms = "team"           # talk to your manager, your reports and your teammates
review_by = "manager"    # a manager approves the team's work
"""
        (root / "study.toml").write_text(
            STUDY.format(no_leads="\n".join(f'"agents.{lane}-lead.count" = 0' for lane in PAGES))
        )
    if a.protocols and not a.org:
        org = """
[org]
claim = "auction"        # agents bid turns for each task; the earliest expected finish wins
auction_seconds = 90

[decide]
rounds = 2               # a split first round is followed by a second, with everyone's reasons shown

[[decisions]]            # put to the whole swarm before any task can be taken
question = "What should every page end with, after the required sections?"
options = ["A '## Open questions' section", "A '## Further reading' section", "Nothing more"]
"""
    (root / "swarm.toml").write_text(f"""[run]
name = "guide"
repo = "workspace"   # does not exist yet: the swarm starts from an empty workspace
goal = \"\"\"Write a field guide to the solar system as Markdown pages under pages/. {brief}
Every page starts with a '# Title' line, has a '## Summary' section and a '## Key facts' section, and is
at least 120 words of accurate, plainly written prose. Work on one task at a time, in your lane, and
change only the page your task names.\"\"\"
{work}
stop_when = "{stop}"
stagger_seconds = 1
{org}
[merge]
test_command = "python3 {root / "check_pages.py"}"
required_reviews = 1

[eval]
command = "python3 {root / "hidden_eval.py"}"
every_merges = 3

[limits]
max_turns = {30 if a.org else 10}
max_claimed_tasks = 1
max_parallel = 8
max_run_minutes = 30
max_run_usd = {8 if a.org else 3}

[lanes]
{lanes}{agents}""")
    size = a.agents_per_lane * len(PAGES) + (1 + len(PAGES) if a.org else 0)
    print(f"guide with {len(expected)} pages, {0 if a.org else len(tasks)} tasks, {size} agents in {root}")
    if a.org:
        print(f"study: swarm study run {root / 'study.toml'}")
    print(f"next: swarm serve {root / 'swarm.toml'}")


if __name__ == "__main__":
    main()
