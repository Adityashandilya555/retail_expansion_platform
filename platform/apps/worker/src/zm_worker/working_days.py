"""Working-day SLAs (issue 257): deadlines counted on the client's working days, in its timezone.

Operaton's business calendars count calendar time (`DueDateBusinessCalendar.resolveDuedate` adds
an ISO period to the start, v2.2.2), and a custom `BusinessCalendar` would need an engine plugin.
So the compiler gives each `count: working` SLA timer and task due a dormant `P3650D`
(`zm_compiler.compile.DORMANT`; an escalation's has its index as seconds), and every pass this
worker:

- finds the dormant timer jobs (`GET /job?timers=true&dueDates=gt_<now + 3000 days>`,
  JobQueryDto at v2.2.2) and tells which SLA each is from its job definition (`timer_key`);
- counts the SLA's durations on working days (`add`, `subtract`), from the job's creation or from
  the task's due date (issue 514, `moment`), and sets it (`PUT /job/{id}/duedate`), and the task's
  `due` likewise (`PUT /task/{id}`);
- records each in `app.sla_adjusted`.

Nothing it hasn't adjusted fires: with the worker down the timers stay dormant, and when it is back
a deadline already past is set as it is and fires at the engine's next job acquisition.

`follow_dates` (issue 514) runs before it: a task due on a date field whose date has changed since
gets the new due date, and its timers count from it again. A date is due when its day ends in the
client's timezone (issue 515, `date_due`); the engine sets that itself, and the same pass moves a
`count: working` one off a day off, by holidays only the vault knows.

A hold that paused the case's clock (issue 521) moves what counts from a step's opening, or from a
due date that does, by the time held (`Calendars.later`). The resume moves the due dates and the
calendar timers itself (`zm_api.case_controls`); until it is recorded, nothing here touches the
case's deadlines, and `zm_worker.reminders` sends nothing for it.
"""

import logging
import re
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from zm_api import case_controls, pauses, releases
from zm_api.context import ClientContext
from zm_api.errors import NotFound
from zm_compiler.compile import DORMANT, _Compiler
from zm_schema import WorkflowV1
from zm_schema.models import (
    DEFAULT_TIMEZONE,
    Breach,
    Calendar,
    DeptLevel,
    DueField,
    Escalation,
    Reminder,
    Sla,
)
from zm_schema.semantics import duration_seconds, sla_at, stage_tasks
from zm_schema.subflows import flat_stage_models
from zm_schema.versioning import upgrade

log = logging.getLogger("zm_worker.working_days")

WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
DORMANT_AFTER = timedelta(days=3000)
"""A due date further ahead than this is a dormant `P3650D` one, not yet adjusted."""
_STAMP = "%Y-%m-%dT%H:%M:%S.000+0000"
_ESCALATION = re.compile(rf"DURATION: {DORMANT}T(?P<i>\d+)S")
_FROM_DATE = re.compile(r"^DATE: .*\.plusSeconds\((?P<s>-?\d+)\)")
"""A calendar timer that counts from the due date's field (`zm_compiler.compile.sla_timer`)."""


@dataclass(frozen=True)
class WorkCalendar:
    """A case's working days: the client's timezone and weekly offs, and the holidays that apply
    to it (company-wide, and its region's)."""

    tz: ZoneInfo = field(default_factory=lambda: ZoneInfo(DEFAULT_TIMEZONE))
    weekly_off: frozenset[int] = frozenset({6})
    holidays: frozenset[date] = frozenset()
    day_end: time = time(23, 59)
    date_on_day_off: str = "next"

    @classmethod
    def of(
        cls,
        calendar: Calendar | None,
        holidays: Iterable[tuple[date, str | None]] = (),
        region: str | None = None,
    ) -> "WorkCalendar":
        cal = calendar or Calendar()
        return cls(
            ZoneInfo(cal.timezone),
            frozenset(WEEKDAYS.index(d) for d in cal.weekly_off),
            frozenset(d for d, r in holidays if r is None or r == region),
            time.fromisoformat(cal.day_end),
            cal.date_on_day_off,
        )

    def working(self, day: date) -> bool:
        return day.weekday() not in self.weekly_off and day not in self.holidays


def _split(duration: str) -> tuple[int, timedelta]:
    """(whole days, the rest) of an SLA duration."""
    days, rest = divmod(duration_seconds(duration), 86400)
    return days, timedelta(seconds=rest)


def _step(cal: WorkCalendar, day: date, by: int) -> date:
    """The working day `by` (±1) away from `day`. A week always has a working day (at most six
    are off), so only holidays could stop this: a year of them is refused."""
    for _ in range(366):
        day += timedelta(days=by)
        if cal.working(day):
            return day
    raise ValueError("no working day within a year")


def _at(day: date, clock: time, cal: WorkCalendar) -> datetime:
    return datetime.combine(day, clock, tzinfo=cal.tz)


def add(start: datetime, duration: str, cal: WorkCalendar) -> datetime:
    """`start` plus `duration`, its days counted on working days in the client's timezone: P2D
    from Friday 17:00 with Saturday and Sunday off is Tuesday 17:00. The hours are then added as
    clock time, and a result on a day off moves to the next working day, same time."""
    days, rest = _split(duration)
    local = start.astimezone(cal.tz)
    day = local.date()
    for _ in range(days):
        day = _step(cal, day, 1)
    end = _at(day, local.time(), cal) + rest
    if not cal.working(end.date()):
        end = _at(_step(cal, end.date(), 1), end.timetz(), cal)
    return end.astimezone(UTC)


def date_due(day: date, count: str, cal: WorkCalendar) -> datetime:
    """When a step due on `day` is due (issue 515): at the day's end in the client's timezone, for
    `count: working` on the working day `date_on_day_off` says. The engine's expression for it is
    `zm_compiler.compile.day_end`."""
    if count == "working" and cal.date_on_day_off != "keep" and not cal.working(day):
        day = _step(cal, day, 1 if cal.date_on_day_off == "next" else -1)
    return _at(day, cal.day_end, cal).astimezone(UTC)


def subtract(end: datetime, duration: str, cal: WorkCalendar) -> datetime:
    """`end` minus `duration`, the reverse of `add` (a reminder before a working-day due): a
    result on a day off moves back to the working day before, same time."""
    days, rest = _split(duration)
    local = end.astimezone(cal.tz)
    day = local.date()
    for _ in range(days):
        day = _step(cal, day, -1)
    start = _at(day, local.time(), cal) - rest
    if not cal.working(start.date()):
        start = _at(_step(cal, start.date(), -1), start.timetz(), cal)
    return start.astimezone(UTC)


def working_time(start: datetime, end: datetime, cal: WorkCalendar) -> timedelta:
    """How much of `start` to `end` falls on working days, whole ones counting 24 hours."""
    out, at, last = timedelta(), start.astimezone(cal.tz), end.astimezone(cal.tz)
    while at < last:
        nxt = min(_at(at.date() + timedelta(days=1), time(), cal), last)
        if cal.working(at.date()):
            out += nxt - at
        at = nxt
    return out


def forward(start: datetime, by: timedelta, cal: WorkCalendar) -> datetime:
    """`start` moved on by `by` of working time: the time left before it stays the same when the
    clock stood still for that long (issue 521)."""
    return add(start, f"P{by.days}DT{by.seconds}S", cal) if by else start


def moment(
    sla: Sla,
    x: Reminder | Escalation | Breach,
    opened: datetime | None,
    due: datetime | None,
    cal: WorkCalendar,
) -> datetime | None:
    """When `x` happens (issue 514), counted from the step's opening or its due date, on working
    days for `count: working`; None while the one it counts from isn't known."""
    start = opened if x.from_ == "created" else due
    if start is None:
        return None
    if not duration_seconds(x.after or x.before or ""):  # right then, on a day off too
        return start
    if sla.count == "working":
        if x.before is not None:
            return subtract(start, x.before, cal)
        return add(start, x.after or "", cal)
    if x.before is not None:
        return start - timedelta(seconds=duration_seconds(x.before))
    return start + timedelta(seconds=duration_seconds(x.after or ""))


# ── a release's SLAs ────────────────────────────────────────────────────────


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


def _time(value: str) -> datetime:
    return datetime.strptime(value, "%Y-%m-%dT%H:%M:%S.%f%z")


async def holidays(ctx: ClientContext) -> list[tuple[date, str | None]]:
    async with ctx.db.connect() as conn:
        rows = (await conn.execute(text("select date, region from app.holidays"))).all()
    return [(d, r) for d, r in rows]


class Calendars:
    """Per pass: each release's plan, each case's calendar and the values its SLAs read."""

    def __init__(self, ctx: ClientContext) -> None:
        self.ctx = ctx
        self.days_off: list[tuple[date, str | None]] | None = None  # read once a calendar is asked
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
        self, at: datetime, opened: datetime, instance: str, sla: Sla, cal: WorkCalendar
    ) -> datetime:
        """`at`, counted from the step's opening, moved on by the case's pauses since then."""
        for p in self.stood.get(instance, ()):
            if p.end is None or p.end <= opened:
                continue
            start = max(p.start, opened)
            if sla.count == "working":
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

    async def of(self, found: Plan, instance: str) -> WorkCalendar:
        """The calendar of a case: its region's holidays too, when the client names a region
        field and the case has one."""
        if self.days_off is None:
            self.days_off = await holidays(self.ctx)
        region = None
        cal = found.calendar
        if cal is not None and cal.region_field is not None and instance:
            region = await self._value(instance, cal.region_field)
        return WorkCalendar.of(cal, self.days_off, region)

    async def date(self, instance: str, name: str, sla: Sla, cal: WorkCalendar) -> datetime | None:
        """When a step due on the date field `name` is due; None while that is empty."""
        value = await self._value(instance, name)
        return date_due(date.fromisoformat(value), sla.count, cal) if value else None


async def _record(ctx: ClientContext, operaton_id: str, kind: str, due: datetime) -> None:
    async with ctx.db.begin() as conn:
        await conn.execute(
            text(
                "insert into app.sla_adjusted (operaton_id, kind, due_at)"
                " values (:i, :k, :d) on conflict (operaton_id, kind)"
                " do update set due_at = excluded.due_at, at = now()"
            ),
            {"i": operaton_id, "k": kind, "d": due},
        )


def remind_key(r: Reminder) -> str:
    """How a reminder is named in its claim (`remind:<key>`) and its `due_soon` event."""
    if r.before is not None:
        return str(duration_seconds(r.before))
    return f"{r.from_}+{duration_seconds(r.after or '')}"


async def _forget_sent(conn: AsyncConnection, task_id: str, sla: Sla) -> None:
    """The step's reminders and the worker's escalations that count from its due date, and its
    `overdue` event, may happen again: their claims go, and their events (kept: the bell lists
    them) give up the `dedupe` key. The keys hold no date, so nothing sent before this existed is
    sent twice."""
    reminds = [remind_key(r) for r in sla.reminders if r.from_ == "due"]
    managers = [
        f"escalate_manager:{i}"
        for i, e in enumerate(sla.escalate)
        if e.by_worker and e.from_ == "due"
    ]
    await conn.execute(
        text("delete from app.sla_notices where operaton_task_id = :t and kind = any(:kinds)"),
        {"t": task_id, "kinds": [*(f"remind:{k}" for k in reminds), *managers]},
    )
    await conn.execute(
        text("update app.events set dedupe = dedupe || :moved where dedupe = any(:keys)"),
        {
            "moved": f"@{datetime.now(UTC).isoformat()}",
            "keys": [
                *(f"due_soon:{task_id}:{k}" for k in reminds),
                *(f"escalated:{task_id}:{k}" for k in managers),
                *(
                    f"deadline_action:{task_id}:esc{i}"
                    for i, e in enumerate(sla.escalate)
                    if e.from_ == "due"
                ),
                f"overdue:{task_id}",
            ],
        },
    )


async def follow_dates(ctx: ClientContext) -> Counter[str]:
    """Issue 514: a task due on a date field follows it when the date is corrected, or filled in
    or cleared later. Its open timers are recalculated (a working-day one is dormant again until
    `adjust`, right after); one counted from the step's opening keeps its time. Reminders and
    manager escalations already sent go out again for the new date. The due date is set last, so
    whatever fails is tried again next pass. A timer that already fired isn't undone.
    Counts `date_followed` and `date_failed`."""
    out: Counter[str] = Counter()
    cals = Calendars(ctx)
    # shortcut: one variable read per open step due on a date, each pass; a bulk
    # `/variable-instance` query if a client has thousands of them
    for task in await ctx.operaton.all_tasks({"active": "true"}):
        try:
            found = await cals.plan(task.get("processDefinitionId") or "")
            key, instance = task.get("taskDefinitionKey") or "", task.get("processInstanceId") or ""
            sla = found.slas.get(key) if found else None
            if sla is None or not isinstance(sla.due, DueField):
                continue
            due = await cals.date(instance, sla.due.field, sla, await cals.of(found, instance))
            if due == (_time(task["due"]) if task.get("due") else None):
                continue
            for activity in (key, f"{key}_breach"):
                query = {"processInstanceId": instance, "activityId": activity, "timers": "true"}
                for job in await ctx.operaton.all_jobs(query):
                    jd = await ctx.operaton.job_definition(job["jobDefinitionId"])
                    after = _FROM_DATE.search(jd.get("jobConfiguration") or "")
                    if due is not None and after:
                        # not recalculated: a release published before issue 515 reads midnight UTC
                        at = due + timedelta(seconds=int(after["s"]))
                        await ctx.operaton.set_job_due(job["id"], at)
                    elif case_controls.reset_on_recalculate(jd):
                        await ctx.operaton.recalculate_due(job["id"], from_creation=True)
            async with ctx.db.begin() as conn:  # undone when the due date can't be set
                await _forget_sent(conn, task["id"], sla)
                await ctx.operaton.set_task_due(task["id"], due)
            out["date_followed"] += 1
        except Exception:
            log.warning(
                "due date not followed (task %s)",
                task["id"],
                exc_info=True,
                extra={"client": ctx.client.slug},
            )
            out["date_failed"] += 1
    return out


async def adjust(ctx: ClientContext, now: datetime | None = None) -> Counter[str]:
    """Set the real due date of every dormant working-day timer and task: counts
    `timer_adjusted`, `due_adjusted` and `adjust_failed` (retried next pass: still dormant)."""
    now = now or datetime.now(UTC)
    out: Counter[str] = Counter()
    dormant = (now + DORMANT_AFTER).astimezone(UTC).strftime(_STAMP)
    cals = Calendars(ctx)
    await cals.read_pauses()
    jobs = await ctx.operaton.all_jobs({"timers": "true", "dueDates": f"gt_{dormant}"})
    # not a held case's (issue 220): a suspended task can't be updated; it waits for the resume
    tasks = await ctx.operaton.all_tasks({"dueAfter": dormant, "active": "true"})
    if not jobs and not tasks:
        return out
    await cals.read_cases(jobs + tasks)
    definitions: dict[str, dict[str, Any]] = {}
    for job in jobs:
        try:
            found = await cals.plan(job.get("processDefinitionId") or "")
            if found is None or not job.get("createTime"):
                continue
            jd = job.get("jobDefinitionId") or ""
            if jd not in definitions:
                definitions[jd] = await ctx.operaton.job_definition(jd)
            key = timer_key(definitions[jd])
            if key not in found.timers:
                continue
            task_key, x = found.timers[key]
            sla, instance = found.slas[task_key], job.get("processInstanceId") or ""
            if sla.count != "working":  # the engine's own, dormant while its date is empty
                continue
            if cals.is_paused(instance):  # the resume or restore moves it, then it is set here
                continue
            cal, opened = await cals.of(found, instance), _time(job["createTime"])
            if isinstance(sla.due, DueField):
                due = await cals.date(instance, sla.due.field, sla, cal)
            else:
                due = add(opened, sla.due, cal) if sla.due else None
            at = moment(sla, x, opened, due, cal)
            if at is None:  # no date yet
                continue
            if x.from_ == "created" or not isinstance(sla.due, DueField):
                at = cals.later(at, opened, instance, sla, cal)
            await ctx.operaton.set_job_due(job["id"], at)
            await _record(ctx, job["id"], key, at)
            out["timer_adjusted"] += 1
        except Exception:  # the engine or database briefly down: still dormant, next pass
            log.warning("working-day timer not adjusted", extra={"client": ctx.client.slug})
            out["adjust_failed"] += 1
    for task in tasks:
        try:
            found = await cals.plan(task.get("processDefinitionId") or "")
            key = task.get("taskDefinitionKey") or ""
            sla = found.slas.get(key) if found else None
            if found is None or sla is None or not task.get("created"):
                continue
            if sla.count != "working" or not isinstance(sla.due, str):
                continue
            instance, opened = task.get("processInstanceId") or "", _time(task["created"])
            if cals.is_paused(instance):
                continue
            cal = await cals.of(found, instance)
            due = cals.later(add(opened, sla.due, cal), opened, instance, sla, cal)
            await ctx.operaton.set_task_due(task["id"], due)
            await _record(ctx, task["id"], "due", due)
            out["due_adjusted"] += 1
        except Exception:
            log.warning("working-day due not adjusted", extra={"client": ctx.client.slug})
            out["adjust_failed"] += 1
    return out
