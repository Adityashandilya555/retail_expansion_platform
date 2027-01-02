"""The time a running case stood still, archived (`app.case_pauses`, issue 555) or on a hold that
pauses its clock (`app.case_controls`, issue 521): whatever is worked out from a step's or a
stage's start (days in stage, overdue, a reminder's date) leaves it out. Due dates the engine holds
are moved instead, by what ends the pause (`archives`, `case_controls`)."""

from collections.abc import Collection, Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from zm_api.context import ClientContext


@dataclass(frozen=True)
class Pause:
    start: datetime
    end: datetime | None
    """None: the case still stands still, or a restore or a resume is moving its dates."""
    client: bool = False
    """The whole client was paused (issue 732)."""


def paused(pauses: Iterable[Pause], start: datetime, end: datetime) -> timedelta:
    """How much of `start`..`end` the case stood still. Pauses of one case never overlap (`_joined`
    sees to it)."""
    return sum(
        (max(min(p.end or end, end) - max(p.start, start), timedelta(0)) for p in pauses),
        timedelta(0),
    )


def _joined(found: Iterable[Pause]) -> list[Pause]:
    """Oldest first, those that overlap as one: a held case may be archived too."""
    out: list[Pause] = []
    for p in sorted(found, key=lambda p: p.start):
        last = out[-1] if out else None
        if last is None or (last.end is not None and last.end < p.start):
            out.append(p)
        elif last.end is not None and (p.end is None or p.end > last.end):
            out[-1] = Pause(last.start, p.end)
    return out


# Archived while it ran, or on a hold that pauses its clock. Whatever else `app.case_controls`
# records neither starts nor ends a hold; a case that was closed or changed flow has no clock left.
_PAUSES = """
with r as (
  select id, case_id, action, clock, by_kind, at,
    lag(action) over (partition by case_id order by at, id) as before,
    lead(at) over (partition by case_id order by at, id) as until
  from app.case_controls
  where action in ('hold', 'resume', 'withdraw', 'close', 'change_flow')
)
select c.id, c.code, p.started_at, p.ended_at, p.archived, p.client from (
  select case_id, started_at, ended_at, true as archived, false as client from app.case_pauses
  union all select id, archived_at, null, true, false from app.cases
    where archived_at is not null and archive_state is not null
  union all select case_id, at, until, false, by_kind = 'owner' from r
    where action = 'hold' and coalesce(clock, 'pause') = 'pause'
) p join app.cases c on c.id = p.case_id
where cast(:ids as uuid[]) is null or c.id = any(cast(:ids as uuid[]))
"""


async def _read(conn: AsyncConnection, ids: Collection[UUID] | None) -> list[Any]:
    found = await conn.execute(text(_PAUSES), {"ids": None if ids is None else list(ids)})
    return list(found.all())


async def of_cases(conn: AsyncConnection, ids: Collection[UUID]) -> dict[UUID, list[Pause]]:
    """Each case's pauses, one with no end for the one it is in now."""
    out: dict[UUID, list[Pause]] = {}
    for r in await _read(conn, ids):
        out.setdefault(r.id, []).append(Pause(r.started_at, r.ended_at, r.client))
    return {k: _joined(v) for k, v in out.items()}


async def by_code(conn: AsyncConnection, archived: bool = False) -> dict[str, list[Pause]]:
    """Every case that was ever paused, by its code: its pauses, one with no end for a case that
    stands still now. `archived`: only its time in the archive, not on hold."""
    out: dict[str, list[Pause]] = {}
    for r in await _read(conn, None):
        if r.archived or not archived:
            out.setdefault(r.code, []).append(Pause(r.started_at, r.ended_at, r.client))
    return {k: _joined(v) for k, v in out.items()}


@dataclass(frozen=True)
class Hold:
    """The hold a case is under now, when it pauses the clock (issue 521)."""

    id: int
    held: timedelta
    """Since it was held."""
    moved: timedelta
    """How much of that a restore already moved its dates by: it was archived meanwhile."""
    dues: dict[str, str] | None
    """Its timers' and tasks' due dates as they were when it was held; None until a resume began."""


async def holds(conn: AsyncConnection, ids: Collection[UUID]) -> dict[str, Hold]:
    """By case code; none for a case that isn't held, or whose hold lets the clock run."""
    rows = await conn.execute(
        text(
            "select distinct on (r.case_id) c.code, r.id, r.action, r.clock, r.dues,"
            " clock_timestamp() - r.at as held, coalesce((select"
            " sum(p.ended_at - greatest(p.started_at, r.at)) from app.case_pauses p"
            " where p.case_id = r.case_id and p.ended_at > r.at), interval '0') as moved"
            " from app.case_controls r join app.cases c on c.id = r.case_id"
            " where r.case_id = any(cast(:ids as uuid[]))"
            " and r.action in ('hold', 'resume', 'withdraw', 'close', 'change_flow')"
            " order by r.case_id, r.at desc, r.id desc"
        ),
        {"ids": list(ids)},
    )
    return {
        r.code: Hold(r.id, r.held, r.moved, r.dues)
        for r in rows.all()
        if r.action == "hold" and r.clock != "keep_running"
    }


async def of_client(ctx: ClientContext) -> dict[str, list[Pause]]:
    """`by_code`, read before a pass lists its tasks or timers: a restore or a resume moves every
    date before it is saved, so one listed with its old date is of a case that still stands still
    here."""
    async with ctx.db.connect() as conn:
        return await by_code(conn)


async def of_instances(
    ctx: ClientContext, cases: dict[str, list[Pause]], found: Iterable[dict[str, Any]]
) -> dict[str, list[Pause]]:
    """Process instance → its case's pauses (`of_client`), for tasks or jobs of the engine, looked
    up in one call; none while no case was ever paused."""
    if not cases:
        return {}
    ids = sorted({i for x in found if (i := x.get("processInstanceId"))})
    instances = await ctx.operaton.process_instances(ids)
    return {i["id"]: cases[key] for i in instances if (key := i.get("businessKey")) in cases}
