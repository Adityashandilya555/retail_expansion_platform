"""KPIs (S3-41, blueprint §12): the `kpis` of a release, computed from the client's facts.

The facts come from the client's own database, through the versioned warehouse functions:
`app.wh_v2_stages` (one row per stage run: start, end and how it ended, migration 0028) and
`app.wh_v1_cases` (each case's process, 0017), with a case's end taken from the decision, before its
clean-up (`_ENDS`, issue 709). They hold ids, keys, times and states only, never a
field value (D5). A `sum` or an `average` (issue 457) also reads the values of its field, and of
the select field it is split by, from `app.case_values`: those fields' alone, and only people
whose level sees them get the KPI (`visible`). The agent never writes SQL: a KPI is a type, stage
milestones and a field (`zm_schema.models.Kpi`), and `compute` is the one place that turns them
into numbers, for the live release and for a preview's made-up history alike
(`zm_api.preview.kpi_facts`, over `zm_api.preview_mock`).

The range is the current month (or ISO week) and the ones before it: `12m` is this month and the
11 before, up to now. The previous period ends as far into its last month (or week) as now is
into the current one, so a partial current month is compared with the same part of a month, not
a whole one. Months and weeks are those of a time zone (the client's calendar timezone unless
`GET /app/kpis?tz=` says otherwise): a launch at 02:00 IST on the 1st is that month's.
Days per stage and overdue leave out the time a case was on hold with its clock paused (issue 521);
`duration`, from one milestone to another, is the calendar's.
A series has a point per month or week of the range, oldest first; a period without data is 0, but
for an `average`: with nothing to average it is null, as its value and `previous` are.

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
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta, tzinfo
from statistics import mean, median
from typing import Any, Literal

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from zm_api import approvals, pauses, tasks, workdays
from zm_api.lookups import CASE_STATUS_SQL, ENDING_SQL
from zm_api.pauses import Pause, paused
from zm_schema import audience
from zm_schema.blocks import steps_in
from zm_schema.locale import plural_label
from zm_schema.models import Calendar

Unit = Literal["count", "days", "number", "currency", "percent"]
AMOUNTS = ("sum", "average")
ENDINGS = ("rejected", "closed", "withdrawn")
ENDED_EARLY = (*ENDINGS, "in_cleanup")
"""The types over cases that ended before their last stage (issue 709)."""
CASES = (*AMOUNTS, *ENDED_EARLY, "count", "open", "overdue")
"""The types that are a figure over a set of cases (`_cases`)."""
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
    """When a case started and ended (null while it runs): a rejected, closed or withdrawn one on
    the decision, whether or not its clean-up is done (issue 709)."""

    case: str
    flow: str
    started_at: datetime
    ended_at: datetime | None
    archived_at: datetime | None = None
    """Archived then (issue 555): not open from there on."""
    status: str | None = None
    """The key of its business status now (#231)."""
    end_state: str | None = None
    """`completed`, `rejected`, `closed` or `withdrawn` once it ended."""
    ended_in: str | None = None
    """The stage of the decision that rejected or closed it (issue 458), with the reason picked."""
    reason: str | None = None
    reason_label: str | None = None
    release: int | None = None
    """The release it is on."""
    status_label: str | None = None
    """What that status was called when the case got it, as the case list shows it."""
    cleaned_at: datetime | None = None
    """When its process ended, its clean-up done; null while that is open."""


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
    away: Mapping[str, Sequence[Pause]] = field(default_factory=dict)
    """Of those, when it was archived: not open then, as a case on hold is."""
    deleted: Sequence["Counted"] = ()
    """What is kept of cases deleted for good (issue 556): in `count` only, over every case."""
    days_off: workdays.Holidays = field(default_factory=list)
    """The client's holidays, which a stage target on working days skips (issue 520)."""
    regions: Mapping[str, str] = field(default_factory=dict)
    """Case -> its region, whose own holidays it skips too."""
    values: Mapping[tuple[str, str], Sequence[tuple[datetime, Any]]] = field(default_factory=dict)
    """(case, field) → what was filled in and when, oldest first: the fields of `reads` only."""
    hidden: Mapping[tuple[int | None, str], AbstractSet[str]] = field(default_factory=dict)
    """(release, flow) → the fields its cases hide from the reader: a KPI that reads one leaves
    those cases out (`_Index.of`)."""
    statuses: Mapping[tuple[str, str | None], Sequence[tuple[datetime, str]]] = field(
        default_factory=dict
    )
    """(case, department) → each business status it got, oldest first; None: the main one's."""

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
            values={k: v for k, v in self.values.items() if k[0] in codes},
        )


@dataclass(frozen=True)
class Point:
    period: date
    """The first day of the month or week."""
    value: float | None


@dataclass(frozen=True)
class StageValue:
    stage: str
    name: str
    value: float


@dataclass(frozen=True)
class GroupValue:
    key: str | None
    label: str
    value: float


@dataclass(frozen=True)
class Value:
    key: str
    label: str
    type: str
    unit: Unit
    value: float | None
    """Null: an `average` with nothing to average."""
    previous: float | None
    series: list[Point] = field(default_factory=list)
    stages: list[StageValue] = field(default_factory=list)
    groups: list[GroupValue] = field(default_factory=list)
    cases: frozenset[str] | None = None
    """The codes it counts, or for a duration those it is measured over."""
    counted: int = 0
    """How many cases that is: with none, a duration's 0 is no figure at all."""
    planned: int | None = None
    """How many its `plan` puts in the period by now; None without a `plan`."""
    definition: str = ""
    """What it measures, in a sentence (`definition`)."""
    field_unit: str | None = None
    flow: str | None = None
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
    away: Mapping[str, Sequence[Pause]] = field(default_factory=dict)
    deleted: Sequence[Counted] = ()
    values: Mapping[tuple[str, str], Sequence[tuple[datetime, Any]]] = field(default_factory=dict)
    regions: Mapping[str, str] = field(default_factory=dict)
    calendars: Mapping[str | None, workdays.WorkCalendar] = field(default_factory=dict)
    """Region -> its working days; None: the client's."""

    def late(self, r: Run, stage: Mapping[str, Any], at: datetime) -> bool:
        """Whether the run was past its stage's target at `at` (issue 520)."""
        cal = self.calendars[self.regions.get(r.case)]
        due = workdays.stage_due(r.started_at, stage, cal, self.pauses.get(r.case, ()), at)
        return due is not None and at > due

    statuses: Mapping[tuple[str, str | None], Sequence[tuple[datetime, str]]] = field(
        default_factory=dict
    )

    def filled(self, case: str, key: str, t: datetime) -> Any:
        """The field's value in the case as it was at `t`; None before it was filled in."""
        found = self.values.get((case, key), ())
        return next((v for at, v in reversed(found) if at < t), None)

    def ran(self, case: str, start: datetime, end: datetime) -> timedelta:
        """`start`..`end` without the time the case stood still."""
        return end - start - paused(self.pauses.get(case, ()), start, end)

    @classmethod
    def of(
        cls,
        facts: Facts,
        flow: str | None,
        fields: AbstractSet[str],
        calendar: Calendar | None = None,
    ) -> "_Index":
        """Without the cases that hide any of `fields` (what the KPI reads) from the reader."""
        blind = {
            c.case
            for c in facts.cases
            if not fields.isdisjoint(facts.hidden.get((c.release, c.flow), ()))
        }
        cases = [c for c in facts.cases if flow in (None, c.flow) and c.case not in blind]
        runs = [r for r in facts.runs if flow in (None, r.flow) and r.case not in blind]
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
        return cls(
            cases,
            runs,
            reached,
            began,
            facts.pauses,
            facts.away,
            deleted,
            values=facts.values,
            statuses=facts.statuses,
            regions=facts.regions,
            calendars=calendars,
        )


def _open_at(c: CaseSpan, t: datetime, away: Iterable[Pause] = ()) -> bool:
    """Open at `t`, and not archived then: now, or (`away`) before it was restored. On hold is
    open."""
    return (
        c.started_at < t
        and (c.ended_at is None or c.ended_at >= t)
        and (c.archived_at is None or c.archived_at >= t)
        and not any(p.start < t and (p.end is None or t <= p.end) for p in away)
    )


def reads(kpis: Iterable[Mapping[str, Any]]) -> set[str]:
    """The fields the KPIs read: what they add up, the planned dates, and the select fields they
    are split by or narrowed to."""
    kpis = list(kpis)
    picks = [k.get(name) for k in kpis for name in ("by", "where")]
    return {k[name] for k in kpis for name in ("field", "plan") if k.get(name)} | {
        p["field"] for p in picks if isinstance(p, Mapping)
    }


def _cases(
    kpi: Mapping[str, Any],
    ix: _Index,
    lo: datetime,
    hi: datetime,
    sla: Mapping[tuple[str, str], Mapping[str, Any]],
) -> dict[str, float]:
    """The cases a KPI of `CASES` counts over [lo, hi), each with what it counts for: those that
    reached `to` or ended (`ENDINGS`) in it, else those open, overdue or in clean-up at `hi`; of
    them the ones its `where` and `reason` leave. One, or for a `sum` or an `average` its field as
    it was at `hi`; there a case without a number is left out."""
    kind = kpi["type"]
    # a count from before S3-41 may name only `from`
    if to := kpi.get("to") or (kpi.get("from") if kind == "count" else None):
        found = {case for (case, s), t in ix.reached.items() if s == to and lo <= t < hi}
    elif kind == "count":
        found = set()
    elif kind in ENDINGS:
        found = {
            c.case
            for c in ix.cases
            if (c.end_state == kind or (c.end_state == "withdrawn" and _withdrawn_too(kpi)))
            and c.ended_at is not None
            and lo <= c.ended_at < hi
            and kpi.get("reason") in (None, c.reason)
        }
    elif kind == "in_cleanup":
        found = {
            c.case
            for c in ix.cases
            if c.end_state in ENDINGS
            and c.ended_at is not None
            and c.ended_at < hi
            and (c.cleaned_at is None or c.cleaned_at >= hi)
        }
    else:
        found = _running(ix, hi)
    if kind == "overdue":  # with a stage run open at `hi` for past the stage's target
        found = {
            r.case
            for r in ix.runs
            if r.case in found
            and (r.flow, r.stage) in sla
            and r.end_state != "skipped"
            and (r.ended_at is None or r.ended_at >= hi)
            and ix.late(r, sla[r.flow, r.stage], hi)
        }
    if wanted := kpi.get("status"):  # issue 465: the status it had at `hi`
        given = {c: ix.statuses.get((c, kpi.get("status_of")), ()) for c in found}
        found = {c for c in found if [k for at, k in given[c] if at <= hi][-1:] == [wanted]}
    if where := kpi.get("where"):
        found = {c for c in found if ix.filled(c, where["field"], hi) == where["value"]}
    if kind not in AMOUNTS:
        return dict.fromkeys(found, 1)
    amounts = {c: ix.filled(c, kpi["field"], hi) for c in found}
    return {
        c: v for c, v in amounts.items() if isinstance(v, int | float) and not isinstance(v, bool)
    }


def _withdrawn_too(kpi: Mapping[str, Any]) -> bool:
    """A `closed` figure from before `withdrawn` was a type of its own counts both (issue 709)."""
    return kpi["type"] == "closed" and kpi.get("with_withdrawn") is not False


def _total(kind: str, amounts: Collection[float]) -> float | None:
    """How many, or for a sum and an average the figure of `amounts`. None: the average of nothing;
    the sum of nothing is 0."""
    if kind not in AMOUNTS:
        return len(amounts)
    if kind == "sum":
        return round(sum(amounts), 2)
    return round(mean(amounts), 2) if amounts else None


def _running(ix: _Index, t: datetime) -> set[str]:
    return {c.case for c in ix.cases if _open_at(c, t, ix.away.get(c.case, ()))}


def split(
    workflow: Mapping[str, Any],
    kpi: Mapping[str, Any],
    ix: _Index,
    counted: Mapping[str, float],
    hi: datetime,
) -> list[GroupValue]:
    """The figure per group of the KPI's `by` over the cases it counts (`_cases`), as they stand at
    `hi`, the largest first, the cases of no group last; a group without a case is left out."""
    by = kpi["by"]
    spans = {c.case: c for c in ix.cases if c.case in counted}
    names: dict[str, str]
    groups: dict[str, set[str]]
    if by == "department":
        none = "No department"
        names = {d["key"]: d["name"] for d in workflow["org"]["departments"]}
        owner = {
            (f["key"], s["key"]): s.get("department")
            for f in tasks.flat_flows(workflow)
            for s in f["stages"]
        }
        groups = {}
        for r in ix.runs:
            now = r.started_at < hi and (r.ended_at is None or r.ended_at >= hi)
            if now and r.end_state != "skipped" and (d := owner.get((r.flow, r.stage))):
                groups.setdefault(r.case, set()).add(d)
        if kpi["type"] in ENDED_EARLY:  # it is in no stage any more: whose decision ended it
            decided = {c: owner.get((s.flow, s.ended_in or "")) for c, s in spans.items()}
            groups = {c: {d} for c, d in decided.items() if d}
    elif by == "reason":
        none = "No reason"
        names = {}  # by label too: a reason's id is one decision's own
        groups = {c: {s.reason_label or s.reason} for c, s in spans.items() if s.reason}
    elif by == "status":
        none = "No status"
        # grouped by the label each case has: two flows may use one key for different statuses, and
        # a release may have renamed or dropped one since
        names = {}
        groups = {c.case: {c.status_label or c.status} for c in ix.cases if c.status}
    else:
        none = "Not filled in"
        options = workflow["fields"][by["field"]].get("options") or []
        names = {o["id"]: o["label"] for o in options}
        filled = {c: ix.filled(c, by["field"], hi) for c in counted}
        groups = {case: {v} for case, v in filled.items() if isinstance(v, str) and v}
    found: dict[str | None, list[float]] = {}
    for case, amount in counted.items():
        for key in groups.get(case) or (None,):
            found.setdefault(key, []).append(amount)
    out = [
        GroupValue(key, none if key is None else names.get(key, key), _total(kpi["type"], amounts))
        for key, amounts in found.items()
    ]
    return sorted(out, key=lambda g: (g.key is None, -g.value, g.label))


def measure(
    kpi: Mapping[str, Any],
    ix: _Index,
    lo: datetime,
    hi: datetime,
    sla: Mapping[tuple[str, str], Mapping[str, Any]],
    stage: str | None = None,
    known: Collection[str] = (),
) -> float | None:
    """The KPI over [lo, hi): what happened in it (count, rejected, closed, withdrawn, duration,
    stage_duration, a sum or an average with `to`), or how things stood at `hi` (open, overdue,
    in_cleanup, a sum or an average). `stage`
    narrows stage_duration to one stage; without it, stage_duration counts the runs of `known`
    stages only (a sub-flow use's own run spans its stages: it isn't one). None: the average of
    nothing."""
    kind = kpi["type"]
    if kind in CASES:
        found = _total(kind, _cases(kpi, ix, lo, hi, sla).values())
        if kind != "count" or kpi.get("where"):  # no field is kept of a deleted case
            return found
        to = kpi.get("to") or kpi.get("from")
        return found + sum(d.n for d in ix.deleted if d.stage == to and lo <= d.at < hi)
    spans = [took for _, took in _spans(kpi, ix, lo, hi, stage, known)]
    return _stat(spans, kpi.get("stat", "median"))


def _spans(
    kpi: Mapping[str, Any],
    ix: _Index,
    lo: datetime,
    hi: datetime,
    stage: str | None,
    known: Collection[str],
) -> list[tuple[str, float]]:
    """What a duration sums up: (case, seconds) for each it measured in [lo, hi)."""
    if kpi["type"] == "duration":
        out = []
        for (case, s), t in ix.reached.items():
            if not kpi.get("from") or s != kpi.get("to") or not lo <= t < hi:
                continue
            since = ix.began.get((case, kpi["from"]))
            if since is not None and since <= t:
                out.append((case, ix.ran(case, since, t).total_seconds()))
        return out
    return [  # stage_duration
        (r.case, ix.ran(r.case, r.started_at, r.ended_at).total_seconds())
        for r in ix.runs
        if r.end_state in _ENDED
        and r.ended_at is not None
        and lo <= r.ended_at < hi
        and (r.stage == stage if stage is not None else r.stage in known)
    ]


def _planned(kpi: Mapping[str, Any], ix: _Index, lo: date, now: datetime, today: date) -> int:
    """How many cases the KPI's `plan` date, as it is now, puts from `lo` to `today`: of those its
    `where` leaves, whatever became of them."""
    where = kpi.get("where")
    due = {c.case: ix.filled(c.case, kpi["plan"], now) for c in ix.cases}
    return sum(
        1
        for case, day in due.items()
        # an ISO date reads in order as text
        if isinstance(day, str)
        and lo.isoformat() <= day[:10] <= today.isoformat()
        and (not where or ix.filled(case, where["field"], now) == where["value"])
    )


_PERIODS = {"1m": "this month", "1w": "this week"}


def definition(workflow: Mapping[str, Any], kpi: Mapping[str, Any], range_: str = "12m") -> str:
    """What the KPI measures, in a sentence written from what it is computed by, so it can't say
    anything else: "Median days from LOI starting to Launch finishing, over the sites that finished
    Launch in the last 12 months." """
    flows = [f for f in workflow["flows"] if kpi.get("flow") in (None, f["key"])]
    many = plural_label(flows[0]) if len(flows) == 1 else "Cases"
    noun = many.lower()
    stages = {s["key"]: s["name"] for s in stage_list(workflow, kpi.get("flow"))}
    fields = workflow.get("fields", {})
    label = {k: f["label"] for k, f in fields.items()}
    n, unit = parse_range(kpi.get("range") or range_)
    when = _PERIODS.get(f"{n}{unit}") or f"in the last {n} {'months' if unit == 'm' else 'weeks'}"
    stat = "Average" if kpi.get("stat") == "mean" else "Median"
    kind = kpi["type"]
    to = kpi.get("to") or (kpi.get("from") if kind == "count" else None)
    end = stages.get(to or "", to)
    done = f"{noun} that finished {end} {when}"
    if kind == "duration":
        start = stages.get(kpi.get("from") or "", kpi.get("from"))
        took = f"{end} took" if to == kpi.get("from") else f"from {start} starting to {end} ending"
        said = f"{stat} days {took}, over the {done}"
    elif kind == "stage_duration":
        said = f"{stat} days a stage took, over the stages that ended {when}"
    elif kind in AMOUNTS:
        what = label.get(kpi["field"], kpi["field"])
        said = f"{what}, {'added up' if kind == 'sum' else 'averaged'} over the "
        said += done if to else f"open {noun}"
    elif kind == "overdue":
        said = f"Open {noun} that have been in a stage longer than its target"
    elif kind == "open":
        said = f"{many} open now"
    elif kind in ENDINGS:
        said = f"{many} {'closed or withdrawn' if _withdrawn_too(kpi) else kind} {when}"
        if kind != "withdrawn":  # which is never reopened
            said += " and not reopened"
    elif kind == "in_cleanup":
        said = f"{many} rejected, closed or withdrawn whose clean-up is still open"
    else:
        said = f"{many} that finished {end} {when}"
    only = []
    if status := kpi.get("status"):
        statuses = {s["key"]: s["label"] for f in flows for s in f.get("statuses") or []}
        named = {d["key"]: d["name"] for d in workflow.get("org", {}).get("departments", [])}
        of = kpi.get("status_of")
        whose = f"{named.get(of, of)}'s status" if of else "the status"
        only.append(f"{whose} is {statuses.get(status, status)}")
    if reason := kpi.get("reason"):
        only.append(f"the reason is {_reasons(workflow, kpi.get('flow')).get(reason, reason)}")
    if where := kpi.get("where"):
        options = fields.get(where["field"], {}).get("options") or []
        value = next((o["label"] for o in options if o["id"] == where["value"]), where["value"])
        only.append(f"{label.get(where['field'], where['field'])} is {value}")
    if only:
        said += f", only where {' and '.join(only)}"
    if plan := kpi.get("plan"):
        said += f", against those whose {label.get(plan, plan)} fell in the same time"
    return f"{said}."


def _reasons(workflow: Mapping[str, Any], flow: str | None) -> dict[str, str]:
    """Each reason a decision of the flow (any flow when None) may be given, by id: its label."""
    steps = (
        t
        for f in tasks.flat_flows(workflow)
        if flow in (None, f["key"])
        for s in f["stages"]
        for t in steps_in(s["tasks"])
    )
    return {
        r["id"]: r["label"]
        for t in steps
        for given in (t.get("approval") or {}, *(t.get("outcomes") or []))
        for r in given.get("reject_reasons") or []
    }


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
    """Each KPI over the range ending `now` (its own `range` if it has one, but for the series),
    months and weeks in `tz`, as `GET /app/kpis` answers it."""
    over = window(now, *parse_range(range_), tz)
    out = []
    for k in kpis:
        w = window(now, *parse_range(k["range"]), tz) if k.get("range") else over
        start = w.start
        stages = stage_list(workflow, k.get("flow"))
        known = {s["key"] for s in stages}
        sla = {  # by flow too: each has its own target for a stage of the same key
            (f["key"], s["key"]): s
            for f in tasks.flat_flows(workflow)
            for s in f["stages"]
            if s.get("sla_days")
        }
        ix = _Index.of(facts, k.get("flow"), reads([k]), workdays.calendar_of(workflow))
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
                for label, lo, hi in periods(over.start, now, per, tz)
            ]
        fd = workflow.get("fields", {}).get(k.get("field") or "", {})
        cases = _cases(k, ix, start, now, sla) if k["type"] in CASES else None
        counted = {c for c, _ in _spans(k, ix, start, now, None, known)} if cases is None else cases
        today = now.astimezone(tz).date()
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
                unit=_unit(k["type"], fd),
                field_unit=fd.get("unit"),
                flow=k.get("flow"),
                value=value,
                previous=previous,
                series=series,
                stages=by_stage,
                groups=split(workflow, k, ix, cases, now) if k.get("by") and cases else [],
                cases=frozenset(counted),
                counted=len(counted),
                planned=_planned(k, ix, start.astimezone(tz).date(), now, today)
                if k.get("plan")
                else None,
                definition=definition(workflow, k, range_),
            )
        )
    return out


def _unit(kind: str, field_def: Mapping[str, Any]) -> Unit:
    if kind in AMOUNTS:
        of: dict[str, Unit] = {"currency": "currency", "percent": "percent"}
        return of.get(field_def.get("type", ""), "number")
    return "days" if kind in ("duration", "stage_duration") else "count"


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
    hidden: Mapping[str, AbstractSet[str]] | None = None,
) -> list[Mapping[str, Any]]:
    """The KPIs the user may see (their `visible_to`), those of `keys` only (in that order) when
    given; a key the release hasn't, or the user may not see, is left out. A KPI without
    `visible_to` goes to every user: which pages show it isn't checked (it says nothing a page
    the user can't open would, over their own cases). `roles`: the role keys they hold (#510).
    `hidden`: by flow, the fields a case hides from them (`cases.unseen_fields`): a KPI over the
    flow that reads one is left out."""

    def reads_hidden(k: Mapping[str, Any]) -> bool:
        mine = reads([k])
        return any(mine & h for flow, h in (hidden or {}).items() if k.get("flow") in (None, flow))

    held = frozenset(roles)
    shown = {
        k["key"]: k
        for k in kpis
        if audience.admits(k.get("visible_to"), levels, held) and not reads_hidden(k)
    }
    if keys is None:
        return list(shown.values())
    return [shown[k] for k in dict.fromkeys(keys) if k in shown]


# --- facts from the client's database ------------------------------------------------------------


_ENDS = (
    "left join (select x.run, min(x.time_) at time zone 'UTC' as at from ("
    "select d.proc_inst_id_ as run, d.time_, bool_or(d.text_ = 'open') over"
    " (partition by d.proc_inst_id_ order by d.time_ desc, d.sequence_counter_ desc) as reopened"
    " from operaton.act_hi_detail d where d.name_ = 'case_status'"
    ") x where not x.reopened group by x.run) e on e.run = c.process_instance_id"
)
"""When the case's end was decided, as `e.at`: the first `case_status` since it was last `open`. A
reopened case's new instance starts with the old ending, then is set `open` (`repair._reopen`). Null
for one that runs. Read for all cases at once: looked up per case, it took the square of their
number."""


async def load_facts(
    conn: AsyncConnection,
    fields: Collection[str] = (),
    decisions: bool = False,
    region_field: str | None = None,
) -> Facts:
    """Every stage run and case of the client, by case code, from the versioned warehouse functions,
    every value of `fields` and, with `decisions`, what ended a case early, all as of one moment: a
    case whose deletion begins between two reads would else count twice, here and in
    `deleted_counts`. `conn` has read nothing yet.
    shortcut: all of them (`since` -infinity): a pilot's few hundred cases are a few thousand rows,
    read once per client per CACHE_SECONDS (`facts`). `region_field`:
    `org.calendar`'s, whose value now is each case's region."""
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
                "select c.code, v.flow_key, c.created_at, coalesce(e.at, v.ended_at) as ended_at,"
                " c.archived_at, c.status_key,"
                f" coalesce(nullif({ENDING_SQL}, 'open'), v.end_state) as end_state,"
                " c.release_version, c.status_label, v.ended_at as cleaned_at"
                " from app.wh_v1_cases('-infinity') v join app.cases c on c.id = v.case_id"
                f" {CASE_STATUS_SQL} {_ENDS}"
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
    statuses: dict[tuple[str, str | None], list[tuple[datetime, str]]] = {}
    for r in await conn.execute(
        text(
            "select c.code, s.department, s.at, s.key from app.case_statuses s"
            " join app.cases c on c.id = s.case_id where c.deleting_at is null order by s.at, s.id"
        )
    ):
        statuses.setdefault((r[0], r[1]), []).append((r[2], r[3]))
    values: dict[tuple[str, str], list[tuple[datetime, Any]]] = {}
    if fields:
        filled = await conn.execute(
            text(
                "select c.code, v.field, v.at, v.value"
                " from app.case_values v join app.cases c on c.id = v.case_id"
                " where v.field = any(:f) and c.deleting_at is null order by v.at, v.id"
            ),
            {"f": sorted(fields)},
        )
        for code, key, at, value in filled:
            values.setdefault((code, key), []).append((at, value))
    cases = [
        CaseSpan(
            *r[:7],
            release=r.release_version,
            status_label=r.status_label,
            cleaned_at=r.cleaned_at,
        )
        for r in spans
    ]
    if decisions:
        cases = await _decided(conn, cases)
    return Facts(
        deleted=[Counted(r[0], r[1], r[2], r[3]) for r in kept],
        cases=cases,
        runs=[Run(r[0], r[1], r[2], r[3], r[4], r[5]) for r in runs],
        pauses=await pauses.by_code(conn),
        away=await pauses.by_code(conn, archived=True),
        days_off=await workdays.holidays(conn),
        regions={code: region for code, region in regions if isinstance(region, str)},
        values=values,
        statuses=statuses,
    )


async def _decided(conn: AsyncConnection, cases: list[CaseSpan]) -> list[CaseSpan]:
    """The cases rejected or closed, with the stage and the reason of the decision that did it (the
    last one that ends a case, by the release it was made on); one ended any other way (a trigger, a
    person's Close) keeps none. A reopened case runs on a new instance: what ended the one before
    didn't end this one."""
    ended = [c.case for c in cases if c.end_state in ENDINGS]
    rows = (
        await conn.execute(
            text(
                "select c.code, s.task_def_key, s.outcome, s.reason, s.release_version"
                " from app.submissions s join app.cases c on c.id = s.case_id"
                " join operaton.act_hi_procinst p on p.id_ = c.process_instance_id"
                " where c.code = any(:c) and s.status = 'committed' and s.outcome is not null"
                " and s.created_at >= p.start_time_ at time zone 'UTC'"
                " order by s.created_at, s.id"
            ),
            {"c": ended},
        )
    ).all()
    workflows = await tasks._workflows(conn, {r.release_version for r in rows})
    by: dict[str, dict[str, Any]] = {}
    for r in rows:
        wf = workflows.get(r.release_version)
        if wf is not None and approvals.ends_case(wf, r.task_def_key, r.outcome):
            by[r.code] = {
                "ended_in": (tasks.stage_of(wf, r.task_def_key) or {}).get("key"),
                "reason": r.reason,
                "reason_label": approvals.reason_label(wf, r.task_def_key, r.outcome, r.reason),
            }
    return [replace(c, **by[c.case]) if c.case in by else c for c in cases]


_CACHE: OrderedDict[str, tuple[float, Facts]] = OrderedDict()
_LOADING: dict[str, asyncio.Lock] = {}


async def facts(client: str, load: Callable[[], Awaitable[Facts]]) -> Facts:
    """The facts of `client` (its slug, and what else decides what is read: another release may read
    other fields, or take the region from another), loaded by `load` at most once per
    CACHE_SECONDS: requests that miss
    together wait for one load. Every user's answer is computed from them per request, cut to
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
