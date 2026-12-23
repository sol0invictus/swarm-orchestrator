"""One way to name a run: its name, project/name, key, data directory or config file."""

from pathlib import Path


def data_dir(ref: str) -> Path | None:
    """The data directory `ref` points at when it is a path (a run's folder or a config file), else None."""
    from .config import load

    path = Path(ref)
    if (path / "swarm.db").exists():
        return path.resolve()
    if path.is_file():
        try:
            found = load(path).data_dir
        except (ValueError, OSError):
            return None
        return found if (found / "swarm.db").exists() else None
    return None


def as_key(ref: str) -> str:
    """`ref` with a path replaced by the run's key; a name, project/name or key stays as it is."""
    from .hub import key_of

    found = data_dir(ref)
    return key_of(found) if found else ref


def local(ref: str) -> Path:
    """The data directory of the run `ref` names (name, project/name or key), found in the project folders
    the hub remembers. Nothing is started and no server is asked: reading a run works offline."""
    import json
    import os
    import sqlite3

    from .hub import key_of

    home = Path(os.environ.get("SWARM_HOME", Path.home() / ".swarm"))
    file = home / "hub.json"
    folders = json.loads(file.read_text()).get("projects", []) if file.exists() else []
    runs: list[tuple[str, Path, str]] = []  # (project/name, data dir, name)
    for folder in map(Path, folders):
        root = folder / ".swarm"
        dirs = [db.parent for db in root.glob("*/swarm.db")] + [
            db.parent for db in root.glob("studies/*/*/swarm.db")
        ]
        for d in dirs:
            try:
                con = sqlite3.connect((d / "swarm.db").as_uri() + "?mode=ro", uri=True)
                try:
                    name = dict(con.execute("SELECT key, value FROM meta")).get("run_name", d.name)
                finally:
                    con.close()
            except sqlite3.Error:
                continue
            runs.append((f"{folder.name}/{name}", d, name))
    hits = [d for full, d, name in runs if ref in (key_of(d), name, full)]
    if len(hits) != 1:
        names = ", ".join(sorted(full for full, _, _ in runs)) or "none yet"
        problem = f"several runs are called {ref}: say project/name" if hits else f"no run is called {ref}"
        raise ValueError(f"{problem}. Runs: {names}")
    return hits[0]
