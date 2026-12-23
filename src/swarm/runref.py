"""One way to name a run: its name, project/name, key, data directory or config file."""

from pathlib import Path


def data_dir(ref: str) -> Path | None:
    """The data directory `ref` points at when it is a path (a run's folder or a config file), else None."""
    from .config import read

    path = Path(ref)
    if (path / "swarm.db").exists():
        return path.resolve()
    if path.suffix == ".toml" and path.is_file():  # a config: a wrong one is refused with what is wrong
        found = read(path).data_dir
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

    from .hub import key_of, run_dirs

    home = Path(os.environ.get("SWARM_HOME", Path.home() / ".swarm"))
    file = home / "hub.json"
    folders = json.loads(file.read_text()).get("projects", []) if file.exists() else []
    runs: list[tuple[str, Path, str]] = []  # (project/name, data dir, name)
    for folder in dict.fromkeys(Path(f).expanduser().resolve() for f in folders):
        for d, _ in run_dirs(folder):
            try:
                con = sqlite3.connect((d / "swarm.db").as_uri() + "?mode=ro", uri=True)
                try:
                    name = dict(con.execute("SELECT key, value FROM meta")).get("run_name", d.name)
                finally:
                    con.close()
            except sqlite3.Error:
                continue
            runs.append((f"{folder.name}/{name}", d, name))
    return only(ref, [(key_of(d), d, name, full, d) for full, d, name in runs])


def only(ref: str, runs: list[tuple]):
    """The one run `ref` names among `runs`, each (key, folder, name, project/name, what to return)."""
    hits = [r for r in runs if ref in (r[0], r[2], r[3])]
    if len(hits) > 1:
        which = "; ".join(f"{r[0]} ({r[1]})" for r in hits)
        raise ValueError(f"several runs are called {ref}: name one by its key or its folder: {which}")
    if not hits:
        names = ", ".join(sorted(r[3] for r in runs)) or "none yet"
        raise ValueError(f"no run is called {ref}. Runs: {names}")
    return hits[0][4]
