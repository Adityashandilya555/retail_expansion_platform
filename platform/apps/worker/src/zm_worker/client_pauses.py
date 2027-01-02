"""Pausing and resuming a client (issue 732). Every running case of a paused client is held, its
clock stopped, as the owner; a resume ends those holds, and only then lets people in again."""

import asyncio
import logging
import threading
from collections.abc import Sequence
from contextlib import AsyncExitStack
from itertools import batched
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from zm_api import case_controls, registry, tasks
from zm_api.context import ClientContext, PlatformRegistry, open_context
from zm_api.errors import Conflict, NotFound

log = logging.getLogger("zm_worker.client_pauses")

CLIENTS_AT_ONCE = 7  # two platform connections each, of the pool's 15
CASES_AT_ONCE = 4
BATCH = 20  # cases between two looks at the progress
SAID = "Workspace paused"
"""What the case's history says; the owner's reason stays with us."""

# Each running case. `still`: it is held with its clock stopped. `ours`: of the holds it is under,
# the first is the pause's; a case somebody held stays on hold after the resume. `cut`: it stands
# still, or a stage of it, and nothing says so, as a worker died in between. A held case that
# changed flow is still on hold, but that ended the hold's clock (`pauses.holds`).
_CASES = """
with r as (
  select case_id, action, by_kind, clock, at, id,
    lag(action) over (partition by case_id order by at, id) as before
  from app.case_controls where action in ('hold', 'resume', 'withdraw', 'close')
), last as (select distinct on (case_id) * from r order by case_id, at desc, id desc),
first as (select distinct on (case_id) case_id, by_kind from r
  where action = 'hold' and before is distinct from 'hold' order by case_id, at desc, id desc)
select c.code, held and coalesce(h.clock, 'pause') = 'pause' and stopped and not exists (
    select from app.case_controls m where m.case_id = c.id and m.action = 'change_flow'
    and (m.at, m.id) > (h.at, h.id)) as still,
  held and f.by_kind = 'owner' as ours,
  not held and exists (select from operaton.act_ru_execution i
    where i.business_key_ = c.code and i.suspension_state_ = 2) as cut
from app.cases c
join operaton.act_ru_execution e on e.id_ = c.process_instance_id
left join last h on h.case_id = c.id
left join first f on f.case_id = c.id
cross join lateral (
  select h.action is not distinct from 'hold' as held, e.suspension_state_ = 2 as stopped
) x
where c.archived_at is null order by c.created_at, c.code
"""


async def _cases(ctx: ClientContext) -> Sequence[Any]:
    async with ctx.db.connect() as conn:
        return (await conn.execute(text(_CASES))).all()


async def _batch(
    ctx: ClientContext, codes: tuple[str, ...], resuming: bool
) -> tuple[int, str | None]:
    """How many of these cases are done, and what went wrong last."""
    async with ctx.db.connect() as conn:
        found = await tasks._cases_by_code(conn, codes)
    act = case_controls.resume_case if resuming else case_controls.hold_case
    gate = asyncio.Semaphore(CASES_AT_ONCE)
    done, error = 0, None

    async def one(case: tasks.Case) -> None:
        nonlocal done, error
        async with gate:
            try:
                await act(ctx, case, SAID, None, owner=True)
                done += 1
            except (Conflict, NotFound) as e:  # it ended or changed meanwhile: the next pass sees
                log.info("client pause: %s refused: %s", case.code, e)
            except Exception as e:  # one case's trouble isn't the others': tried again
                log.exception("client pause: %s not done", case.code)
                error = f"{case.code}: {type(e).__name__}"

    await asyncio.gather(*(one(c) for c in found.values()))
    return done, error


async def _note(
    platform: AsyncEngine, pause: Any, total: int | None, done: int, error: str | None
) -> None:
    """The progress; not that of a pause once its resume was pressed."""
    async with platform.begin() as conn:
        await conn.execute(
            text(
                "update platform.client_pauses set total = :t, done = :d, error = :e where id = :i"
                " and resume_at is not distinct from :r"
                " and (total, done, error) is distinct from (:t, :d, :e)"
            ),
            {"i": pause.id, "r": pause.resume_at, "t": total, "d": done, "e": error},
        )


def _behind(rows: Sequence[Any], resuming: bool) -> list[str]:
    return [r.code for r in rows if (r.ours or r.cut if resuming else not r.still)]


async def _go_through(platform: AsyncEngine, ctx: ClientContext, pause: Any) -> None:
    resuming = pause.resume_at is not None
    error = None
    if not resuming:  # a person's resume that was cut short: done first, then held
        await case_controls.finish_resumes(ctx)
    rows = await _cases(ctx)
    if resuming and (cut := tuple(r.code for r in rows if r.cut)):  # recorded, then woken
        _, error = await _batch(ctx, cut, False)
        rows = await _cases(ctx)
    todo = [r.code for r in rows if (r.ours if resuming else not r.still)]
    # a resume's total is fixed before its first case, so a crash doesn't shrink it
    left = len(_behind(rows, resuming))
    total = max(pause.total or 0, left) if resuming else len(rows)
    await _note(platform, pause, total, total - left, error or pause.error)
    for codes in batched(todo, BATCH):
        done, failed = await _batch(ctx, codes, resuming)
        left, error = left - done, failed or error
        await _note(platform, pause, total, total - left, error)
        if failed and not done:  # the engine is away: the next pass goes on
            return
    rows = await _cases(ctx)
    behind = _behind(rows, resuming)
    total = total if resuming else len(rows)
    if behind and error is None:  # it refused: else nothing would say what keeps the client locked
        error = f"{behind[0]}: not done yet"
    await _note(platform, pause, total, total - len(behind), error)
    if resuming and not behind:
        async with platform.begin() as conn:
            await conn.execute(
                text("update platform.client_pauses set ended_at = now() where id = :i"),
                {"i": pause.id},
            )
            await conn.execute(
                text(
                    "update platform.clients set status = 'ready', updated_at = now()"
                    " where id = :c and status = 'revoked'"
                ),
                {"c": pause.client_id},
            )


async def run_client(platform: AsyncEngine, client: registry.Client) -> None:
    """One pass over a paused client, by one worker at a time: a hold still under way in another
    would be left behind by the resume."""
    async with platform.begin() as lock:
        mine = await lock.execute(
            text("select pg_try_advisory_xact_lock(hashtext('client_pause:' || :c))"),
            {"c": str(client.id)},
        )
        if not mine.scalar_one():
            return
        # not on `lock`: a migration of these tables would wait for the pass, and sign-ins for it
        async with platform.connect() as conn:
            found = await conn.execute(
                text(
                    "select p.* from platform.client_pauses p"
                    " join platform.clients c on c.id = p.client_id"
                    " where c.id = :c and c.status = 'revoked' and p.ended_at is null"
                ),
                {"c": client.id},
            )
            pause = found.one_or_none()
            # as it is now: a restore (issue 701) may have moved it since the caller listed it
            now = await registry.get_client(conn, "id", client.id)
        if pause is None or now is None:
            return
        client = now
        try:
            async with AsyncExitStack() as stack:
                ctx = open_context(client)
                stack.push_async_callback(ctx.aclose)
                await _go_through(platform, ctx, pause)
        except Exception as e:  # its database is away: tried again
            log.exception("client pause pass failed", extra={"client": client.slug})
            await _note(platform, pause, pause.total, pause.done, type(e).__name__)


async def paused_clients(platform: AsyncEngine) -> list[registry.Client]:
    """Those with something left to do; a pause may last for weeks."""
    async with platform.connect() as conn:
        found = await conn.execute(
            text(
                "select c.* from platform.clients c"
                " join platform.client_pauses p on p.client_id = c.id"
                " where c.status = 'revoked' and p.ended_at is null"
                # once all stand still nothing starts, but a request under way as it was paused may.
                # shortcut: one saved after the last look is missed if the worker is then away till
                # the 10 minutes end; count from the last look once the API runs several replicas
                " and (p.resume_at is not null or p.error is not null"
                " or p.done is distinct from p.total or p.at > now() - interval '10 minutes')"
                " order by c.slug"
            )
        )
        return [registry.from_row(r) for r in found.mappings()]


async def watch(stop: threading.Event, every: float) -> None:
    """Until `stop`: looks for paused clients, and passes over each on its own, so a slow one
    doesn't keep another's deadlines running. Stopping puts the cases under way back."""
    reg = PlatformRegistry()
    gate = asyncio.Semaphore(CLIENTS_AT_ONCE)
    under_way: dict[UUID, asyncio.Task[None]] = {}

    async def one(client: registry.Client) -> None:
        async with gate:
            try:
                await run_client(reg.engine(), client)
            except Exception:
                log.exception("client pause pass failed", extra={"client": client.slug})

    try:
        while not stop.is_set():
            try:
                found = await paused_clients(reg.engine())
            except Exception:  # the platform database is away: what is under way goes on
                log.exception("paused clients not read")
                found = []
            under_way = {i: t for i, t in under_way.items() if not t.done()}
            for client in found:
                if client.id not in under_way:
                    under_way[client.id] = asyncio.create_task(one(client))
            await asyncio.sleep(every)
    finally:
        for task in under_way.values():
            task.cancel()
        await asyncio.gather(*under_way.values(), return_exceptions=True)
        await reg.aclose()
