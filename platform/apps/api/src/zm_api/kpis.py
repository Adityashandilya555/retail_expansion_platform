"""KPIs (S3-41, blueprint §12): the `kpis` of a release, computed from the client's facts.

The facts come from the client's own database, through the versioned warehouse functions:
`app.wh_v2_stages` (one row per stage run: start, end and how it ended, migration 0028) and
`app.wh_v1_cases` (each case's end, 0017). They hold ids, keys, times and states only, never a
field value (D5), and the numbers made of them are counts and durations. The agent never writes
SQL: a KPI is a type and stage milestones (`zm_schema.models.Kpi`), and `compute` is the one
place that turns them into numbers, for the live release and for a preview's made-up history
alike (`zm_api.preview.kpi_facts`, over `zm_api.preview_mock`).

The range is the current month (or ISO week) and the ones before it: `12m` is this month and the
11 before, up to now. The previous period ends as far into its last month (or week) as now is
into the current one, so a partial current month is compared with the same part of a month, not
a whole one. Months and weeks are those of a time zone (the client's calendar timezone unless
`GET /app/kpis?tz=` says otherwise): a launch at 02:00 IST on the 1st is that month's.
Days per stage and overdue leave out the time a case was on hold with its clock paused (issue 521);
`duration`, from one milestone to another, is the calendar's.
A series has a point per month or week of the range, oldest first; a period without data is 0.

Over whose cases is the client's choice (`kpi_scope`, a KPI's own `scope` winning): `viewer`
(the default) counts the cases the person's scope admits (S3-D4, `zm_api.scope`), as their case
list; `client` counts every case; `switchable` lets the person pick Mine, Department (the cases
that reached their departments) or All (`View`). The facts are kept per client, unscoped, and cut
to the person on every request (`answer`), so one person's figures are never kept, nor reach
another.
"""

import asyncio
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta, tzinfo
from statistics import mean, median
from typing import Any, Literal

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from zm_api import pauses, tasks, workdays
from zm_api.pauses import Pause, paused
from zm_schema import audience
from zm_schema.models import Calendar

Unit = Literal["count", "days"]
DAY = 86_400.0
CACHE_SECONDS = 300.0
CACHE_MAX = 64
"""Clients whose facts are kept per API process, each for CACHE_SECONDS."""
_ENDED = ("completed", "rejected")
"""A stage run that took its time to the end: what `stage_duration` measures."""


@dataclass(frozen=True)
class Run:
    """One run of a stage in a case (a `wh_v2_stages` row)."""

    case: str
    flow: str
    stage: str
    started_at: datetime
    ended_at: datetime | None
    end_state: str | None


@dataclass(frozen=True)
class CaseSpan:
    """When a case started and ended (null while it runs)."""

    case: str
    flow: str
    started_at: datetime
    ended_at: datetime | None
    archived_at: datetime | None = None
    """Archived then (issue 555): not open from there on."""


@dataclass(frozen=True)
class Counted:
    """How many deleted cases first completed a stage in the quarter of an hour from `at`
    (`app.deleted_counts`)."""

    flow: str
    stage: str
    at: datetime
    n: int


@dataclass(frozen=True)
class Facts:
    """Each case is named by its code, as the scope rules name it."""

    cases: Sequence[CaseSpan]
    runs: Sequence[Run]
    pauses: Mapping[str, Sequence[Pause]] = field(default_factory=dict)
    """When a case stood still while it ran: in no duration, and never overdue for it."""
    deleted: Sequence["Counted"] = ()
    """What is kept of cases deleted for good (issue 556): in `count` only, over every case."""
    days_off: workdays.Holidays = field(default_factory=list)
    """The client's holidays, which a stage target on working days skips (issue 520)."""
    regions: Mapping[str, str] = field(default_factory=dict)
    """Case -> its region, whose own holidays it skips too."""

    def kept(self, workflow: Mapping[str, Any]) -> "Facts":
        """Without the archived cases of the flows whose KPIs leave them out
        (`controls.archive.in_kpis`)."""
        out = {
            f["key"]
            for f in workflow.get("flows", [])
            if not ((f.get("controls") or {}).get("archive") or {}).get("in_kpis", True)
        }
        if not out:
            return self
        gone = {c.case for c in self.cases if c.archived_at is not None and c.flow in out}
        left = self.only({c.case for c in self.cases} - gone) if gone else self
        return replace(left, deleted=[d for d in self.deleted if d.flow not in out])

    def only(self, codes: Collection[str]) -> "Facts":
        """The facts of these cases only: a restricted scope's. A deleted case is nobody's."""
        return replace(
            self,
            cases=[c for c in self.cases if c.case in codes],
            runs=[r for r in self.runs if r.case in codes],
            deleted=(),
        )


@dataclass(frozen=True)
class Point:
    period: date
    """The first day of the month or week."""
    value: float


@dataclass(frozen=True)
class StageValue:
    stage: str
    name: str
    value: float


@dataclass(frozen=True)
class Value:
    key: str
    label: str
    type: str
    unit: Unit
    value: float
    previous: float | None
    series: list[Point] = field(default_factory=list)
    stages: list[StageValue] = field(default_factory=list)
    scope: str = "mine"
    """The view it is counted in (`View`)."""
    scopes: tuple[str, ...] = ("mine",)
    """The views the person may pick for it."""


# --- periods -----------------------------------------------------------------------------------


def parse_range(found: str) -> tuple[int, Literal["m", "w"]]:
    """`12m` → (12, "m"), `8w` → (8, "w"); ValueError otherwise."""
    n, unit = found[:-1], found[-1:]
    if unit not in ("m", "w") or not (n.isascii() and n.isdigit()) or not 1 <= int(n) <= 99:
        raise ValueError(f"range '{found}': a number from 1 to 99 and m or w, e.g. 12m")
    return int(n), "m" if unit == "m" else "w"


def _month(d: date, add: int = 0) -> date:
    n = d.year * 12 + d.month - 1 + add
    return date(n // 12, n % 12 + 1, 1)


def _trunc(d: date, per: Literal["m", "w"]) -> date:
    return _month(d) if per == "m" else d - timedelta(days=d.weekday())


def _step(d: date, per: Literal["m", "w"], n: int = 1) -> date:
    return _month(d, n) if per == "m" else d + timedelta(weeks=n)


def _at(d: date, tz: tzinfo) -> datetime:
    """Midnight starting `d` in `tz`."""
    return datetime(d.year, d.month, d.day, tzinfo=tz)


@dataclass(frozen=True)
class Window:
    start: datetime
    """The range: from here to now."""
    before: datetime
    """The previous period: from here to `before_end`."""
    before_end: datetime


def window(now: datetime, n: int, unit: Literal["m", "w"], tz: tzinfo = UTC) -> Window:
    """The range (`n` months or weeks in `tz`, the current one included, to `now`) and the
    previous period: the `n` before it, ending as far into its last month or week as `now` is
    into the current one."""
    current = _trunc(now.astimezone(tz).date(), unit)
    first = _step(current, unit, -(n - 1))
    into = now - _at(current, tz)
    start = _at(first, tz)
    # a month as long as `into` ends at its own end (31 March against February: all of it)
    last = _step(current, unit, -n)
    return Window(
        start,
        _at(_step(first, unit, -n), tz),
        min(_at(last, tz) + into, _at(_step(last, unit), tz)),
    )


def periods(
    start: datetime, now: datetime, per: Literal["m", "w"], tz: tzinfo = UTC
) -> list[tuple[date, datetime, datetime]]:
    """(label, from, to) per month or week in `tz` from `start` to `now`, each cut to the range."""
    out = []
    at = _trunc(start.astimezone(tz).date(), per)
    while _at(at, tz) < now:
        nxt = _step(at, per)
        out.append((at, max(_at(at, tz), start), min(_at(nxt, tz), now)))
        at = nxt
    return out


# --- measures (pure) ---------------------------------------------------------------------------


def _stat(values: list[float], stat: str) -> float:
    if not values:
        return 0
    return round((median if stat == "median" else mean)(values) / DAY, 1)


@dataclass(frozen=True)
class _Index:
    """The facts of one KPI's flow, looked up per case."""

    cases: list[CaseSpan]
    runs: list[Run]
    reached: dict[tuple[str, str], datetime]
    """(case, stage) → when the stage's first run completed."""
    began: dict[tuple[str, str], datetime]
    """(case, stage) → when the stage first started (skips aside)."""
    pauses: Mapping[str, Sequence[Pause]] = field(default_factory=dict)
    deleted: Sequence[Counted] = ()
    regions: Mapping[str, str] = field(default_factory=dict)
    calendars: Mapping[str | None, workdays.WorkCalendar] = field(default_factory=dict)
    """Region -> its working days; None: the client's."""

    def late(self, r: Run, stage: Mapping[str, Any], at: datetime) -> bool:
        """Whether the run was past its stage's target at `at` (issue 520)."""
        cal = self.calendars[self.regions.get(r.case)]
        due = workdays.stage_due(r.started_at, stage, cal, self.pauses.get(r.case, ()), at)
        return due is not None and at > due

    def ran(self, case: str, start: datetime, end: datetime) -> timedelta:
        """`start`..`end` without the time the case stood still."""
        return end - start - paused(self.pauses.get(case, ()), start, end)

    @classmethod
    def of(cls, facts: Facts, flow: str | None, calendar: Calendar | None = None) -> "_Index":
        cases = [c for c in facts.cases if flow in (None, c.flow)]
        runs = [r for r in facts.runs if flow in (None, r.flow)]
        reached: dict[tuple[str, str], datetime] = {}
        began: dict[tuple[str, str], datetime] = {}
        for r in runs:
            k = (r.case, r.stage)
            if r.end_state == "completed" and r.ended_at is not None:
                reached[k] = min(reached.get(k, r.ended_at), r.ended_at)
            if r.end_state != "skipped":
                began[k] = min(began.get(k, r.started_at), r.started_at)
        deleted = [d for d in facts.deleted if flow in (None, d.flow)]
        calendars = {
            region: workdays.WorkCalendar.of(calendar, facts.days_off, region)
            for region in {None, *facts.regions.values()}
        }
        return cls(cases, runs, reached, began, facts.pauses, deleted, facts.regions, calendars)


def _open_at(c: CaseSpan, t: datetime, pauses: Iterable[Pause] = ()) -> bool:
    """Open at `t`, and not archived then: now, or (`pauses`) before it was restored."""
    return (
        c.started_at < t
        and (c.ended_at is None or c.ended_at >= t)
        and (c.archived_at is None or c.archived_at >= t)
        and not any(p.start < t <= p.end for p in pauses)
    )


def measure(
    kpi: Mapping[str, Any],
    ix: _Index,
    lo: datetime,
    hi: datetime,
    sla: Mapping[str, Mapping[str, Any]],
    stage: str | None = None,
    known: Collection[str] = (),
) -> float:
    """The KPI over [lo, hi): what happened in it (count, duration, stage_duration), or how
    things stood at `hi` (open, overdue). `stage` narrows stage_duration to one stage; without
    it, stage_duration counts the runs of `known` stages only (a sub-flow use's own run spans its
    stages: it isn't one)."""
    kind = kpi["type"]
    if kind == "count":  # a count from before S3-41 may name only `from`
        to = kpi.get("to") or kpi.get("from")
        gone = sum(d.n for d in ix.deleted if d.stage == to and lo <= d.at < hi)
        return gone + sum(lo <= t < hi for (_, s), t in ix.reached.items() if s == to)
    if kind == "duration":
        if not (kpi.get("from") and kpi.get("to")):
            return 0
        spans = []
        for (case, s), t in ix.reached.items():
            if s != kpi["to"] or not lo <= t < hi:
                continue
            since = ix.began.get((case, kpi["from"]))
            if since is not None and since <= t:
                spans.append(ix.ran(case, since, t).total_seconds())
        return _stat(spans, kpi.get("stat", "median"))
    if kind == "stage_duration":
        spans = [
            ix.ran(r.case, r.started_at, r.ended_at).total_seconds()
            for r in ix.runs
            if r.end_state in _ENDED
            and r.ended_at is not None
            and lo <= r.ended_at < hi
            and (r.stage == stage if stage is not None else r.stage in known)
        ]
        return _stat(spans, kpi.get("stat", "median"))
    running = {c.case for c in ix.cases if _open_at(c, hi, ix.pauses.get(c.case, ()))}
    if kind == "open":
        return len(running)
    # overdue: a running case with a stage run open at `hi` for longer than the stage's sla_days
    # (`sla`: the stages that have some)
    late = {
        r.case
        for r in ix.runs
        if r.case in running
        and r.stage in sla
        and r.end_state != "skipped"
        and (r.ended_at is None or r.ended_at >= hi)
        and ix.late(r, sla[r.stage], hi)
    }
    return len(late)


def stage_list(workflow: Mapping[str, Any], flow: str | None) -> list[dict[str, Any]]:
    """The stages of the flow (every flow's when None), flattened, each once, in flow order."""
    out: dict[str, dict[str, Any]] = {}
    for f in tasks.flat_flows(workflow):
        if flow in (None, f["key"]):
            for s in f["stages"]:
                out.setdefault(s["key"], s)
    return list(out.values())


def compute(
    workflow: Mapping[str, Any],
    kpis: Iterable[Mapping[str, Any]],
    facts: Facts,
    now: datetime,
    range_: str = "12m",
    tz: tzinfo = UTC,
) -> list[Value]:
    """Each KPI over the range ending `now`, months and weeks in `tz`, as `GET /app/kpis`
    answers it."""
    n, unit = parse_range(range_)
    w = window(now, n, unit, tz)
    start = w.start
    out = []
    for k in kpis:
        stages = stage_list(workflow, k.get("flow"))
        known = {s["key"] for s in stages}
        sla = {s["key"]: s for s in stages if s.get("sla_days")}
        ix = _Index.of(facts, k.get("flow"), workdays.calendar_of(workflow))
        value = measure(k, ix, start, now, sla, known=known)
        previous = (
            measure(k, ix, w.before, w.before_end, sla, known=known)
            if k.get("compare") == "previous_period"
            else None
        )
        series = []
        if k.get("per"):
            per: Literal["m", "w"] = "m" if k["per"] == "month" else "w"
            series = [
                Point(label, measure(k, ix, lo, hi, sla, known=known))
                for label, lo, hi in periods(start, now, per, tz)
            ]
        by_stage = []
        if k["type"] == "stage_duration":
            by_stage = [
                StageValue(s["key"], s["name"], measure(k, ix, start, now, sla, s["key"]))
                for s in stages
            ]
        out.append(
            Value(
                key=k["key"],
                label=k["label"],
                type=k["type"],
                unit="days" if k["type"] in ("duration", "stage_duration") else "count",
                value=value,
                previous=previous,
                series=series,
                stages=by_stage,
            )
        )
    return out


View = Literal["mine", "department", "client"]
"""Whose cases a KPI is counted over (`GET /app/kpis?scope=`): those the person may see (their
level's scope, as their case list), those that reached one of their departments (and their own),
or every case of the client."""
VIEWS: dict[str, tuple[View, ...]] = {
    "viewer": ("mine",),
    "client": ("client",),
    "switchable": ("mine", "department", "client"),
}
"""The views a client's `kpi_scope` allows, its default first."""


def views(workflow: Mapping[str, Any]) -> tuple[View, ...]:
    """The views the client's `kpi_scope` allows (absent: `viewer`), its default first."""
    return VIEWS.get(workflow.get("kpi_scope") or "viewer", VIEWS["viewer"])


def choices(workflow: Mapping[str, Any], kpi: Mapping[str, Any]) -> tuple[View, ...]:
    """The views of one KPI: its own `scope` pins it (`viewer`: mine), else the client's."""
    pinned = kpi.get("scope")
    if pinned is not None:
        return ("client",) if pinned == "client" else ("mine",)
    return views(workflow)


def reached(workflow: Mapping[str, Any], facts: Facts, departments: Collection[str]) -> set[str]:
    """Codes of the cases a stage of `departments` has started in (not skipped): a department's
    cases, from the same facts as the figures."""
    theirs = {s["key"] for s in stage_list(workflow, None) if s.get("department") in departments}
    return {r.case for r in facts.runs if r.stage in theirs and r.end_state != "skipped"}


def answer(
    workflow: Mapping[str, Any],
    kpis: Iterable[Mapping[str, Any]],
    facts: Facts,
    cuts: Mapping[View, Collection[str] | None],
    asked: View,
    now: datetime,
    range_: str = "12m",
    tz: tzinfo = UTC,
) -> list[Value]:
    """`compute` for one person: each KPI in the view `asked` (a pinned KPI in its own), over the
    cases of that view's cut (`cuts`: the codes per view; None: every case). Nothing of it is
    kept: one person's figures never reach another. A deleted case counts in the client's view
    only, also beside someone who sees every case."""
    cut: dict[View, Facts] = {}
    out = []
    for k in kpis:
        mine = choices(workflow, k)
        view = asked if asked in mine else mine[0]
        codes = None if view == "client" else cuts[view]
        if codes is None:
            use = facts if view == "client" else replace(facts, deleted=())
        else:
            use = cut.get(view) or cut.setdefault(view, facts.only(codes))
        [found] = compute(workflow, [k], use, now, range_, tz)
        out.append(replace(found, scope=view, scopes=mine))
    return out


def visible(
    kpis: Iterable[Mapping[str, Any]],
    levels: Mapping[str, int],
    keys: Sequence[str] | None,
    roles: Iterable[str] = (),
) -> list[Mapping[str, Any]]:
    """The KPIs the user may see (their `visible_to`), those of `keys` only (in that order) when
    given; a key the release hasn't, or the user may not see, is left out. A KPI without
    `visible_to` goes to every user: which pages show it isn't checked (it says nothing a page
    the user can't open would, over their own cases). `roles`: the role keys they hold (#510)."""
    held = frozenset(roles)
    shown = {k["key"]: k for k in kpis if audience.admits(k.get("visible_to"), levels, held)}
    if keys is None:
        return list(shown.values())
    return [shown[k] for k in dict.fromkeys(keys) if k in shown]


# --- facts from the client's database ------------------------------------------------------------


async def load_facts(conn: AsyncConnection, region_field: str | None = None) -> Facts:
    """Every stage run and case of the client, by case code, from the versioned warehouse
    functions, all as of one moment: a case whose deletion begins between two reads would else count
    twice, here and in `deleted_counts`. `conn` has read nothing yet. shortcut: all of them (`since`
    -infinity): a pilot's few hundred cases are a few thousand rows, read once per client per
    CACHE_SECONDS (`facts`). `region_field`: `org.calendar`'s, the one value read."""
    await conn.execute(text("set transaction isolation level repeatable read"))
    runs = (
        await conn.execute(
            text(
                "select c.code, s.flow_key, s.stage, s.started_at, s.ended_at, s.end_state"
                " from app.wh_v2_stages('-infinity') s join app.cases c on c.id = s.case_id"
                " where c.deleting_at is null"
            )
        )
    ).all()
    spans = (
        await conn.execute(
            text(
                "select c.code, v.flow_key, c.created_at, v.ended_at, c.archived_at"
                " from app.wh_v1_cases('-infinity') v join app.cases c on c.id = v.case_id"
                " where c.deleting_at is null"
            )
        )
    ).all()
    kept = await conn.execute(text("select flow_key, stage, at, n from app.deleted_counts"))
    regions = await conn.execute(
        text(
            "select distinct on (v.case_id) c.code, v.value from app.case_values v"
            " join app.cases c on c.id = v.case_id where v.field = :f and c.deleting_at is null"
            " order by v.case_id, v.at desc, v.id desc"
        ),
        {"f": region_field},
    )
    return Facts(
        deleted=[Counted(r[0], r[1], r[2], r[3]) for r in kept],
        cases=[CaseSpan(r[0], r[1], r[2], r[3], r[4]) for r in spans],
        runs=[Run(r[0], r[1], r[2], r[3], r[4], r[5]) for r in runs],
        pauses=await pauses.by_code(conn),
        days_off=await workdays.holidays(conn),
        regions={code: region for code, region in regions if isinstance(region, str)},
    )


_CACHE: OrderedDict[str, tuple[float, Facts]] = OrderedDict()
_LOADING: dict[str, asyncio.Lock] = {}


async def facts(client: str, load: Callable[[], Awaitable[Facts]]) -> Facts:
    """The facts of `client` (its slug, and what else decides what is read: another release may take
    the region from another field), loaded by `load` at most once per CACHE_SECONDS: requests that
    miss together wait for one load. Every user's answer is computed from them per request, cut to
    their scope, so nothing user-specific is kept."""
    found = _CACHE.get(client)
    if found is not None and found[0] >= time.monotonic():
        return found[1]
    lock = _LOADING.setdefault(client, asyncio.Lock())
    async with lock:
        found = _CACHE.get(client)
        if found is not None and found[0] >= time.monotonic():
            return found[1]
        loaded = await load()
        _CACHE[client] = (time.monotonic() + CACHE_SECONDS, loaded)
        _CACHE.move_to_end(client)
        while len(_CACHE) > CACHE_MAX:
            gone, _ = _CACHE.popitem(last=False)
            _LOADING.pop(gone, None)
        return loaded
