"""Pausing and resuming a client (issue 732). Every running case of a paused client is held, its
clock stopped, as the owner; a resume ends those holds, and only then lets people in again."""

import asyncio
import logging
from dataclasses import replace
from itertools import batched
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from zm_api import case_controls, registry, tasks
from zm_api.context import ClientContext, PlatformRegistry, Resolver
from zm_api.errors import Conflict, NotFound

log = logging.getLogger("zm_worker.client_pauses")

CLIENTS_AT_ONCE = 4
CASES_AT_ONCE = 4
BATCH = 20  # cases between two looks at the progress
SAID = "Workspace paused"
"""What the case's history says; the owner's reason stays with us."""

# Each running case. `still`: it is held with its clock stopped. `ours`: this pause holds it and
# nobody did before; a case somebody held stays on hold after the resume.
_CASES = """
with r as (
  select case_id, action, by_kind, clock, at, id,
    lag(action) over (partition by case_id order by at, id) as before
  from app.case_controls
  where action in ('hold', 'resume', 'withdraw', 'close', 'change_flow')
), last as (select distinct on (case_id) * from r order by case_id, at desc, id desc)
select c.code,
  coalesce(h.action = 'hold' and coalesce(h.clock, 'pause') = 'pause', false)
    and e.suspension_state_ = 2 as still,
  coalesce(h.action = 'hold' and h.by_kind = 'owner' and h.before is distinct from 'hold', false)
    as ours
from app.cases c
join operaton.act_ru_execution e on e.id_ = c.process_instance_id
left join last h on h.case_id = c.id
where c.archived_at is null order by c.created_at, c.code
"""


async def _todo(ctx: ClientContext, resuming: bool) -> tuple[list[str], int]:
    """The cases still to hold, or to let go on, and how many run."""
    async with ctx.db.connect() as conn:
        rows = (await conn.execute(text(_CASES))).all()
    return [r.code for r in rows if (r.ours if resuming else not r.still)], len(rows)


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
            except (Conflict, NotFound):  # it ended or changed meanwhile: the next pass sees
                pass
            except Exception as e:  # one case's trouble isn't the others': tried again
                log.exception("client pause: %s not done", case.code)
                error = f"{case.code}: {type(e).__name__}"

    await asyncio.gather(*(one(c) for c in found.values()))
    return done, error


async def _note(
    platform: AsyncEngine, pause: int, total: int | None, done: int, error: str | None
) -> None:
    async with platform.begin() as conn:
        await conn.execute(
            text(
                "update platform.client_pauses set total = :t, done = :d, error = :e where id = :i"
                " and (total, done, error) is distinct from (:t, :d, :e)"
            ),
            {"i": pause, "t": total, "d": done, "e": error},
        )


async def _go_through(platform: AsyncEngine, ctx: ClientContext, pause: Any) -> None:
    resuming = pause.resume_at is not None
    if not resuming:  # a person's resume that was cut short: done first, then held
        await case_controls.finish_resumes(ctx)
    todo, running = await _todo(ctx, resuming)
    # a resume's total is fixed before its first case, so a crash doesn't shrink it
    total = running if not resuming else len(todo) if pause.total is None else pause.total
    left, error = len(todo), None
    await _note(platform, pause.id, total, total - left, pause.error)
    for codes in batched(todo, BATCH):
        done, failed = await _batch(ctx, codes, resuming)
        left, error = left - done, failed or error
        await _note(platform, pause.id, total, total - left, error)
        if failed and not done:  # the engine is away: the next pass goes on
            return
    await _note(platform, pause.id, total, total - left, error)
    if resuming and not (await _todo(ctx, True))[0]:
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


async def run_client(platform: AsyncEngine, resolver: Resolver, client: registry.Client) -> None:
    """One pass over a paused client, by one worker at a time: a hold still under way in another
    would be left behind by the resume."""
    async with platform.begin() as lock:
        mine = await lock.execute(
            text("select pg_try_advisory_xact_lock(hashtext('client_pause:' || :c))"),
            {"c": str(client.id)},
        )
        if not mine.scalar_one():
            return
        found = await lock.execute(
            text(
                "select p.* from platform.client_pauses p"
                " join platform.clients c on c.id = p.client_id"
                " where c.id = :c and c.status = 'revoked' and p.ended_at is null"
            ),
            {"c": client.id},
        )
        pause = found.one_or_none()
        if pause is None:
            return
        try:
            # the resolver refuses a paused client, to everybody else
            ctx = await resolver.context(replace(client, status="ready"))
            await _go_through(platform, ctx, pause)
        except Exception as e:  # its database is away: tried again
            log.exception("client pause pass failed", extra={"client": client.slug})
            await _note(platform, pause.id, pause.total, pause.done, type(e).__name__)


async def run_all() -> None:
    reg = PlatformRegistry()
    resolver = Resolver(reg)
    gate = asyncio.Semaphore(CLIENTS_AT_ONCE)
    try:
        async with reg.engine().connect() as conn:
            found = await conn.execute(
                text(
                    "select c.* from platform.clients c"
                    " join platform.client_pauses p on p.client_id = c.id"
                    " where c.status = 'revoked' and p.ended_at is null order by c.slug"
                )
            )
            rows = [registry.from_row(r) for r in found.mappings()]

        async def one(client: registry.Client) -> None:
            async with gate:
                await run_client(reg.engine(), resolver, client)

        await asyncio.gather(*(one(r) for r in rows))
    finally:
        await resolver.aclose()


def run_once() -> None:
    asyncio.run(run_all())
