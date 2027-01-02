"""A step a supervisor gave to several people that nobody has taken (issue 712).

One working day after it was given, or released by one of them, by the client's calendar and without
the time its case stood still, whoever gave it is told, once (`notify`). Nothing moves by itself.
"""

from collections import Counter
from datetime import UTC, datetime, timedelta

from sqlalchemy import text

from zm_api import handovers, notifications
from zm_api.context import ClientContext
from zm_api.workdays import add
from zm_worker import working_days

AFTER = "P1D"
_WAITING = text(
    "select t.id_ as task_id, l.id, l.case_id, l.task_def_key, l.at, g.by_user"
    " from operaton.act_ru_variable v join operaton.act_ru_task t on t.id_ = v.task_id_"
    " join operaton.act_ru_execution p on p.id_ = t.proc_inst_id_"
    " join app.cases c on c.code = p.business_key_"
    # as it was left: given, or let go by whoever had taken it
    " join lateral (select * from app.task_reassignments r"
    " where r.case_id = c.id and r.operaton_task_id = t.id_"
    " order by r.id desc limit 1) l on true"
    # by whom: `to_group` holds people, not groups
    " join lateral (select r.by_user from app.task_reassignments r"
    " where r.case_id = c.id and r.operaton_task_id = t.id_"
    " and r.kind = 'reassign' and r.to_user is null"
    " and exists (select 1 from app.users u"
    " where u.id::text = any(string_to_array(r.to_group, ',')))"
    " order by r.id desc limit 1) g on true"
    " where v.name_ = :name and v.text_ is not null"
    " and t.assignee_ is null and t.suspension_state_ = 1 and l.kind <> 'claim'"
    # a working day is never over sooner than a calendar day
    " and l.at <= :before"
    " and not exists (select 1 from app.events e where e.dedupe = 'not_taken:' || l.id)"
)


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
