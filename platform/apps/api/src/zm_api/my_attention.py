"""Needs attention for everyone (issue 720): what waits for one person, whoever they are.

Requests for more time they decide on, what they asked and nobody has answered, and the open steps
they hold or may act on that are late, about to end by themselves, or that nobody has taken for a
working day. Only of cases they see already, by the same lists as their inbox and the Team page. A
case on hold is left out: its clock stands still, or its steps wait anyway. Each leaves the list
once dealt with. The client admins' own list of stuck cases is `zm_api.attention`.
"""

from collections.abc import Collection, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from zm_api import (
    cases,
    deadlines,
    hooks,
    more_time,
    reassign,
    releases,
    scope,
    takeover,
    tasks,
    team,
    workdays,
)
from zm_api.context import ClientContext
from zm_api.more_time import Extension
from zm_schema.models import DueField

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
    found = await _requests(ctx, user_id) + await _steps(ctx, user_id, now)
    found.sort(key=lambda i: (ORDER.index(i.kind), i.ending or i.task.due or now))
    return found[:MOST]


@dataclass(frozen=True)
class Waiting:
    """A request that waits for the person's decision, or for somebody else's on their step."""

    kind: Literal["decide", "asked"]
    request: Extension
    task: str
    mine: bool
    me: more_time.Who
    steps: more_time.Ladder
    hidden: set[str]
    """The fields they may not see, but for those only the start form hides."""


async def waiting(ctx: ClientContext, user_id: UUID) -> list[Waiting]:
    """Read from the vault, all at once: every menu counts them, every few minutes. The engine is
    asked only for somebody on the request's rung whose level alone doesn't show them the case. Who
    decides is who is on that rung now, asked by name then or not."""
    async with ctx.db.connect() as conn:
        rows = await more_time.open_rows(conn, asked=True)
        if not rows:
            return []
        found = await more_time.cases_of(conn, rows)
        open_ = await more_time.open_tasks(conn, {t for x in rows for t in x.task_ids})
        workflows = await tasks._workflows(conn, [c.release_version for c in found.values()])
        held = await hooks.held(conn, found)
        _, me = await more_time.who_is(conn, user_id)
        holders = {u for t in open_.values() if (u := reassign._uuid(t.assignee))}
        levels = await team._levels(conn, holders)
        facts = await _facts(conn, user_id, found.values(), workflows)
        release = await releases.active_release(conn)
    active = release.workflow if release else None
    newly = tasks.hidden_fields(active, me.levels) if active else set()
    viewer: scope.Viewer | None = None
    out = []
    for x in rows:
        case, group = found.get(x.case_id), [open_[t] for t in x.task_ids if t in open_]
        if case is None or not group:  # archived, or it ended
            continue
        workflow = workflows[case.release_version]
        steps = more_time.ladder_of(ctx, workflow, case, group, case.id in held, levels)
        steps.facts[user_id] = facts.get(case.id, takeover.NOTHING)
        mine = user_id in steps.step.holders
        if x.asked_by != user_id:
            theirs = await steps.of(me)
            asked = user_id in x.told or x.rung in theirs or more_time.last_word(steps, me, x)
            if not asked or not await more_time.decides(steps, me, x):
                continue
        stage = tasks.stage_of(workflow, x.task_key) or {}
        if not (mine or me.admin or scope.by_level(active, me.levels, stage.get("department", ""))):
            if viewer is None:
                inbox = await tasks.list_tasks(ctx, user_id, "mine")
                viewer = await cases.viewer(ctx, user_id, me.levels, inbox)
            if not viewer.admits(case.code):
                continue
        hidden = newly | tasks.hidden_fields(workflow, me.levels)
        kind: Literal["decide", "asked"] = "asked" if x.asked_by == user_id else "decide"
        out.append(Waiting(kind, x, group[0].id, mine, me, steps, hidden))
    return out


async def _facts(
    conn: AsyncConnection,
    user_id: UUID,
    found: Collection[tasks.Case],
    workflows: Mapping[int, dict[str, Any]],
) -> dict[UUID, takeover.Facts]:
    """What the flows' `reassign` policies read of each case and the person (`reassign.facts`)."""
    reads = {}
    for c in found:
        workflow = workflows[c.release_version]
        if fields := takeover.reads(workflow, tasks._flow(workflow, c.flow)):
            reads[c.id] = fields
    if not reads:
        return {}
    values = await team._values(conn, reads, set().union(*reads.values()))
    holdings = await scope.holdings(conn, user_id)
    return {c: takeover.Facts(values[c], holdings) for c in reads}


async def _requests(ctx: ClientContext, user_id: UUID) -> list[Item]:
    found = (await waiting(ctx, user_id))[:MOST]
    if not found:
        return []
    raw = await ctx.operaton.all_tasks({"taskIdIn": [w.task for w in found]})
    items = {i.id: i for i, _, _ in await tasks._items(ctx, raw, None)}
    async with ctx.db.connect() as conn:
        names = await more_time.names(conn, {w.request.asked_by for w in found})
        starts = await cases._start_forms(conn, {w.steps.step.case.release_version for w in found})
    steps = await more_time.steps_of(ctx, [w.request for w in found])
    out = []
    for w in found:
        step = steps.get(w.request.id)
        if (item := items.get(w.task)) is not None and step is not None:  # open still
            case, workflow = w.steps.step.case, w.steps.workflow
            start = starts.get((case.release_version, case.flow))
            hidden = w.hidden | cases.hidden_start_fields(start, w.me.levels)
            if tasks.for_each_field(workflow, w.request.task_key) in hidden:
                item = replace(item, item=None)
            told = w.kind == "asked" or await w.steps.names_to(w.me, hidden)
            by = names.get(w.request.asked_by) if told else None
            request = replace(w.request, answer_by=step.answer_by())
            ending = await step.ending()
            # asked before a new release made the step due on a date they may not see
            dated = step.sla.due if step.sla and isinstance(step.sla.due, DueField) else None
            if dated is not None and step.agreed is None and dated.field in hidden:
                item, ending = replace(item, due=None), None
            out.append(Item(w.kind, item, w.mine, ending, step.does, request, by))
    return out


async def _steps(ctx: ClientContext, user_id: UUID, now: datetime) -> list[Item]:
    mine = await tasks.list_tasks(ctx, user_id, "mine")
    found = {t.id: t for t in mine if t.kind == "step"}
    if (led := await team.find(ctx, user_id)) is not None:
        for s in await team.in_scope(ctx, led.me, led.steps, mine=mine):
            if s.may or s.takes:
                found.setdefault(s.item.id, s.item)
    running = {t.id: t for t in found.values() if not t.on_hold}
    if not running:
        return []
    endings = await more_time.endings_by(ctx, running, now + NEAR)
    async with ctx.db.connect() as conn:
        shown = {
            t.id
            for t in running.values()
            if t.id in endings or (t.due is not None and t.due <= now) or _free(t, now)
        }
        open_ = await more_time.open_tasks(conn, shown)
        of = await tasks._cases_by_code(conn, {running[t].case_code for t in open_})
        workflows = await tasks._workflows(conn, [c.release_version for c in of.values()])
        levels = (await tasks.person(conn, user_id)).levels
        hidden = {v: await tasks.hidden_now(conn, wf, levels) for v, wf in workflows.items()}
    cals = deadlines.Calendars(ctx)
    free = [t for i, t in open_.items() if _free(running[i], now)]
    if free:
        await cals.read_pauses()
        await cals.read_cases([{"processInstanceId": t.instance} for t in free])
        await cals.read_regions({(t.definition, t.instance) for t in free})
    out = []
    for id_, task in open_.items():
        t, own = running[id_], running[id_].assignee == str(user_id)
        version = of[t.case_code].release_version
        if tasks.for_each_field(workflows[version], task.key) in hidden[version]:
            t = replace(t, item=None)
        plan = await cals.plan(task.definition)
        sla = plan.slas.get(task.key) if plan else None
        # issue 463: a date they may not see is a secret here too, and so is being late for it
        dated = sla.due if sla and isinstance(sla.due, DueField) else None
        secret = dated is not None and dated.field in hidden[version]
        if secret:
            t = replace(t, due=None)
        if id_ in endings and not secret:
            ends = plan.timers.get(f"{task.key}_breach") if plan else None
            out.append(
                Item("ending", t, own, endings[id_], getattr(ends[1], "do", None) if ends else None)
            )
        elif t.due is not None and t.due <= now:
            out.append(Item("late", t, own))
        elif _free(t, now) and await _waited(cals, task, now):
            out.append(Item("not_taken", t, own))
    return out


def _free(t: tasks.TaskItem, now: datetime) -> bool:
    """Nobody has it, and it may have been open for a working day."""
    return t.assignee is None and not t.held and t.created <= now - NEAR


async def _waited(cals: deadlines.Calendars, task: more_time.Task, now: datetime) -> bool:
    """Whether the free step has been open for a working day, its case's pauses left out."""
    plan = await cals.plan(task.definition)
    if plan is None or cals.is_paused(task.instance):
        return False
    cal = await cals.of(plan, task.instance)
    after = workdays.add(task.opened, UNTAKEN, cal)
    return cals.later(after, task.opened, task.instance, "working", cal) <= now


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
