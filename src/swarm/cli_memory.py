"""`swarm memory`: what a project remembers across runs (<project>/.swarm/memory.db), for the operator."""

import sys
from pathlib import Path

from . import lessons


def add(sub) -> None:
    p = sub.add_parser(
        "memory", help="what the project's runs remember: list, forget <id>, export, import <file>"
    )
    p.add_argument("action", choices=["list", "forget", "export", "import"])
    p.add_argument("arg", nargs="?", help="a lesson id (forget) or a file (import; - for stdin)")
    p.add_argument(
        "--project", default=".", help="the project folder, where .swarm/memory.db is (default: here)"
    )


def run(a) -> None:
    where = Path(a.project) / ".swarm"
    try:
        act(a, where)
    except (lessons.StoreError, OSError) as e:
        sys.exit(f"swarm: {e}")


def act(a, where: Path) -> None:
    if a.action == "list":
        for r in lessons.listing(where):
            print(
                f"{r['id']:>3} shown {r['shown']}, first-time merges {r['first']}, idle {r['idle']} runs"
                f" [{r['origin']}, {r['run']}] {r['text']}" + (f" ({r['about']})" if r["about"] else "")
            )
    elif a.action == "export":
        sys.stdout.write(lessons.export(where))
    elif not a.arg:
        sys.exit(f"swarm: memory {a.action} needs {'a lesson id' if a.action == 'forget' else 'a file'}")
    elif a.action == "forget":
        if not a.arg.isdigit():
            sys.exit(
                f"swarm: memory forget needs a lesson id (a number from `swarm memory list`), not {a.arg!r}"
            )
        print("forgotten" if lessons.forget(where, int(a.arg)) else f"no lesson {a.arg}")
    else:
        text = sys.stdin.read() if a.arg == "-" else Path(a.arg).read_text()
        print("imported {} lessons, {} facts".format(*lessons.import_(where, text)))
