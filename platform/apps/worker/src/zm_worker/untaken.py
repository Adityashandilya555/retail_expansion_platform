"""The steps a supervisor gave to several people that nobody has taken (issue 712).

`put_back`: once none of them can do it any more (they left, or did what keeps them from it), the
step is offered again to whoever had it before.

`announce`: one working day after it was given, or released by one of them, by the client's calendar
and without the time its case stood still, whoever gave it is told, once (`notify`). Nothing moves
by itself.
"""

import logging
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Any
from uuid import UUID

from sqlalchemy import text

from zm_api import handovers, hooks, notifications, reassign, tasks
from zm_api.context import ClientContext
from zm_api.errors import ApiError
from zm_api.workdays import add
from zm_worker import working_days


@dataclass(frozen=True)
class _Case:
    """What `reassign.record` reads of a view."""

    case: tasks.Case


log = logging.getLogger("zm_worker.untaken")

AFTER = "P1D"
WHY = "None of the people it was given to can do it any more"
_FREE = text(
    "select t.id_ from operaton.act_ru_variable v join operaton.act_ru_task t on t.id_ = v.task_id_"
    " where v.name_ = :name and v.text_ is not null"
    " and t.assignee_ is null and t.suspension_state_ = 1"
)
_WAITING = text(
    "select t.id_ as task_id, l.id, l.case_id, l.task_def_key, l.at, g.by_user"
    " from operaton.act_ru_variable v join operaton.act_ru_task t on t.id_ = v.task_id_"
    # as it was left: given, or let go by whoever had taken it
    " join lateral (select * from app.task_reassignments r where r.operaton_task_id = t.id_"
    " order by r.id desc limit 1) l on true"
    # by whom: `to_group` holds people, not groups
    " join lateral (select r.by_user from app.task_reassignments r"
    " where r.operaton_task_id = t.id_ and r.kind = 'reassign' and r.to_user is null"
    " and exists (select 1 from app.users u"
    " where u.id::text = any(string_to_array(r.to_group, ',')))"
    " order by r.id desc limit 1) g on true"
    " where v.name_ = :name and v.text_ is not null"
    " and t.assignee_ is null and t.suspension_state_ = 1 and l.kind <> 'claim'"
    # a working day is never over sooner than a calendar day
    " and l.at <= :before"
    " and not exists (select 1 from app.events e where e.dedupe = 'not_taken:' || l.id)"
)


async def _kept(ctx: ClientContext, workflow: Any, key: str, case: tasks.Case) -> set[UUID]:
    """Who can't do the step (`reassign.kept_from`)."""
    barred = await tasks._barred(ctx, workflow, key, case)
    return barred | set(await tasks._deciders(ctx, workflow, key, case))


async def put_back(ctx: ClientContext) -> Counter[str]:
    out: Counter[str] = Counter()
    async with ctx.db.connect() as conn:
        rows = await conn.execute(_FREE, {"name": handovers.GIVEN})
        ids = list(rows.scalars())
    if not ids:
        return out
    free = {t["id"]: t for t in await ctx.operaton.all_tasks({"taskIdIn": ids})}
    found = await tasks._items(ctx, list(free.values()), None)
    async with ctx.db.connect() as conn:
        workflows = await tasks._workflows(conn, {c.release_version for _, c, _ in found})
    for item, case, _ in found:
        task, workflow = free[item.id], workflows[case.release_version]
        key = task["taskDefinitionKey"]
        try:
            back = await reassign.goes_back_to(
                ctx, item.id, partial(_kept, ctx, workflow, key, case)
            )
            if back is None or not back[1]:  # one of them can, or nobody could before either
                continue
            async with handovers.handing(ctx, case.id, [item.id]) as conn:
                await handovers.refuse_if_moved(ctx, task)
                async with conn.begin():
                    await reassign.record(
                        conn,
                        _Case(case),  # type: ignore[arg-type]
                        key,
                        item.id,
                        await hooks._system_user(conn),
                        kind="admin",
                        reason=WHY,
                        to_group=back[0],
                    )
                    # within the transaction: failed, it isn't recorded and is tried again
                    await handovers.offer_as_before(ctx, item.id)
        except ApiError as e:  # taken, given on or done meanwhile; the next pass reads it again
            log.warning("a step wasn't put back: %r", e, extra={"client": ctx.client.slug})
            continue
        out["put_back"] += 1
    return out


async def announce(ctx: ClientContext, now: datetime | None = None) -> Counter[str]:
    now = now or datetime.now(UTC)
    out: Counter[str] = Counter()
    async with ctx.db.connect() as conn:
        rows = await conn.execute(
            _WAITING, {"name": handovers.GIVEN, "before": now - timedelta(days=1)}
        )
        given = {r.task_id: r for r in rows}
    if not given:
        return out
    cals = working_days.Calendars(ctx)
    await cals.read_pauses()
    free = await ctx.operaton.all_tasks({"taskIdIn": sorted(given), "unassigned": True})
    await cals.read_cases(free)
    for task in free:
        row, instance = given[task["id"]], task["processInstanceId"]
        plan = await cals.plan(task["processDefinitionId"])
        if plan is None or cals.is_paused(instance):
            continue
        cal = await cals.of(plan, instance)
        if cals.later(add(row.at, AFTER, cal), row.at, instance, "working", cal) > now:
            continue
        async with ctx.db.begin() as conn:
            out[notifications.NOT_TAKEN] += await notifications.emit(
                conn,
                notifications.NOT_TAKEN,
                row.case_id,
                f"{notifications.NOT_TAKEN}:{row.id}",
                task_id=task["id"],
                task_key=row.task_def_key,
                payload={"user": str(row.by_user), "name": task.get("name")},
            )
    return out
