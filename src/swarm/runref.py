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
