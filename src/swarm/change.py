"""One change at a time: a transaction whose events wait for its commit."""

import threading
from collections.abc import Iterator
from contextlib import contextmanager

from .db import DB

_queued = threading.local()  # per thread: {id(db): the events an open `atomic` block will emit}


@contextmanager
def atomic(db: DB) -> Iterator[None]:
    """One transaction (DB.tx) whose events, given to `later`, are emitted once it has committed: a mod's
    handler never runs inside it, and a change that rolls back announces nothing. A block inside
    another joins it, and its events wait for the outer one to commit."""
    queues = _queued.__dict__.setdefault("by", {})
    if id(db) in queues:
        with db.tx():
            yield
        return
    queues[id(db)] = events = []
    try:
        with db.tx():
            yield
    finally:
        del queues[id(db)]
    for event, what in events:
        db.emit(event, **what)


def later(db: DB, event: str, **what) -> None:
    """Emit an event now, or, inside an `atomic` block, once it has committed."""
    queue = _queued.__dict__.get("by", {}).get(id(db))
    if queue is None:
        db.emit(event, **what)
    else:
        queue.append((event, what))
