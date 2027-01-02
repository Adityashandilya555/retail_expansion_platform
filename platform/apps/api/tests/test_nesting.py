"""Issue 749: the running app says where a request asks for a second connection."""

import asyncio
import logging

import pytest

from zm_api import db_tls, nesting
from zm_api.nesting import found  # before `_nested` takes its place

APP = {"__name__": "zm_api.made_up"}
CODE = """
async def outer(db, then):
    async with db.connect() as conn:
        conn.sync_connection, conn.closed = object(), False  # as one the pool gave
        await then(db)

async def inner(db):
    db.connect()
    async with db.begin():
        pass

async def nothing(db):
    pass
"""


def test_a_second_connection_is_logged_once_with_both_places(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, nested: list[str]
) -> None:
    class Conn:
        sync_connection, closed = None, False

        def __init__(self, engine: object) -> None:
            self.engine = engine

        async def __aenter__(self) -> "Conn":
            return self

        async def __aexit__(self, *_: object) -> None:
            self.closed = True

        def begin(self) -> "Conn":
            return self

    monkeypatch.setattr(nesting.WatchedEngine, "_connection_cls", Conn)
    monkeypatch.setattr(nesting, "found", found)
    app = dict(APP)
    exec(compile(CODE, "/srv/zm_api/made_up.py", "exec"), app)
    one, other = (db_tls.engine("postgresql+asyncpg://zm@localhost/x") for _ in range(2))

    with caplog.at_level(logging.WARNING, logger="zm_api.nesting"):
        asyncio.run(app["outer"](one, app["nothing"]))
        asyncio.run(app["outer"](one, lambda _: app["inner"](other)))  # another database's
        assert caplog.messages == []
        for _ in range(2):
            asyncio.run(app["outer"](one, app["inner"]))
    [first, second] = caplog.messages
    assert "asked for at made_up.inner:8 < made_up.outer:5 while holding" in first
    assert "made_up.inner:9" in second and second.endswith("from made_up.outer:3")
