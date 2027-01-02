"""`GET /app/kpis` (S3-41): the HTTP side of `zm_api.kpis`."""

from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import replace
from datetime import UTC, date, datetime, tzinfo
from typing import Annotated, Any, Literal
from uuid import UUID
from zoneinfo import ZoneInfo

from fastapi import Query
from pydantic import BaseModel, ConfigDict

from zm_api import cases, kpis, preview, releases, scope, tasks, workdays
from zm_api.context import ClientContext, ClientCtx, Preview, Viewer, client_router
from zm_api.errors import FieldError, Forbidden, NotFound, UnprocessableContent
from zm_schema.locale import timezone_of

routes = client_router()
"""The pilot's clients' time zone: months and weeks start at its midnight. shortcut: a client
setting once a client works elsewhere."""


class _Model(BaseModel):
    model_config = ConfigDict(use_attribute_docstrings=True)


class KpiPoint(_Model):
    period: date
    """The first day of the month, or the Monday of the week, in the request's `tz`."""
    value: float | None
    """Null: an `average` with nothing to average then."""


class KpiStageValue(_Model):
    stage: str
    name: str
    value: float
    """Days a run of the stage took (the KPI's `stat`); 0 when none ended in the range."""


class KpiGroupValue(_Model):
    key: str | None
    """The department's or the option's key, a status's or a reason's label (its key is its flow's
    or its decision's own); null for the cases of none."""
    label: str
    value: float


class KpiValue(_Model):
    key: str
    label: str
    type: Literal[
        "duration",
        "count",
        "open",
        "overdue",
        "rejected",
        "closed",
        "withdrawn",
        "in_cleanup",
        "stage_duration",
        "sum",
        "average",
    ]
    flow: str | None = None
    """The only flow it counts; null: every flow."""
    unit: Literal["count", "days", "number", "currency", "percent"]
    """`sum` and `average`: what their field holds."""
    field_unit: str | None = None
    """The unit of a `number` or `computed` field, e.g. `sq_ft`."""
    value: float | None
    """Over the range (the KPI's own `range` if it has one): cases (`count`; `rejected`,
    `closed` and `withdrawn`, those that ended so, from the day it was decided), or days
    (`duration`, `stage_duration`, rounded to 0.1); for `open`, `overdue` and `in_cleanup` (ended,
    their clean-up still open), how many are now; `sum` and `average`, of the field over the open
    cases, or over those that reached the KPI's `to` in the range. Null: an `average` with nothing
    to average (a `sum` of nothing is 0)."""
    previous: float | None
    """The same over the period before, of the same length: the months (or weeks) before the
    range, the last of them only as far as now is into the current one, so a partial month is
    compared with the same part of a month (for `open` and `overdue`: at that point). Null unless
    the KPI compares (`compare: previous_period`), and for an `average` with nothing to average
    then."""
    series: list[KpiPoint]
    """One point per month or week of the range, oldest first, 0 where nothing happened (an
    `average`: null); empty unless the KPI has `per`. The last point is the current, partial,
    month or week."""
    stages: list[KpiStageValue] = []
    """`stage_duration`: the value per stage, in flow order."""
    groups: list[KpiGroupValue] = []
    """A KPI split by department, status, a select field or the reason picked (`by`): the value per
    group as the cases stand now, the largest first. A case in two departments is in both."""
    cases: list[str] | None = None
    """With `?cases=true`: the codes of the cases it counts, or for a duration is measured over,
    that the user may see, for a list of them."""
    others: int = 0
    """With `?cases=true`: how many more it counts (a wider `scope`'s, or deleted for good)."""
    counted: int = 0
    """How many cases it is worked out over. With none a duration has nothing to measure: its 0 is
    no figure."""
    planned: int | None = None
    """How many cases its `plan` date puts in the period by now (openings against plan); null
    without one."""
    definition: str = ""
    """What it measures and over which period, in a sentence, e.g. "Sites that finished Launch in
    the last 12 months."."""
    scope: Literal["mine", "department", "client"] = "mine"
    """Whose cases it is counted over: those the user may see (their case list's), those that
    reached one of their departments (`departments`), or every case of the client. A tile wider
    than `mine` says so ("All sites", "Legal sites")."""
    scopes: list[Literal["mine", "department", "client"]] = ["mine"]
    """The views the user may ask for (`?scope=`): the client's `kpi_scope` (`switchable`: all
    three), or the KPI's own `scope` alone."""
    departments: list[str] = []
    """`department` view: the names of the user's departments it is counted over."""


def _now() -> datetime:
    return datetime.now(UTC)


def _zone(name: str) -> tzinfo:
    try:
        return ZoneInfo(name)
    except (KeyError, ValueError, OSError):  # ZoneInfoNotFoundError is a KeyError
        pass
    error = FieldError(path="/tz", message="an IANA time zone, e.g. Asia/Kolkata")
    raise UnprocessableContent(f"Unknown time zone '{name}'", errors=[error])


async def _mine(ctx: ClientContext, uid: UUID, levels: Mapping[str, int]) -> frozenset[str] | None:
    """The codes of the cases the user's scope admits (S3-D4), as their case list reads them;
    None for `all`."""
    async with ctx.db.connect() as conn:
        sc, _ = await scope.user_scope(conn, uid, levels)
    if sc == "all":
        return None
    inbox = await tasks.list_tasks(ctx, uid, "mine", archived=True)
    who = await cases.viewer(ctx, uid, levels, inbox, archived=None)
    return None if who.scope == "all" else who.seen


def _hidden(release: releases.ReleaseRow, levels: Mapping[str, int]) -> dict[str, set[str]]:
    """By flow, the fields a case on the release hides from the user, as its page does."""
    return {
        f["key"]: cases.unseen_fields(
            release.forms.get(f"start:{f['key']}"), release.workflow, levels
        )
        for f in release.workflow["flows"]
    }


async def _as_seen(
    ctx: ClientContext, facts: kpis.Facts, live: int, levels: Mapping[str, int]
) -> kpis.Facts:
    """The facts with the fields a case's own release hides from the user, where the live one shows
    them (`_hidden` leaves out the KPIs whose fields that one hides)."""
    on = {(c.release, c.flow) for c in facts.cases}
    older = {v for v, _ in on if v not in (None, live)}
    if not older:
        return facts
    async with ctx.db.connect() as conn:
        workflows = await tasks._workflows(conn, older)
        starts = await cases._start_forms(conn, older)
    hidden = {
        (v, flow): cases.unseen_fields(starts.get((v, flow)), workflows[v], levels)
        for v, flow in on
        if v is not None and v in older
    }
    return replace(facts, hidden=hidden)


def _names(workflow: Mapping[str, Any], levels: Mapping[str, int]) -> list[str]:
    org = workflow.get("org", {}).get("departments", [])
    return [d["name"] for d in org if d["key"] in levels]


def _asked(workflow: Mapping[str, Any], asked: kpis.View | None) -> kpis.View:
    """The view asked for, if the client's `kpi_scope` allows it (403 otherwise); its default
    when none is."""
    allowed = kpis.views(workflow)
    if asked is None:
        return allowed[0]
    if asked not in allowed:
        raise Forbidden(f"KPIs here are counted over {' or '.join(allowed)} cases, not {asked}")
    return asked


def _answer(
    found: Sequence[kpis.Value],
    names: list[str],
    listed: bool,
    cuts: Mapping[kpis.View, frozenset[str] | None],
) -> list[KpiValue]:
    """`listed`: with the cases each counts, those of the user's own cut only."""
    out = []
    for f in found:
        v = KpiValue.model_validate(replace(f, cases=None), from_attributes=True)
        if v.scope == "department":
            v.departments = names
        if listed and f.cases is not None:
            mine = cuts["mine"]
            v.cases = sorted(f.cases if mine is None else f.cases & mine)
            every = int(f.value) if f.unit == "count" else len(f.cases)
            v.others = every - len(v.cases)
        out.append(v)
    return out


async def _cuts(
    views: set[kpis.View],
    mine: Callable[[], Awaitable[frozenset[str] | None]],
    workflow: Mapping[str, Any],
    facts: kpis.Facts,
    levels: Mapping[str, int],
) -> dict[kpis.View, frozenset[str] | None]:
    """The codes of each view the answer needs (None: every case). Department: the cases that
    reached one of the user's departments, and their own."""
    out: dict[kpis.View, frozenset[str] | None] = {"client": None}
    if views & {"mine", "department"}:
        out["mine"] = await mine()
    if "department" in views:
        own = out["mine"] or frozenset()
        out["department"] = own | kpis.reached(workflow, facts, levels.keys())
    return out


def _needed(
    workflow: Mapping[str, Any], shown: Sequence[Mapping[str, Any]], asked: kpis.View, listed: bool
) -> set[kpis.View]:
    found: set[kpis.View] = {"mine"} if listed else set()
    for k in shown:
        mine = kpis.choices(workflow, k)
        found.add(asked if asked in mine else mine[0])
    return found


@routes.get("/kpis")
async def get_kpis(
    ctx: ClientCtx,
    uid: Viewer,
    keys: Annotated[str | None, Query(description="Comma-separated KPI keys; none: all.")] = None,
    range_: Annotated[str, Query(alias="range", pattern=r"^[1-9][0-9]?[mw]$")] = "12m",
    tz: Annotated[
        str | None,
        Query(max_length=64, description="IANA time zone of the months; none: the client's."),
    ] = None,
    scope_: Annotated[
        kpis.View | None,
        Query(alias="scope", description="mine, department or client; none: the client's default."),
    ] = None,
    listed: Annotated[
        bool, Query(alias="cases", description="Also the cases each counts, to list them.")
    ] = False,
) -> list[KpiValue]:
    """The active release's KPIs the user may see (each KPI's `visible_to`; without one, every
    user; one that reads a field, only who sees the field, and without the cases whose own release
    hides it from them), those named in `keys` only when given, over `range`: `12m` is this month
    and the 11 before, `8w` this week and the 7 before (a KPI's own `range` wins, but for its
    series), months and weeks in `tz`, else the client's
    (`org.calendar.timezone`, DEFAULT_TIMEZONE unset). Over whose cases (`scope`) is what the
    client's `kpi_scope` allows, 403 otherwise: `viewer` (the default), `mine` only, the cases the
    user's scope admits (S3-D4), as their case list; `client`, every case only; `switchable`, any of
    `mine` (the default), `department` (the cases that reached one of the user's departments) and
    `client`. A KPI's own `scope` pins it. Counts, durations and totals only, from the client's
    stage history and the fields its KPIs name, read at most once per 5 minutes per client and cut
    to the user on every request: nothing of one user's is kept. Under a preview token (S2-08): the
    draft's KPIs over the mock cases' history (S3-42), cut to the persona as its case list is."""
    asked_zone = None if tz is None else _zone(tz)
    wanted = [k for k in keys.split(",") if k] if keys is not None else None
    now = _now()
    if isinstance(uid, Preview):
        view = await preview.open_view(ctx, uid, now)
        wf, levels = view.workflow, view.levels
        zone = asked_zone or _zone(timezone_of(wf))
        asked = _asked(wf, scope_)
        hidden = _hidden(view.release, levels)
        shown = kpis.visible(wf.get("kpis", []), levels, wanted, view.person.roles, hidden)
        made_up = preview.kpi_facts(view)
        held = preview.holdings(view)
        restricted = uid.initiator or scope.scope_of(wf, levels, False, held) != "all"

        async def preview_mine() -> frozenset[str] | None:
            return preview.seen_codes(view) if restricted else None

        cuts = await _cuts(_needed(wf, shown, asked, listed), preview_mine, wf, made_up, levels)
        found = kpis.answer(wf, shown, made_up, cuts, asked, now, range_, zone)
        return _answer(found, _names(wf, levels), listed, cuts)
    async with ctx.db.connect() as conn:
        me = await tasks.person(conn, uid)
        release = await releases.active_release(conn)
    if release is None:
        raise NotFound("Nothing has been published yet")
    wf = release.workflow
    zone = asked_zone or _zone(timezone_of(wf))
    asked = _asked(wf, scope_)
    hidden = _hidden(release, me.levels)
    shown = kpis.visible(wf.get("kpis", []), me.levels, wanted, me.roles, hidden)
    if not shown:
        return []

    region = workdays.calendar_of(wf).region_field

    fields = sorted(kpis.reads(wf.get("kpis", [])))
    decisions = any(k["type"] in kpis.ENDED_EARLY for k in wf.get("kpis", []))

    async def load() -> kpis.Facts:
        async with ctx.db.connect() as conn:
            return await kpis.load_facts(conn, fields, decisions, region)

    # the client's facts, unscoped, are all that is kept: each user's cut is made here
    read = " ".join(
        [ctx.client.slug, *fields, *(["+decisions"] if decisions else [])]
        + ([f"+region:{region}"] if region else [])
    )
    every = (await kpis.facts(read, load)).kept(wf)
    if kpis.reads(shown):
        every = await _as_seen(ctx, every, release.version, me.levels)

    async def live_mine() -> frozenset[str] | None:
        return await _mine(ctx, uid, me.levels)

    cuts = await _cuts(_needed(wf, shown, asked, listed), live_mine, wf, every, me.levels)
    found = kpis.answer(wf, shown, every, cuts, asked, now, range_, zone)
    return _answer(found, _names(wf, me.levels), listed, cuts)
