"""When a case's clock stood still (issue 521): its holds, but for those of a flow whose
`controls.hold.clock` is `keep_running`. Deadlines move by them (`case_controls`, the worker), and
days in stage and overdue figures leave them out (`cases`, `kpis`)."""

from collections.abc import Iterable
from datetime import datetime, timedelta
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

Pause = tuple[datetime, datetime | None]
"""From, to; None while the case is still held, or until its resume has moved every deadline."""


async def load(
    conn: AsyncConnection, case_ids: Iterable[UUID] | None = None
) -> dict[str, list[Pause]]:
    """Case code -> its pauses, oldest first: of `case_ids`, or of every case. Only a hold, resume
    or withdraw starts or ends one, whatever else `app.case_controls` records."""
    rows = await conn.execute(
        text(
            "with r as (select id, case_id, action, clock, at, lag(action) over"
            " (partition by case_id order by at, id) as before from app.case_controls"
            " where action in ('hold', 'resume', 'withdraw'))"
            " select c.code, h.at, (select min(e.at) from r e where e.case_id = h.case_id"
            " and e.action <> 'hold' and (e.at, e.id) > (h.at, h.id))"
            " from r h join app.cases c on c.id = h.case_id"
            " where h.action = 'hold' and h.before is distinct from 'hold'"
            " and coalesce(h.clock, 'pause') = 'pause'"
            " and (cast(:ids as uuid[]) is null or h.case_id = any(cast(:ids as uuid[])))"
            " order by h.at, h.id"
        ),
        {"ids": None if case_ids is None else list(case_ids)},
    )
    out: dict[str, list[Pause]] = {}
    for code, since, until in rows.all():
        out.setdefault(code, []).append((since, until))
    return out


def held(pauses: Iterable[Pause], start: datetime, end: datetime) -> timedelta:
    """How much of `start` to `end` the case's clock stood still."""
    spans = (min(until or end, end) - max(since, start) for since, until in pauses)
    return sum((s for s in spans if s > timedelta()), timedelta())


async def originals(conn: AsyncConnection, case_ids: Iterable[UUID]) -> dict[str, str]:
    """Task id -> its due date before the resume of these held cases began to move it: one that
    failed part-way leaves some moved."""
    rows = await conn.execute(
        text(
            "select distinct on (case_id) dues from app.case_controls"
            " where case_id = any(cast(:ids as uuid[]))"
            " and action in ('hold', 'resume', 'withdraw')"
            " order by case_id, at desc, id desc"
        ),
        {"ids": list(case_ids)},
    )
    return {k: due for (dues,) in rows.all() for k, due in (dues or {}).items()}
