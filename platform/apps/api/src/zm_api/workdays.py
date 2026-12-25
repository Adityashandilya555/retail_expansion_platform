"""Days counted on the client's working days, in its timezone (issue 257): the worker's step
deadlines (`zm_worker.working_days`) and the stage targets the API shows (issue 520)."""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from zm_api.pauses import Pause, paused
from zm_schema.models import DEFAULT_TIMEZONE, Calendar
from zm_schema.semantics import duration_seconds

WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
Holidays = list[tuple[date, str | None]]
"""Each holiday with the region it is for; None: company-wide."""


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


async def holidays(conn: AsyncConnection) -> Holidays:
    return [(d, r) for d, r in await conn.execute(text("select date, region from app.holidays"))]


def calendar_of(workflow: Mapping[str, Any]) -> Calendar:
    return Calendar.model_validate(workflow.get("org", {}).get("calendar") or {})


def counts_working(stages: Iterable[Mapping[str, Any]]) -> bool:
    return any(s.get("sla_days") and s.get("sla_count") == "working" for s in stages)


def stage_due(
    started: datetime,
    stage: Mapping[str, Any],
    cal: WorkCalendar,
    still: Iterable[Pause],
    now: datetime,
) -> datetime | None:
    """When a stage begun at `started` is overdue: its `sla_days` later, counted as a step's
    deadline is (issue 520), and moved on by how long the case stood still up to `now`. None without
    a target."""
    if not (days := stage.get("sla_days")):
        return None
    if stage.get("sla_count") != "working":
        return started + timedelta(days=days) + paused(still, started, now)
    try:
        due = add(started, f"P{days}D", cal)
        for p in still:
            since, until = max(p.start, started), min(p.end or now, now)
            if since < until:
                due = forward(due, working_time(since, until, cal), cal)
    except ValueError:  # every day of a year is off: no such day
        return None
    return due
