"""Issue 747, part 1: at most `reassign.AT_ONCE` changes of a client's cases run at once in a
process, so that a slow engine leaves connections of its vault to everyone else."""

import asyncio
import uuid
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import pytest

from zm_api import handovers, reassign
from zm_api.context import VAULT_POOL


class Vault:
    """A vault's pool: who holds a connection of it, and the advisory locks they took."""

    def __init__(self) -> None:
        self.open, self.most = 0, 0
        self.locked: set[str] = set()

    @asynccontextmanager
    async def connect(self) -> Any:
        self.open += 1
        self.most = max(self.most, self.open)
        try:
            yield Conn(self)
        finally:
            self.open -= 1


class Conn:
    def __init__(self, vault: Vault) -> None:
        self.vault = vault

    async def execute(self, sql: Any, params: Any) -> Any:
        key, got = params["k"], True
        if "unlock" in str(sql):
            self.vault.locked.discard(key)
        else:
            got = key not in self.vault.locked
            self.vault.locked.add(key)
        return SimpleNamespace(scalar_one=lambda: got)

    async def commit(self) -> None: ...

    async def rollback(self) -> None: ...

    @asynccontextmanager
    async def begin_nested(self) -> Any:
        yield


def case(n: int) -> uuid.UUID:
    return uuid.UUID(int=n)


async def settle() -> None:
    """Everyone who can go on without time passing has."""
    for _ in range(50):
        await asyncio.sleep(0)


class Changes:
    """Changes of cases that each last until `end`."""

    def __init__(self, vault: Vault | None = None) -> None:
        self.vault = vault or Vault()
        self.ctx: Any = SimpleNamespace(db=self.vault)
        self.began: list[int] = []
        self.ends: dict[int, asyncio.Event] = {}
        self.tasks: list[asyncio.Task[None]] = []

    async def _change(self, n: int, on: int, **how: Any) -> None:
        async with reassign.moving(self.ctx, case(on), **how):
            self.began.append(n)
            await self.ends[n].wait()

    async def begin(self, n: int, on: int | None = None, **how: Any) -> asyncio.Task[None]:
        self.ends[n] = asyncio.Event()
        task = asyncio.create_task(self._change(n, n if on is None else on, **how))
        self.tasks.append(task)
        await settle()
        return task

    async def end(self, *which: int) -> None:
        for n in which:
            self.ends[n].set()
        await settle()


def run(work: Any) -> None:
    asyncio.run(asyncio.wait_for(work, 5))


def test_it_leaves_connections_for_everyone_else() -> None:
    assert 1 < reassign.AT_ONCE < VAULT_POOL - 1


def test_at_most_three_at_once_and_in_the_order_they_came() -> None:
    async def work() -> None:
        c = Changes()
        for n in range(8):
            await c.begin(n)
        assert c.began == [0, 1, 2]
        assert c.vault.open == reassign.AT_ONCE  # whoever waits holds no connection
        await c.end(1)
        assert c.began == [0, 1, 2, 3]
        await c.end(0, 2, 3)
        assert c.began == [0, 1, 2, 3, 4, 5, 6]
        await c.end(*range(8))
        await asyncio.gather(*c.tasks)
        assert c.began == list(range(8))
        assert (c.vault.most, c.vault.open, c.vault.locked) == (reassign.AT_ONCE, 0, set())

    run(work())


def test_those_waiting_for_one_busy_case_hold_up_no_other() -> None:
    async def work() -> None:
        c = Changes()
        await c.begin(0, on=0)
        waiting = [await c.begin(n, on=0) for n in range(1, 6)]
        await c.begin(7)
        await c.begin(8)
        assert c.began == [0, 7, 8]
        await c.end(*c.ends)
        await asyncio.gather(*waiting)  # and each has the case in the end
        assert sorted(c.began) == [0, 1, 2, 3, 4, 5, 7, 8]

    run(work())


@pytest.mark.parametrize("up_to", [None, 0])
def test_waiting_for_a_turn_is_not_waiting_for_the_case(
    monkeypatch: pytest.MonkeyPatch, up_to: float | None
) -> None:
    """`Busy` says that someone else is changing the case: not so while the line was long."""
    monkeypatch.setattr(reassign, "LOCK_WAIT", 0.05)

    async def work() -> None:
        c = Changes()
        for n in range(3):
            await c.begin(n)
        last = await c.begin(3, up_to=up_to)
        await asyncio.sleep(0.1)
        await c.end(*range(4))
        await last
        assert c.began == [0, 1, 2, 3]

    run(work())


def test_a_change_that_fails_or_is_given_up_gives_its_turn_back() -> None:
    async def work() -> None:
        c = Changes()
        running = [await c.begin(n) for n in range(3)]
        given_up = await c.begin(3)
        given_up.cancel()
        running[0].cancel()
        await settle()
        with pytest.raises(ValueError):
            async with reassign.moving(c.ctx, case(9)):
                raise ValueError
        for n in (4, 5):
            await c.begin(n)
        assert c.began == [0, 1, 2, 4]
        await c.end(1, 2, 4, 5)
        assert c.began == [0, 1, 2, 4, 5]
        await asyncio.gather(*c.tasks, return_exceptions=True)

    run(work())


def test_a_change_on_a_connection_already_held_waits_for_no_turn() -> None:
    """It would keep the connection while it waits, and those with a turn may wait for its locks."""

    async def work() -> None:
        c = Changes()
        for n in range(3):
            await c.begin(n)
        async with reassign.moving(c.ctx, case(8), on=Conn(c.vault)):  # type: ignore[arg-type]
            pass
        within = handovers.on(c.ctx, Conn(c.vault))  # type: ignore[arg-type]
        async with reassign.moving(within, case(9)):
            pass
        await c.end(*range(3))

    run(work())


def test_each_client_has_its_own() -> None:
    async def work() -> None:
        one, other = Changes(), Changes()
        for n in range(4):
            await one.begin(n)
        await other.begin(0)
        assert (one.began, other.began) == ([0, 1, 2], [0])
        await one.end(*range(4))
        await other.end(0)

    run(work())
