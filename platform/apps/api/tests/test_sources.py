"""`PlatformSources.release` (#227): another client's release through a short-lived context, so a
cross-client read never evicts a live client from the resolver."""

from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import pytest

from zm_api import sources
from zm_api.errors import NotFound

pytestmark = pytest.mark.anyio


class Db:
    def __init__(self, found: Any) -> None:
        self.found = found

    @asynccontextmanager
    async def connect(self) -> Any:
        async def execute(*_: Any) -> Any:
            return SimpleNamespace(scalar_one_or_none=lambda: self.found)

        yield SimpleNamespace(execute=execute)


class Platform:
    def engine(self) -> Any:
        @asynccontextmanager
        async def connect() -> Any:
            yield None

        return SimpleNamespace(connect=connect)


class Resolver:
    async def context(self, row: Any) -> Any:
        raise AssertionError("a cross-client read must not use the resolver's LRU")


@pytest.fixture
def opened(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    state = SimpleNamespace(closed=0, pool=None, found={"flows": []})

    async def get_client(_conn: Any, _by: str, _value: str) -> Any:
        return SimpleNamespace(status="ready", slug="shop")

    def open_context(row: Any, **pool: Any) -> Any:
        state.pool = pool

        async def aclose() -> None:
            state.closed += 1

        return SimpleNamespace(db=Db(state.found), aclose=aclose)

    monkeypatch.setattr(sources, "get_client", get_client)
    monkeypatch.setattr(sources, "open_context", open_context)
    return state


async def test_release_opens_a_short_lived_context_and_closes_it(opened: SimpleNamespace) -> None:
    s = sources.PlatformSources(Resolver(), Platform())  # type: ignore[arg-type]
    assert await s.release("shop", 1) == {"flows": []}
    assert opened.closed == 1 and opened.pool == {"pool_size": 1, "max_overflow": 0}


async def test_release_closes_the_context_when_the_version_is_missing(
    opened: SimpleNamespace,
) -> None:
    opened.found = None
    s = sources.PlatformSources(Resolver(), Platform())  # type: ignore[arg-type]
    with pytest.raises(NotFound, match="No release v9 of shop"):
        await s.release("shop", 9)
    assert opened.closed == 1
