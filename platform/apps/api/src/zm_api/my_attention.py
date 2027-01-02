"""Needs attention for everyone (issue 720): what waits for one person, whoever they are.

Requests for more time they decide on, what they asked and nobody has answered, and the open steps
they hold or may act on that are late, about to end by themselves, or that nobody has taken for a
working day. Only of cases they see already, by the same lists as their inbox and the Team page. A
case on hold is left out: its clock stands still, or its steps wait anyway. Each leaves the list
once dealt with. The client admins' own list of stuck cases is `zm_api.attention`.
"""

from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import text

from zm_api import deadlines, more_time, tasks, team, workdays
from zm_api.context import ClientContext
from zm_api.errors import NotFound
from zm_api.more_time import Extension

Kind = Literal["decide", "ending", "late", "not_taken", "asked"]
ORDER: tuple[Kind, ...] = ("decide", "ending", "late", "not_taken", "asked")
NEAR = timedelta(days=1)
"""An ending this near is worth saying."""
UNTAKEN = "P1D"
"""A working day, as for a step given to several people (`zm_worker.untaken`)."""


@dataclass(frozen=True)
class Item:
    kind: Kind
    task: tasks.TaskItem
    mine: bool
    """They hold it."""
    ending: datetime | None = None
    does: str | None = None
    """What the step's ending does, a `Breach.do`."""
    request: Extension | None = None
    asker: str | None = None


async def items(ctx: ClientContext, user_id: UUID, now: datetime | None = None) -> list[Item]:
    now = now or datetime.now(UTC)
    found = await _requests(ctx, user_id) + await _steps(ctx, user_id, now)
    return sorted(found, key=lambda i: (ORDER.index(i.kind), i.ending or i.task.due or now))


async def _requests(ctx: ClientContext, user_id: UUID) -> list[Item]:
    async with ctx.db.connect() as conn:
        rows = [
            x
            for x in await more_time.open_rows(conn)
            if x.state == "asked" and (user_id in x.told or x.asked_by == user_id)
        ]
        names = await more_time.names(conn, {x.asked_by for x in rows})
    out = []
    for x in rows:
        try:
            seen = await more_time.look_any(ctx, user_id, x.task_ids)
        except NotFound:  # it ended, or they don't see the case any more
            continue
        if await more_time.may_answer(seen):
            kind: Kind = "decide"
        elif x.asked_by == user_id:
            kind = "asked"
        else:
            continue
        mine = user_id in seen.step.holders
        item = seen.item
        if tasks.for_each_field(seen.workflow, seen.step.key) in seen.hidden:
            item = replace(item, item=None)
        out.append(Item(kind, item, mine, request=x, asker=names.get(x.asked_by)))
    return out


async def _steps(ctx: ClientContext, user_id: UUID, now: datetime) -> list[Item]:
    mine = [t for t in await tasks.list_tasks(ctx, user_id, "mine") if t.kind == "step"]
    found = {t.id: t for t in mine}
    if (led := await team.find(ctx, user_id)) is not None:
        for s in await team.in_scope(ctx, led.me, led.steps):
            if s.may or s.takes:
                found.setdefault(s.item.id, s.item)
    running = [t for t in found.values() if not t.on_hold]
    if not running:
        return []
    async with ctx.db.connect() as conn:
        endings = await more_time.endings_by(conn, [t.id for t in running], now + NEAR)
    free = [t for t in running if t.assignee is None and not t.held and t.created <= now - NEAR]
    wanted = {*endings, *(t.id for t in free)}
    cals, raw = deadlines.Calendars(ctx), dict[str, Any]()
    if wanted:
        await cals.read_pauses()
        raw = {t["id"]: t for t in await ctx.operaton.all_tasks({"taskIdIn": sorted(wanted)})}
        await cals.read_cases(list(raw.values()))
    untaken = {t.id for t in free if t.id in raw and await _waited(cals, raw[t.id], now)}
    out = []
    for t in running:
        own = t.assignee == str(user_id)
        if t.id in endings and t.id in raw:
            plan = await cals.plan(raw[t.id]["processDefinitionId"])
            ends = plan.timers.get(f"{raw[t.id]['taskDefinitionKey']}_breach") if plan else None
            does = getattr(ends[1], "do", None) if ends else None
            out.append(Item("ending", t, own, endings[t.id], does))
        elif t.due is not None and t.due <= now:
            out.append(Item("late", t, own))
        elif t.id in untaken:
            out.append(Item("not_taken", t, own))
    return out


async def _waited(cals: deadlines.Calendars, task: dict[str, Any], now: datetime) -> bool:
    """Whether the free step has been open for a working day, its case's pauses left out."""
    plan, instance = await cals.plan(task["processDefinitionId"]), task["processInstanceId"]
    if plan is None or cals.is_paused(instance):
        return False
    cal, opened = await cals.of(plan, instance), tasks.time_of(task["created"])
    after = workdays.add(opened, UNTAKEN, cal)
    return cals.later(after, opened, instance, "working", cal) <= now


@dataclass(frozen=True)
class Extended:
    open: int
    """Open steps with an agreed date."""
    month: int
    """Steps given more time in the last 30 days."""


async def extended(ctx: ClientContext) -> Extended:
    """How many steps were given more time (spec point 11). A step given it twice counts once."""
    async with ctx.db.connect() as conn:
        found = await conn.execute(
            text(
                "select count(distinct x.task_ids) filter (where x.closed_at is null) as open,"
                " count(distinct x.task_ids) filter"
                " (where x.decided_at > now() - interval '30 days') as month"
                " from app.deadline_extensions x join app.cases c on c.id = x.case_id"
                " where x.state in ('agreed', 'done') and c.archived_at is null"
            )
        )
        return Extended(**found.mappings().one())
