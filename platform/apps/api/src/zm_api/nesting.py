"""A connection asked for while the same request holds another of that pool (#749). Five requests
that do so hold a client's whole pool and wait for each other: one is enough. This finds them, in
the API and the worker, and fixes nothing: each pair of places is logged once per process, and the
tests fail on one (`conftest.nested`). What runs on a connection it has: `handovers.on`, `reading`.
"""

import logging
import sys
from contextvars import ContextVar

from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine
from sqlalchemy.pool import NullPool

_log = logging.getLogger(__name__)

ON_PURPOSE: dict[str, tuple[set[str] | None, str]] = {
    "agent/loop._claimed": (None, "one turn of a conversation at a time; what it says is kept"),
    "org_moves.finish": (
        {"org_moves._finish"},
        "one finisher at a time; each step moved is recorded on its own",
    ),
    "migration.start": (None, "one move at a time; the move before it is settled on its own"),
    "repair.repair": (
        {"repair._reopen"},
        "the case's lock is held; the new process is linked in a transaction of its own, on a"
        " connection taken before the engine restarts the case",
    ),
    "rehearsal._casting": (None, "one cast is made at a time, by an owner"),
    "tasks.reconcile": ({"reassign.moving"}, "the worker's pass, one task after another"),
}
"""These still do, each for a lock or a write that has to outlive what runs within it. By the
function that holds the connection: which functions may take another meanwhile (None: whatever it
runs), and why."""

_held: ContextVar[tuple[tuple[AsyncConnection, str], ...]] = ContextVar("held", default=())
"""The connections the running request took, and where. A task it starts inherits them; two tasks
side by side don't count against each other."""
_told: set[tuple[str, str]] = set()


class WatchedEngine(AsyncEngine):
    """`begin` asks `connect` too."""

    def connect(self) -> AsyncConnection:
        conn = super().connect()
        if isinstance(self.pool, NullPool):  # nobody waits for one of these
            return conn
        place = _place()
        held = [(c, p) for c, p in _held.get() if c.sync_connection is not None and not c.closed]
        for other, holder in held:
            if not holder or not place or other.engine.pool is not self.pool:
                continue
            allowed, _ = ON_PURPOSE.get(_function(holder), (set(), ""))
            if allowed is not None and _function(place) not in allowed:
                found(place, holder)
        _held.set((*held, (conn, place)))
        return conn


def found(place: str, holder: str) -> None:
    if (place, holder) in _told:
        return
    _told.add((place, holder))
    _log.warning("a second connection asked for at %s while holding the one from %s", place, holder)


def _place() -> str:
    """Where the app is: `module.function:line`, innermost first; empty outside of it."""
    out: list[str] = []
    frame = sys._getframe(2)
    while frame is not None and len(out) < 4:
        code = frame.f_code
        for app in ("/zm_api/", "/zm_worker/"):
            if app in code.co_filename:
                module = code.co_filename.rsplit(app, 1)[1].removesuffix(".py")
                out.append(f"{module}.{code.co_name}:{frame.f_lineno}")
        frame = frame.f_back
    return " < ".join(out)


def _function(place: str) -> str:
    return place.split(":", 1)[0]
