"""Advisory locks a connection holds, not a transaction (#749): whoever has one reads, writes and
calls the engine on that one connection, and no transaction stays open across a call.

Nobody queues for one in the database: a connection that waits is one less for everybody else, and a
client has five. One that isn't free is `InUse`: whoever wanted it gives back what it has, and tries
`again` from the beginning. One that can't be given back goes with its connection, which would keep
it in the pool for good."""

import asyncio
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass

from sqlalchemy import text
from sqlalchemy.exc import TimeoutError as PoolTimeout
from sqlalchemy.ext.asyncio import AsyncConnection

from zm_api.context import ClientContext

_log = logging.getLogger(__name__)
WAIT = 30.0
"""Seconds `again` goes on trying: as long as a browser waits for its answer."""


class InUse(PoolTimeout):
    """Someone else has the lock. Past `WAIT` it reads as no connection being free does: 503 "Busy,
    try again" (`errors._busy`), and the worker's next pass."""


@dataclass(frozen=True)
class Lock:
    key: str
    shared: bool = False
    extended: bool = False
    """Hashed by `hashtextextended`, as the transaction's locks on the same key are."""

    def sql(self, function: str) -> str:
        hashed = "hashtextextended(:k, 0)" if self.extended else "hashtext(:k)"
        return f"select {function}{'_shared' if self.shared else ''}({hashed})"


async def take(conn: AsyncConnection, lock: Lock) -> bool:
    """Whether it was free. It outlives the open transaction, however that ends."""
    found = await conn.execute(text(lock.sql("pg_try_advisory_lock")), {"k": lock.key})
    return bool(found.scalar_one())


async def give_back(conn: AsyncConnection, *locks: Lock, within: bool = False) -> None:
    """Also after a statement that failed: what is left open of it is rolled back. `within`: the
    caller's transaction goes on instead."""
    try:
        if not within:
            await conn.rollback()
        for lock in locks:
            await conn.execute(text(lock.sql("pg_advisory_unlock")), {"k": lock.key})
        if not within:
            await conn.commit()
    except BaseException as e:
        await conn.invalidate()
        if not isinstance(e, Exception):  # cancelled
            raise
        _log.exception("couldn't give a lock back; its connection is closed")


@asynccontextmanager
async def holding(
    ctx: ClientContext, lock: Lock | None = None, busy: Exception | None = None
) -> AsyncIterator[AsyncConnection]:
    """A connection with `lock`, for `handovers.on`; `busy`, or `InUse`, when someone has it."""
    async with ctx.db.connect() as held:
        if lock is None:
            yield held
            return
        got = await take(held, lock)
        await held.commit()
        if not got:
            raise busy or InUse
        try:
            yield held
        finally:
            await give_back(held, lock)


async def again[T](attempt: Callable[[], Awaitable[T]]) -> T:
    """What `attempt` returns, tried anew while something it needs is `InUse`. An attempt that ends
    so has changed nothing and holds nothing."""
    pause, until = 0.02, time.monotonic() + WAIT
    while True:
        try:
            return await attempt()
        except InUse:
            if time.monotonic() >= until:
                raise
        await asyncio.sleep(pause)
        pause = min(pause * 2, 0.25)
