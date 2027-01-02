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

from zm_api import cases, deadlines, more_time, reassign, scope, tasks, team, workdays
from zm_api.context import ClientContext
from zm_api.more_time import Extension

Kind = Literal["decide", "ending", "late", "not_taken", "asked"]
ORDER: tuple[Kind, ...] = ("decide", "ending", "late", "not_taken", "asked")
NEAR = timedelta(days=1)
"""An ending this near is worth saying."""
MOST = 200
"""As many as one person is shown, the most pressing first."""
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
    mine = await tasks.list_tasks(ctx, user_id, "mine")
    found = await _requests(ctx, user_id, mine) + await _steps(ctx, user_id, mine, now)
    found.sort(key=lambda i: (ORDER.index(i.kind), i.ending or i.task.due or now))
    return found[:MOST]


async def _requests(ctx: ClientContext, user_id: UUID, mine: list[tasks.TaskItem]) -> list[Item]:
    """In as many reads for a hundred requests as for one: everybody's menu counts them."""
    async with ctx.db.connect() as conn:
        rows = [
            x
            for x in await more_time.open_rows(conn)
            if x.state == "asked" and (user_id in x.told or x.asked_by == user_id)
        ][:MOST]
        if not rows:
            return []
        names = await more_time.names(conn, {x.asked_by for x in rows})
        person, me = await more_time.who_is(conn, user_id)
    ids = sorted({t for x in rows for t in x.task_ids})
    raw = {t["id"]: t for t in await ctx.operaton.all_tasks({"taskIdIn": ids})}
    found = {i.id: (i, c) for i, c, _ in await tasks._items(ctx, list(raw.values()), None)}
    async with ctx.db.connect() as conn:
        workflows = await tasks._workflows(conn, [c.release_version for _, c in found.values()])
        holders = {u for t in raw.values() if (u := reassign._uuid(t.get("assignee")))}
        levels: dict[UUID, dict[str, int]] = {u: {} for u in holders}
        for r in await conn.execute(
            text("select user_id, department, level from app.memberships where user_id = any(:u)"),
            {"u": sorted(holders)},
        ):
            levels[r.user_id][r.department] = r.level
        sees = await scope.viewer(conn, user_id, person.levels, {t.case_code for t in mine})
    out = []
    for x in rows:
        open_ = [raw[t] for t in x.task_ids if t in found]
        if not open_:  # it ended
            continue
        item, case = found[open_[0]["id"]]
        workflow, holder = workflows[case.release_version], reassign._uuid(open_[0].get("assignee"))
        stage = tasks.stage_of(workflow, open_[0]["taskDefinitionKey"]) or {}
        # as `team.in_scope`: a step that is open has reached its department
        near = sees.admits(case.code) or stage.get("department") in sees.departments
        if not near and not await cases.visible(ctx, user_id, case, person.levels):
            continue
        steps = more_time.ladder_of(
            ctx, workflow, case, open_, bool(open_[0].get("suspended")), levels.get(holder, {})
        )
        if x.asked_by == user_id:
            kind: Kind = "asked"
        elif await more_time.decides(steps, me, x):
            kind = "decide"
        else:
            continue
        hidden = tasks.hidden_fields(workflow, me.levels)
        if tasks.for_each_field(workflow, steps.step.key) in hidden:
            item = replace(item, item=None)
        own = user_id in steps.step.holders
        out.append(Item(kind, item, own, request=x, asker=names.get(x.asked_by)))
    return out


async def _steps(
    ctx: ClientContext, user_id: UUID, mine: list[tasks.TaskItem], now: datetime
) -> list[Item]:
    found = {t.id: t for t in mine if t.kind == "step"}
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
