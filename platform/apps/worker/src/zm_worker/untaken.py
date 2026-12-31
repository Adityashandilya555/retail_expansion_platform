"""A step a supervisor gave to several people that none of them has taken (issue 712).

One working day after it was given, by the client's calendar and without the time its case stood
still, whoever gave it is told, once (`notify`). Nothing moves by itself. The step's last row in
`app.task_reassignments` says it still is as they left it: any other change of hands, a take or a
release too, writes a later one.
"""

from collections import Counter
from datetime import UTC, datetime, timedelta

from sqlalchemy import text

from zm_api import handovers, notifications
from zm_api.context import ClientContext
from zm_api.workdays import add
from zm_worker import working_days

AFTER = "P1D"
LOOKBACK = timedelta(days=365)
"""One given longer ago isn't looked at: the few that ended with their case would be asked for on
every pass. Long, as a case may stand still for months."""
_GIVEN = text(
    "select r.id, r.case_id, r.task_def_key, r.operaton_task_id, r.by_user, r.at"
    " from app.task_reassignments r"
    " where r.kind = 'reassign' and r.to_user is null and r.at between :since and :before"
    # people, not groups
    " and exists (select 1 from app.users u"
    " where u.id::text = any(string_to_array(r.to_group, ',')))"
    " and not exists (select 1 from app.task_reassignments l"
    " where l.case_id = r.case_id and l.operaton_task_id = r.operaton_task_id and l.id > r.id)"
    " and not exists (select 1 from app.events e where e.dedupe = 'not_taken:' || r.id)"
)


async def announce(ctx: ClientContext, now: datetime | None = None) -> Counter[str]:
    now = now or datetime.now(UTC)
    out: Counter[str] = Counter()
    async with ctx.db.connect() as conn:
        # a working day is never over sooner than a calendar day
        given = {
            r.operaton_task_id: r
            for r in await conn.execute(
                _GIVEN, {"since": now - LOOKBACK, "before": now - timedelta(days=1)}
            )
        }
    if not given:
        return out
    cals = working_days.Calendars(ctx)
    await cals.read_pauses()
    free = await ctx.operaton.all_tasks({"taskIdIn": sorted(given), "unassigned": True})
    await cals.read_cases(free)
    for task in free:
        row, instance = given[task["id"]], task["processInstanceId"]
        plan = await cals.plan(task["processDefinitionId"])
        if plan is None or task.get("suspended") or cals.is_paused(instance):
            continue
        cal = await cals.of(plan, instance)
        if cals.later(add(row.at, AFTER, cal), row.at, instance, "working", cal) > now:
            continue
        if await handovers.first_of(ctx, task["id"]) is None:
            continue  # escalated since: it is no longer theirs to take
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
