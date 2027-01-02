"""When a step is due, and when what its SLA sets happens: worked out from the client's calendar,
the case's values and its pauses, for the worker's passes (`zm_worker.working_days`, which set
the engine's timers by it) and the API (issue 720). Nothing here changes the engine or the
database."""

import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any

from sqlalchemy import text

from zm_api import pauses, releases
from zm_api.context import ClientContext
from zm_api.errors import NotFound
from zm_api.workdays import Holidays, WorkCalendar, add, date_due, forward, subtract, working_time
from zm_compiler.compile import DORMANT, _Compiler
from zm_schema import WorkflowV1
from zm_schema.models import Breach, Calendar, DeptLevel, DueField, Escalation, Reminder, Sla
from zm_schema.semantics import duration_seconds, sla_at, stage_tasks
from zm_schema.subflows import flat_stage_models
from zm_schema.versioning import upgrade

_ESCALATION = re.compile(rf"DURATION: {DORMANT}T(?P<i>\d+)S")


def _plus(start: datetime, duration: str, count: str, cal: WorkCalendar) -> datetime:
    if count == "working":
        return add(start, duration, cal)
    return start + timedelta(seconds=duration_seconds(duration))


def moment(
    sla: Sla,
    x: Reminder | Escalation | Breach,
    opened: datetime | None,
    due: datetime | None,
    cal: WorkCalendar,
) -> datetime | None:
    """When `x` happens (issue 514), counted from the step's opening or its due date, on the days
    `x` counts; None while the one it counts from isn't known."""
    start = opened if x.from_ == "created" else due
    if start is None:
        return None
    if not duration_seconds(x.after or x.before or ""):  # right then, on a day off too
        return start
    if x.before is None:
        return _plus(start, x.after or "", sla.counts(x), cal)
    if sla.counts(x) == "working":
        return subtract(start, x.before, cal)
    return start - timedelta(seconds=duration_seconds(x.before))


@dataclass
class Plan:
    """One release's SLAs, by the engine ids the compiler gave them."""

    calendar: Calendar | None = None
    slas: dict[str, Sla] = field(default_factory=dict)
    """Task definition key -> its SLA."""
    timers: dict[str, tuple[str, Escalation | Breach]] = field(default_factory=dict)
    """`<task>_esc<i>` or `<task>_breach` -> the task's key, and the escalation or breach."""
    overdue: set[str] = field(default_factory=set)
    """Issue 516: the keys of the tasks whose flow tells someone of an `overdue` step."""


def _escalations(sla: Sla, fixed_level: bool) -> list[Escalation]:
    """The escalations the compiler times, in their `_esc<i>` order: as in
    `_Compiler.sla_args`, `holders_manager` and `notify` are the worker's, and a step with no
    fixed level has no `next_level`."""
    return [e for e in sla.escalate if not e.by_worker and (fixed_level or e.to != "next_level")]


def plan(wf: WorkflowV1) -> Plan:
    out = Plan(calendar=wf.org.calendar)

    def put(key: str, sla: Sla | None, fixed_level: bool, told: bool) -> None:
        if sla is None:
            return
        out.slas[key] = sla
        if told:
            out.overdue.add(key)
        for i, e in enumerate(_escalations(sla, fixed_level)):
            out.timers[f"{key}_esc{i}"] = (key, e)
        if sla.on_breach is not None:
            out.timers[f"{key}_breach"] = (key, sla.on_breach)

    for flow in wf.flows:
        told = any(r.on == "overdue" for r in flow.notify or [])
        for stage in flat_stage_models(wf, flow):
            for t, _, _ in stage_tasks(stage, ""):
                put(t.id, sla_at(wf, t.sla, t.performer), True, told)
                if t.approval is not None:
                    steps = zip(_Compiler.approval_ids(t), t.approval.chain, strict=True)
                    for aid, step in steps:
                        sla = sla_at(wf, t.approval.sla_of(step), step.approver)
                        put(aid, sla, isinstance(step.approver, DeptLevel), told)
    return out


def timer_key(definition: dict[str, Any]) -> str:
    """The SLA id of a timer job's definition: an escalation's is its task's `activityId` and the
    index in its dormant duration (`P3650DT1S`: `<task>_esc1`), a breach's its boundary event's
    id (`<task>_breach`). The definition doesn't name the task listener: `jobConfiguration` is
    the timer's type and text (BpmnParse.java:3630 at v2.2.2)."""
    activity = definition.get("activityId") or ""
    m = _ESCALATION.fullmatch(definition.get("jobConfiguration") or "")
    return f"{activity}_esc{m['i']}" if m else activity


def remind_key(sla: Sla, r: Reminder) -> str:
    """How a reminder is named in its claim (`remind:<key>`) and its `due_soon` event; one that
    counts other days than its deadline says so: 2 days and 2 working days are two reminders."""
    other = "" if sla.counts(r) == sla.count else f":{r.count}"
    if r.before is not None:
        return f"{duration_seconds(r.before)}{other}"
    return f"{r.from_}+{duration_seconds(r.after or '')}{other}"


async def holidays(ctx: ClientContext) -> Holidays:
    async with ctx.db.connect() as conn:
        rows = (await conn.execute(text("select date, region from app.holidays"))).all()
    return [(d, r) for d, r in rows]


class Calendars:
    """Per pass: each release's plan, each case's calendar and the values its SLAs read."""

    def __init__(self, ctx: ClientContext) -> None:
        self.ctx = ctx
        self.days_off: Holidays | None = None  # read once a calendar is asked
        self.plans: dict[int, Plan] = {}
        self.release_of: dict[str, int | None] = {}
        self.values: dict[tuple[str, str], str | None] = {}
        self.paused: dict[str, list[pauses.Pause]] = {}
        self.stood: dict[str, list[pauses.Pause]] = {}
        """Process instance -> its case's pauses."""

    async def read_pauses(self) -> None:
        """Before the pass lists its tasks or jobs (`pauses.of_client`)."""
        self.paused = await pauses.of_client(self.ctx)

    async def read_cases(self, listed: list[dict[str, Any]]) -> None:
        """Whose case each listed task or job is, in one call; none while no case was ever
        paused."""
        self.stood = await pauses.of_instances(self.ctx, self.paused, listed)

    def is_paused(self, instance: str) -> bool:
        return any(p.end is None for p in self.stood.get(instance, ()))

    def later(
        self, at: datetime, opened: datetime, instance: str, count: str, cal: WorkCalendar
    ) -> datetime:
        """`at`, `count` days from the step's opening, moved on by the case's pauses since then."""
        for p in self.stood.get(instance, ()):
            if p.end is None or p.end <= opened:
                continue
            start = max(p.start, opened)
            if count == "working":
                at = forward(at, working_time(start, p.end, cal), cal)
            else:
                at += p.end - start
        return at

    async def plan(self, definition: str) -> Plan | None:
        if definition not in self.release_of:
            try:
                release = await releases.release_for_task(self.ctx, definition)
            except NotFound:
                self.release_of[definition] = None
            else:
                self.release_of[definition] = release.version
                if release.version not in self.plans:
                    doc = WorkflowV1.model_validate(
                        upgrade(dict(release.workflow)), context={"structural_only": True}
                    )
                    self.plans[release.version] = plan(doc)
        version = self.release_of[definition]
        return None if version is None else self.plans[version]

    async def _value(self, instance: str, name: str) -> str | None:
        if (instance, name) not in self.values:
            value = await self.ctx.operaton.variable(instance, name)
            self.values[instance, name] = value if isinstance(value, str) else None
        return self.values[instance, name]

    async def read_regions(self, of: Iterable[tuple[str, str]]) -> None:
        """Before `of` is asked for many cases: the region each one's calendar reads, in one call
        instead of one each. `of`: (process definition, instance) pairs."""
        wanted: dict[str, set[str]] = {}
        for definition, instance in of:
            plan = await self.plan(definition)
            name = plan.calendar.region_field if plan and plan.calendar else None
            if name is not None and (instance, name) not in self.values:
                wanted.setdefault(name, set()).add(instance)
        for name, instances in wanted.items():
            self.values |= dict.fromkeys(((i, name) for i in instances), None)
            query = {"variableName": name, "processInstanceIdIn": sorted(instances)}
            for v in await self.ctx.operaton.variable_instances(query):
                # the case's own, not one of the same name inside a block
                if v["executionId"] == v["processInstanceId"] and isinstance(v["value"], str):
                    self.values[v["processInstanceId"], name] = v["value"]

    async def off(self) -> Holidays:
        if self.days_off is None:
            self.days_off = await holidays(self.ctx)
        return self.days_off

    async def of(
        self, found: Plan, instance: str, days_off: Holidays | None = None
    ) -> WorkCalendar:
        """The calendar of a case: its region's holidays too, when the client names a region
        field and the case has one. With `days_off`: as it was with those holidays."""
        if days_off is None:
            days_off = await self.off()
        region = None
        cal = found.calendar
        if cal is not None and cal.region_field is not None and instance:
            region = await self._value(instance, cal.region_field)
        return WorkCalendar.of(cal, days_off, region)

    async def date(self, instance: str, name: str, sla: Sla, cal: WorkCalendar) -> datetime | None:
        """When a step due on the date field `name` is due; None while that is empty."""
        value = await self._value(instance, name)
        return date_due(date.fromisoformat(value), sla.count, cal) if value else None

    async def due(
        self, sla: Sla, opened: datetime, instance: str, cal: WorkCalendar
    ) -> datetime | None:
        """When a step is due; None without a due date, or while its field is empty."""
        if isinstance(sla.due, DueField):
            return await self.date(instance, sla.due.field, sla, cal)
        if sla.due is None:
            return None
        due = _plus(opened, sla.due, sla.count, cal)
        return self.later(due, opened, instance, sla.count, cal)

    async def timer(
        self,
        sla: Sla,
        x: Escalation | Breach,
        opened: datetime,
        instance: str,
        cal: WorkCalendar,
    ) -> datetime | None:
        """When a step's `x` that the worker sets happens; None while its date is empty."""
        mixed = x.from_ == "due" and sla.counts(x) != sla.count
        if mixed or isinstance(sla.due, DueField):  # the due date has its pauses in it
            due = await self.due(sla, opened, instance, cal)
        else:
            due = _plus(opened, sla.due, sla.count, cal) if sla.due else None
        at = moment(sla, x, opened, due, cal)
        if at is not None and (
            x.from_ == "created" or not (mixed or isinstance(sla.due, DueField))
        ):
            at = self.later(at, opened, instance, sla.counts(x), cal)
        return at
