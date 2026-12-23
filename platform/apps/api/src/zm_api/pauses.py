"""The time a running case stood still (`app.case_pauses`, issue 555): whatever is worked out from a
step's or a stage's start (days in stage, overdue, a reminder's date) leaves it out. Due dates the
engine holds are moved instead, by what ends the pause (`archives`)."""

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
    """None: the case still stands still, or a restore is moving its dates."""


def paused(pauses: Iterable[Pause], start: datetime, end: datetime) -> timedelta:
    """How much of `start`..`end` the case stood still. Pauses of one case never overlap."""
    return sum(
        (max(min(p.end or end, end) - max(p.start, start), timedelta(0)) for p in pauses),
        timedelta(0),
    )


async def of_cases(conn: AsyncConnection, ids: Collection[UUID]) -> dict[UUID, list[Pause]]:
    """Each case's finished pauses; and the one it is in now, if it was archived while it ran."""
    rows = await conn.execute(
        text(
            "select case_id, started_at, ended_at from app.case_pauses where case_id = any(:ids)"
            " union all select id, archived_at, now() from app.cases"
            " where id = any(:ids) and archived_at is not null and archive_state is not null"
        ),
        {"ids": list(ids)},
    )
    out: dict[UUID, list[Pause]] = {}
    for r in rows:
        out.setdefault(r.case_id, []).append(Pause(r.started_at, r.ended_at))
    return out


async def by_code(conn: AsyncConnection) -> dict[str, list[Pause]]:
    """Every case that was ever paused, by its code: its pauses, one with no end for a case that
    is away now."""
    rows = await conn.execute(
        text(
            "select c.code, p.started_at, p.ended_at from app.case_pauses p"
            " join app.cases c on c.id = p.case_id"
            " union all select code, archived_at, null from app.cases"
            " where archived_at is not null and archive_state is not null"
        )
    )
    out: dict[str, list[Pause]] = {}
    for r in rows:
        out.setdefault(r.code, []).append(Pause(r.started_at, r.ended_at))
    return out


async def of_client(ctx: ClientContext) -> dict[str, list[Pause]]:
    """`by_code`, read before a pass lists its tasks or timers: a restore moves every date before
    it is saved, so one listed with its old date is of a case that still stands still here."""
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
