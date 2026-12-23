"""Date rules and schedules (issue 246): the worker starts cases by itself, as the system user.

A pass over every ready client reads the active release and runs, in this order:

- `date_rules`: for each rule, each case of its flow whose date field plus the offset has fallen
  due (`due <= today`) and not longer ago than LOOKBACK_DAYS starts a case of the rule's
  `start_flow`, once per (rule, case, due date): a date moved by a correction is a new due date.
  Older due dates are skipped and logged, so publishing a rule doesn't flood.
- `schedules`: each flow with a `schedule` starts a case for the current cycle (the latest
  `anchor + k * every <= today`; no backfill), or one per matching case of `for_each.flow`.

Every case starts through the API's own start path, in process (`zm_api.tasks.start_case`), as the
system user and with a start key; the run row is written after, `on conflict do nothing`. A crash
between the two is safe: the next pass starts with the same key and finds the case. Dates are UTC.
Needs PLATFORM_DATABASE_URL and SECRETS_ENCRYPTION_KEY, like the reconciler.
"""

import asyncio
import logging
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any
from uuid import UUID

import sentry_sdk
from sqlalchemy import text

from zm_api import cases, releases, tasks
from zm_api.context import ClientContext, PlatformRegistry, Resolver
from zm_api.errors import ApiError, Conflict
from zm_api.registry import ready_clients
from zm_schema.semantics import add_period, calendar_period

log = logging.getLogger("zm_worker.schedules")

LOOKBACK_DAYS = 30
"""A due date older than this many days is skipped."""
ANCHOR = date(2000, 1, 1)
"""Where a schedule's cycles start when it names no `starts`."""


@dataclass(frozen=True)
class Source:
    id: UUID
    code: str
    instance: str
    """The case's process instance, where Operaton keeps its `case_status`."""


def cycle_start(anchor: date, every: tuple[int, int, int, int], today: date) -> date | None:
    """The latest `anchor + k * every` (k >= 0) on or before `today`; None before the anchor."""
    if anchor > today:
        return None
    _, years, months, days = every
    span = years * 12 + months
    if span:
        k = ((today.year - anchor.year) * 12 + today.month - anchor.month) // span
        while k > 0 and add_period(anchor, (1, 0, span * k, 0)) > today:
            k -= 1
    else:
        k = (today - anchor).days // days
    return add_period(anchor, (1, 0, span * k, days * k))


def _day(value: Any) -> date | None:
    """A stored date value (`YYYY-MM-DD`); None when it isn't one."""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


# --- the client's database ---------------------------------------------------------------------


async def _system_user(ctx: ClientContext) -> UUID:
    async with ctx.db.connect() as conn:
        found = (
            await conn.execute(text("select id from app.users where is_system"))
        ).scalar_one_or_none()
    if found is None:
        raise RuntimeError("the client has no system user: its vault is not at migration 0027")
    return found


async def _workflow(ctx: ClientContext) -> dict[str, Any] | None:
    async with ctx.db.connect() as conn:
        release = await releases.active_release(conn)
    return None if release is None else release.workflow


async def _field_values(ctx: ClientContext, flow: str, field: str) -> list[tuple[UUID, Any]]:
    """Each case of the flow with a value for the field: its latest (a correction counts)."""
    async with ctx.db.connect() as conn:
        rows = await conn.execute(
            text(
                "select distinct on (c.id) c.id, v.value from app.cases c"
                " join app.case_values v on v.case_id = c.id"
                " where c.flow_key = :f and c.archived_at is null and v.field = :x"
                " order by c.id, v.at desc, v.id desc"
            ),
            {"f": flow, "x": field},
        )
        return [(r.id, r.value) for r in rows]


async def _cases_of(ctx: ClientContext, flow: str) -> list[Source]:
    async with ctx.db.connect() as conn:
        rows = await conn.execute(
            text(
                "select id, code, process_instance_id from app.cases where flow_key = :f"
                " and archived_at is null order by created_at, id"
            ),
            {"f": flow},
        )
        return [Source(r.id, r.code, r.process_instance_id) for r in rows]


async def _values(ctx: ClientContext, case_id: UUID, fields: list[str]) -> dict[str, Any]:
    """The case's latest value of each field now, those set only."""
    if not fields:
        return {}
    async with ctx.db.connect() as conn:
        rows = await conn.execute(
            text(
                "select distinct on (field) field, value from app.case_values"
                " where case_id = :c and field = any(:f) order by field, at desc, id desc"
            ),
            {"c": case_id, "f": fields},
        )
        return {r.field: r.value for r in rows if r.value is not None}


async def _started_case(ctx: ClientContext, user: UUID, key: str) -> UUID | None:
    """The case an earlier start with this key made, if any."""
    async with ctx.db.connect() as conn:
        return (
            await conn.execute(
                text("select id from app.cases where created_by = :u and start_key = :k"),
                {"u": user, "k": key},
            )
        ).scalar_one_or_none()


async def _rule_done(ctx: ClientContext, rule: str, source: UUID, due: date) -> bool:
    async with ctx.db.connect() as conn:
        found = await conn.execute(
            text(
                "select 1 from app.date_rule_runs"
                " where rule = :r and source_case_id = :s and due_date = :d"
            ),
            {"r": rule, "s": source, "d": due},
        )
        return found.first() is not None


async def _record_rule(
    ctx: ClientContext, rule: str, source: UUID, due: date, started: UUID
) -> None:
    async with ctx.db.begin() as conn:
        await conn.execute(
            text(
                "insert into app.date_rule_runs (rule, source_case_id, due_date, started_case_id)"
                " values (:r, :s, :d, :c) on conflict do nothing"
            ),
            {"r": rule, "s": source, "d": due, "c": started},
        )


_NO_CASE = "00000000-0000-0000-0000-000000000000"


async def _schedule_done(ctx: ClientContext, flow: str, cycle: date, source: UUID | None) -> bool:
    async with ctx.db.connect() as conn:
        found = await conn.execute(
            text(
                "select 1 from app.schedule_runs where flow = :f and cycle_start = :d"
                " and coalesce(source_case_id, cast(:z as uuid)) = cast(:s as uuid)"
            ),
            {"f": flow, "d": cycle, "s": str(source or _NO_CASE), "z": _NO_CASE},
        )
        return found.first() is not None


async def _record_schedule(
    ctx: ClientContext, flow: str, cycle: date, source: UUID | None, started: UUID
) -> None:
    async with ctx.db.begin() as conn:
        await conn.execute(
            text(
                "insert into app.schedule_runs (flow, cycle_start, source_case_id, started_case_id)"
                " values (:f, :d, :s, :c) on conflict do nothing"
            ),
            {"f": flow, "d": cycle, "s": source, "c": started},
        )


# --- the passes --------------------------------------------------------------------------------


def _today(now: datetime | None) -> date:
    return (now or datetime.now(UTC)).astimezone(UTC).date()


async def _start(
    ctx: ClientContext,
    system: UUID,
    flow: str,
    values: dict[str, Any],
    key: str,
    out: Counter[str],
) -> UUID | None:
    """Start the case through the API's path; None (and counted `refused`) when it says no: a
    required value missing, a flow that is gone. Anything else (the engine, the database) raises:
    nothing is recorded, so the next pass starts again with the same key."""
    try:
        case, _ = await tasks.start_case(
            ctx, system, flow, values, start_key=key, check_starter=False
        )
    except Conflict as e:
        # the key is taken with other values: an earlier pass started the case and crashed before
        # its run row, and the values have changed since. That case is the one; record it.
        found = await _started_case(ctx, system, key)
        if found is None:
            log.warning("%s not started (%s): %r", flow, key, e, extra={"client": ctx.client.slug})
            out["refused"] += 1
            return None
        out["recovered"] += 1
        return found
    except ApiError as e:
        log.warning("%s not started (%s): %r", flow, key, e, extra={"client": ctx.client.slug})
        out["refused"] += 1
        return None
    return case.id


async def date_rules(ctx: ClientContext, now: datetime | None = None) -> Counter[str]:
    """Counts `started`, `skipped_old` and `refused`."""
    out: Counter[str] = Counter()
    today = _today(now)
    workflow = await _workflow(ctx)
    if workflow is None or not workflow.get("date_rules"):
        return out
    system = await _system_user(ctx)
    for rule in workflow["date_rules"]:
        offset = calendar_period(rule.get("offset") or "P0D")
        old = 0
        for case_id, raw in await _field_values(ctx, rule["flow"], rule["field"]):
            day = _day(raw)
            if day is None:
                continue
            due = add_period(day, offset)
            if due > today:
                continue
            if due <= today - timedelta(days=LOOKBACK_DAYS):
                old += 1
                continue
            if await _rule_done(ctx, rule["key"], case_id, due):
                continue
            key = f"zm-rule:{rule['key']}:{case_id}:{due.isoformat()}"
            values = await _values(ctx, case_id, rule.get("copy_fields") or [])
            before = out["recovered"]
            started = await _start(ctx, system, rule["start_flow"], values, key, out)
            if started is None:
                continue
            await _record_rule(ctx, rule["key"], case_id, due, started)
            out["started"] += out["recovered"] == before
        if old:
            out["skipped_old"] += old
            log.info(
                "date rule %s: %d due dates older than %d days skipped",
                rule["key"],
                old,
                LOOKBACK_DAYS,
                extra={"client": ctx.client.slug},
            )
    return out


async def _matching(ctx: ClientContext, for_each: dict[str, Any]) -> list[Source]:
    """The cases of `for_each.flow` with the wanted status, from Operaton's history
    (`case_status`): `completed`, `open` or `any`."""
    found = await _cases_of(ctx, for_each["flow"])
    want = for_each.get("status") or "completed"
    if want == "any" or not found:
        return found
    by_instance = cases._by_instance(
        await cases.history_variables(ctx, [c.instance for c in found], ["case_status"])
    )
    return [c for c in found if cases.case_status(by_instance.get(c.instance, {})) == want]


async def schedules(ctx: ClientContext, now: datetime | None = None) -> Counter[str]:
    """Counts `started` and `refused`."""
    out: Counter[str] = Counter()
    today = _today(now)
    workflow = await _workflow(ctx)
    if workflow is None:
        return out
    scheduled = [f for f in workflow.get("flows", []) if f.get("schedule")]
    if not scheduled:
        return out
    system = await _system_user(ctx)
    for flow in scheduled:
        schedule = flow["schedule"]
        anchor = _day(schedule.get("starts")) or ANCHOR
        cycle = cycle_start(anchor, calendar_period(schedule["every"]), today)
        if cycle is None:  # `starts` is still ahead
            continue
        each = schedule.get("for_each")
        sources: list[Source | None] = [None] if each is None else list(await _matching(ctx, each))
        for source in sources:
            source_id = None if source is None else source.id
            if await _schedule_done(ctx, flow["key"], cycle, source_id):
                continue
            key = f"zm-sched:{flow['key']}:{cycle.isoformat()}:{source_id or '-'}"
            values = (
                await _values(ctx, source_id, schedule.get("copy_fields") or [])
                if source_id is not None
                else {}
            )
            before = out["recovered"]
            started = await _start(ctx, system, flow["key"], values, key, out)
            if started is None:
                continue
            await _record_schedule(ctx, flow["key"], cycle, source_id, started)
            out["started"] += out["recovered"] == before
    return out


async def run_client(ctx: ClientContext, now: datetime | None = None) -> Counter[str]:
    return await date_rules(ctx, now) + await schedules(ctx, now)


async def run_all(now: datetime | None = None) -> dict[str, Counter[str]]:
    """Client slug → counts (`started`, `skipped_old`, `refused`, or `error`). One client failing
    is logged and doesn't stop the others."""
    registry = PlatformRegistry()
    resolver = Resolver(registry)
    out: dict[str, Counter[str]] = {}
    try:
        async with registry.engine().connect() as conn:
            rows = await ready_clients(conn)
        for row in rows:
            with sentry_sdk.isolation_scope() as scope:
                scope.set_tag("client", row.slug)
                try:
                    out[row.slug] = await run_client(await resolver.context(row), now)
                except Exception:
                    log.exception("schedules failed", extra={"client": row.slug})
                    out[row.slug] = Counter(error=1)
                    continue
                if out[row.slug]:
                    log.info("schedules %s", dict(out[row.slug]), extra={"client": row.slug})
    finally:
        await resolver.aclose()
    return out


def run_once(now: datetime | None = None) -> dict[str, Counter[str]]:
    return asyncio.run(run_all(now))
