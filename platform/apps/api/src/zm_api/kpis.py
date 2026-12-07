"""KPIs (S3-41, blueprint §12): the `kpis` of a release, computed from the client's facts.

The facts come from the client's own database, through the versioned warehouse functions:
`app.wh_v2_stages` (one row per stage run: start, end and how it ended, migration 0028) and
`app.wh_v1_cases` (each case's end, 0017). They hold ids, keys, times and states only, never a
field value (D5), and the numbers made of them are counts and durations. The agent never writes
SQL: a KPI is a type and stage milestones (`zm_schema.models.Kpi`), and `compute` is the one
place that turns them into numbers, for the live release and for a preview's made-up history
alike (`zm_api.preview.kpi_facts`).

The range is the current month (or ISO week) and the ones before it: `12m` is this month and the
11 before, up to now; the previous period is the same length just before. A series has a point
per month or week of the range, oldest first; a period without data is 0.
"""

import time
from collections import OrderedDict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from statistics import mean, median
from typing import Any, Literal

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from zm_api import tasks
from zm_schema import audience

Unit = Literal["count", "days"]
DAY = 86_400.0
CACHE_SECONDS = 300.0
CACHE_MAX = 256
"""Answers kept per API process: per client, release, keys and range, for CACHE_SECONDS."""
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


@dataclass(frozen=True)
class Facts:
    cases: Sequence[CaseSpan]
    runs: Sequence[Run]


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


def _at(d: date) -> datetime:
    return datetime(d.year, d.month, d.day, tzinfo=UTC)


def window(now: datetime, n: int, unit: Literal["m", "w"]) -> tuple[datetime, datetime]:
    """The start of the range (`n` months or weeks, the current one included) and of the one
    before it."""
    first = _step(_trunc(now.astimezone(UTC).date(), unit), unit, -(n - 1))
    return _at(first), _at(_step(first, unit, -n))


def periods(
    start: datetime, now: datetime, per: Literal["m", "w"]
) -> list[tuple[date, datetime, datetime]]:
    """(label, from, to) per month or week from `start` to `now`, each cut to the range."""
    out = []
    at = _trunc(start.date(), per)
    while _at(at) < now:
        nxt = _step(at, per)
        out.append((at, max(_at(at), start), min(_at(nxt), now)))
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

    @classmethod
    def of(cls, facts: Facts, flow: str | None) -> "_Index":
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
        return cls(cases, runs, reached, began)


def _open_at(c: CaseSpan, t: datetime) -> bool:
    return c.started_at < t and (c.ended_at is None or c.ended_at >= t)


def measure(
    kpi: Mapping[str, Any],
    ix: _Index,
    lo: datetime,
    hi: datetime,
    sla: Mapping[str, int],
    stage: str | None = None,
) -> float:
    """The KPI over [lo, hi): what happened in it (count, duration, stage_duration), or how
    things stood at `hi` (open, overdue). `stage` narrows stage_duration to one stage."""
    kind = kpi["type"]
    if kind == "count":  # a count from before S3-41 may name only `from`
        to = kpi.get("to") or kpi.get("from")
        return sum(lo <= t < hi for (_, s), t in ix.reached.items() if s == to)
    if kind == "duration":
        if not (kpi.get("from") and kpi.get("to")):
            return 0
        spans = []
        for (case, s), t in ix.reached.items():
            if s != kpi["to"] or not lo <= t < hi:
                continue
            since = ix.began.get((case, kpi["from"]))
            if since is not None and since <= t:
                spans.append((t - since).total_seconds())
        return _stat(spans, kpi.get("stat", "median"))
    if kind == "stage_duration":
        spans = [
            (r.ended_at - r.started_at).total_seconds()
            for r in ix.runs
            if r.end_state in _ENDED
            and r.ended_at is not None
            and lo <= r.ended_at < hi
            and stage in (None, r.stage)
        ]
        return _stat(spans, kpi.get("stat", "median"))
    running = {c.case for c in ix.cases if _open_at(c, hi)}
    if kind == "open":
        return len(running)
    # overdue: a running case with a stage run open at `hi` for longer than the stage's sla_days
    late = {
        r.case
        for r in ix.runs
        if r.case in running
        and r.stage in sla
        and r.end_state != "skipped"
        and r.started_at + timedelta(days=sla[r.stage]) < hi
        and (r.ended_at is None or r.ended_at >= hi)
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
) -> list[Value]:
    """Each KPI over the range ending `now`, as `GET /app/kpis` answers it."""
    n, unit = parse_range(range_)
    start, before = window(now, n, unit)
    out = []
    for k in kpis:
        stages = stage_list(workflow, k.get("flow"))
        sla = {s["key"]: s["sla_days"] for s in stages if s.get("sla_days")}
        ix = _Index.of(facts, k.get("flow"))
        value = measure(k, ix, start, now, sla)
        previous = (
            measure(k, ix, before, start, sla) if k.get("compare") == "previous_period" else None
        )
        series = []
        if k.get("per"):
            per: Literal["m", "w"] = "m" if k["per"] == "month" else "w"
            series = [
                Point(label, measure(k, ix, lo, hi, sla))
                for label, lo, hi in periods(start, now, per)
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


def visible(
    kpis: Iterable[Mapping[str, Any]], levels: Mapping[str, int], keys: Sequence[str] | None
) -> list[Mapping[str, Any]]:
    """The KPIs the user may see (their `visible_to`), those of `keys` only (in that order) when
    given; a key the release hasn't, or the user may not see, is left out."""
    shown = {k["key"]: k for k in kpis if audience.admits(k.get("visible_to"), levels)}
    if keys is None:
        return list(shown.values())
    return [shown[k] for k in dict.fromkeys(keys) if k in shown]


# --- facts from the client's database ------------------------------------------------------------


async def load_facts(conn: AsyncConnection) -> Facts:
    """Every stage run and case of the client, from the versioned warehouse functions.
    shortcut: all of them (`since` -infinity); a pilot's few hundred cases are a few thousand
    rows, read at most once per CACHE_SECONDS per range and keys."""
    runs = (
        await conn.execute(
            text(
                "select case_id, flow_key, stage, started_at, ended_at, end_state"
                " from app.wh_v2_stages('-infinity')"
            )
        )
    ).all()
    spans = (
        await conn.execute(
            text(
                "select v.case_id, v.flow_key, c.created_at, v.ended_at"
                " from app.wh_v1_cases('-infinity') v join app.cases c on c.id = v.case_id"
            )
        )
    ).all()
    return Facts(
        cases=[CaseSpan(str(r[0]), r[1], r[2], r[3]) for r in spans],
        runs=[Run(str(r[0]), r[1], r[2], r[3], r[4], r[5]) for r in runs],
    )


_CACHE: OrderedDict[tuple[Any, ...], tuple[float, list[Value]]] = OrderedDict()


def cached(key: tuple[Any, ...]) -> list[Value] | None:
    found = _CACHE.get(key)
    if found is None or found[0] < time.monotonic():
        _CACHE.pop(key, None)
        return None
    return found[1]


def remember(key: tuple[Any, ...], values: list[Value]) -> None:
    _CACHE[key] = (time.monotonic() + CACHE_SECONDS, values)
    _CACHE.move_to_end(key)
    while len(_CACHE) > CACHE_MAX:
        _CACHE.popitem(last=False)
