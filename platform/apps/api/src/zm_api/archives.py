"""Archive a case, and restore it (issue 555).

An archived case (`app.cases.archived_at`) is in no list, queue, search or open count, and nothing
of it is deleted: its steps, files, comments and history stay, its page still opens by its link.
Who may archive and who may restore are the flow's `controls.archive` and `controls.restore`, read
from the live release like `controls.close`, so a change reaches every case. Unset: client admins,
and only cases that have ended.

A case archived while it runs is paused as a hold does (`case_controls.suspend_case`), and its due
dates are written down. Restoring moves each due date on by the time it was away, so nothing is
overdue because of it, then wakes the case; one that was on hold before stays on hold. The dates
are counted from those written down (one that wasn't is added before anything moves), so a restore
that failed half-way can simply be tried again; the case is paused until one is saved.
A wait until a date in the outside world (a lease's start) isn't moved.

Archive, restore, repair and close hold the case's one lock (`endings.locked`): never two at once.

Every write on a case calls `tasks.refuse_archived`. A list that forgets archived cases is the risk:
the queries that leave them out read `archived_at is null`.
"""

import logging
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from uuid import UUID

from fastapi import Response
from pydantic import AwareDatetime, BaseModel, ConfigDict
from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection

from zm_api import (
    case_controls,
    cases,
    endings,
    handovers,
    hooks,
    more_time,
    reassign,
    releases,
    scope,
    start_rules,
    tasks,
    uniques,
)
from zm_api.context import ClientContext, ClientCtx, UserId, client_router
from zm_api.errors import ApiError, Conflict, Forbidden, NotFound
from zm_api.operaton import Json, time_of, time_or_none

_log = logging.getLogger(__name__)

Kind = Literal["archive", "restore", "junk"]
SAID = {
    "archive": "archive this case",
    "restore": "restore this case",
    "junk": "move this case to Junk",
}
IN_JUNK = "The case is in Junk: take it out first"
ONLY_ENDED = "Only a case that has ended can be archived here: close it first"
CLOSING = "The case is closing: its clean-up is running"
DORMANT = timedelta(days=3000)
"""A due date further off than this isn't set yet: a working-day SLA the worker still has to work
out (`zm_worker.working_days`)."""
PARKED = timedelta(hours=1)
SWEEP = 200
"""Cases of a flow one automatic pass archives at most."""
GIVE_UP = 3
"""Engine errors in a row after which an automatic pass stops: the engine is away (issue 801)."""


# --- who may (pure) ------------------------------------------------------------------------------


@dataclass(frozen=True)
class Actor:
    """Someone of the client, as the rules read them."""

    id: UUID
    admin: bool
    levels: Mapping[str, int]
    roles: Collection[str]
    held: Collection[str] = ()
    """The roles that are their own, not those of someone they cover for (issue 556)."""


def control(workflow: Mapping[str, Any], flow: str, kind: str) -> Mapping[str, Any]:
    """The flow's `controls.<kind>`; empty when it says nothing."""
    found = tasks._flow(workflow, flow) or {}
    return (found.get("controls") or {}).get(kind) or {}


def named(rule: Mapping[str, Any], who: Actor, initiator: UUID | None) -> bool:
    """The rule names the person: as a client admin (unless it says not), or in its `who`."""
    if who.admin and rule.get("admins", True):
        return True
    return start_rules.admits(
        rule.get("who") or [],
        user_id=who.id,
        initiator=initiator,
        memberships=who.levels,
        roles=who.roles,
    )


def may(
    workflow: Mapping[str, Any],
    flow: str,
    kind: str,
    who: Actor,
    initiator: UUID | None,
    values: Mapping[str, Any],
) -> bool:
    """Whether the flow's `controls.<kind>` lets the person act on a case with these values."""
    rule = control(workflow, flow, kind)
    return named(rule, who, initiator) and start_rules.holds(rule, workflow, values)


def ever(rules: Iterable[tuple[str, Mapping[str, Any]]], who: Actor) -> bool:
    """Whether the Archive page has anything for the person: some flow (`every_rule`) lets them
    archive, restore, move to Junk or delete (issue 556), if only the cases they started."""
    from zm_api import junk  # which imports this module

    return any(
        junk.may_delete(workflow, flow, who)
        or any(named(control(workflow, flow, kind), who, who.id) for kind in SAID)
        for flow, workflow in rules
    )


async def every_rule(
    conn: AsyncConnection, live: Mapping[str, Any]
) -> list[tuple[str, Mapping[str, Any]]]:
    """Every flow with the workflow whose `controls` count for its cases, as `rules_from`: the live
    release's, and for a flow it dropped each release its cases are still on."""
    here = [f["key"] for f in live["flows"]]
    dropped = (
        await conn.execute(
            text(
                "select distinct flow_key, release_version from app.cases"
                " where not flow_key = any(:here)"
            ),
            {"here": here},
        )
    ).all()
    own = await tasks._workflows(conn, {r.release_version for r in dropped})
    return [(k, live) for k in here] + [(r.flow_key, own[r.release_version]) for r in dropped]


async def actor(conn: AsyncConnection, user_id: UUID, me: tasks.Person | None = None) -> Actor:
    me = me or await tasks.person(conn, user_id)
    admin = await conn.execute(
        text("select is_client_admin from app.users where id = :u"), {"u": user_id}
    )
    held = await conn.execute(
        text("select role from app.role_holders where user_id = :u"), {"u": user_id}
    )
    return Actor(
        user_id,
        bool(admin.scalar_one_or_none()),
        me.levels,
        me.roles,
        frozenset(held.scalars()),
    )


# --- the case ------------------------------------------------------------------------------------


async def in_scope(ctx: ClientContext, user_id: UUID, code: str) -> tuple[tasks.Case, tasks.Person]:
    """The case and the person; 404 when it isn't theirs to see."""
    async with ctx.db.connect() as conn:
        case = (await tasks._cases_by_code(conn, [code])).get(code)
        if case is None:
            raise NotFound("No such case")
        me = await tasks.person(conn, user_id)
    if not await cases.visible(ctx, user_id, case, me.levels):
        raise NotFound("No such case")
    return case, me


async def _for(
    ctx: ClientContext, user_id: UUID, kind: Kind, code: str
) -> tuple[tasks.Case, Mapping[str, Any]]:
    """The case and its flow's rule, for someone who may. Out of scope is 404 before any 403."""
    case, me = await in_scope(ctx, user_id, code)
    async with ctx.db.connect() as conn:
        return case, await allowed(conn, user_id, kind, case, me)


async def allowed(
    conn: AsyncConnection,
    user_id: UUID | None,
    kind: Kind,
    case: tasks.Case,
    me: tasks.Person | None = None,
) -> Mapping[str, Any]:
    """The flow's rule, if it lets the person (None: the system, which only its condition binds) act
    on the case as it is now; 403 if not. Asked again once the case is held: a value or the rule may
    have changed since."""
    rules = await _rules(conn, case)
    rule = control(rules, case.flow, kind)
    ok = start_rules.holds(rule, rules, await uniques._current(conn, case.id))
    if ok and user_id is not None:
        initiator = await conn.execute(
            text("select created_by from app.cases where id = :c"), {"c": case.id}
        )
        ok = named(rule, await actor(conn, user_id, me), initiator.scalar_one())
    if not ok:
        raise Forbidden(f"You can't {SAID[kind]}")
    return rule


async def _rules(conn: AsyncConnection, case: tasks.Case) -> Mapping[str, Any]:
    own = (await tasks._workflows(conn, [case.release_version]))[case.release_version]
    live = await releases.active_release(conn)
    return endings.rules_from(live and live.workflow, own, case.flow)


# --- archive -------------------------------------------------------------------------------------


class ArchiveIn(BaseModel):
    model_config = ConfigDict(use_attribute_docstrings=True)

    reason: case_controls.Reason
    """Shown on the Archive page and in the case's activity."""


class RestoreIn(BaseModel):
    reason: case_controls.Reason | None = None


class ArchiveOut(BaseModel):
    code: str
    archived: bool


async def archive(ctx: ClientContext, user_id: UUID, code: str, body: ArchiveIn) -> ArchiveOut:
    """Archive the case for someone who may: 404/403 as `_for`, 409 for one the flow doesn't let
    be archived now."""
    await _for(ctx, user_id, "archive", code)
    await archive_case(ctx, code, body.reason, by=user_id)
    return ArchiveOut(code=code, archived=True)


async def archive_case(ctx: ClientContext, code: str, reason: str, *, by: UUID | None) -> None:
    """Archive the case, if `by` may as it is now (None: the system, only one that has ended). One
    that still runs is paused; a failure after that takes it back."""
    woken: tuple[str, list[Json]] | None = None
    try:
        async with ctx.db.begin() as conn:
            case = await endings.locked(conn, code)
            await tasks.hold_unarchived(conn, case.id)  # no value of it changes from here on
            rule = await allowed(conn, by, "archive", case)
            open_now = await ctx.operaton.find_instances({"businessKey": code})
            state: dict[str, Any] | None = None
            if any(i["id"] == case.process_instance_id for i in open_now):
                await _may_pause(ctx, case, by is not None and bool(rule.get("open")))
                held = await hooks._held(conn, case.id)
                if not held:
                    woken = (case.process_instance_id, open_now)
                await case_controls.suspend_case(
                    ctx.operaton, code, case.process_instance_id, open_now
                )
                state = {"held": held, **await _dues(ctx, code)}
            await conn.execute(
                text(
                    "update app.cases set archived_at = now(), archive_state = :s where id = :c"
                ).bindparams(bindparam("s", type_=JSONB(none_as_null=True))),
                {"s": state, "c": case.id},
            )
            await endings.record_control(conn, case.id, "archive", reason, by, "client")
            await conn.execute(  # mail not sent yet is settled: an archived case tells nobody
                text(
                    "update app.notifications set sent_at = now(), suppressed_at = now()"
                    " where case_id = :c and channel = 'email' and sent_at is null"
                ),
                {"c": case.id},
            )
    except BaseException:
        if woken is not None:
            await _wake_again(ctx, code, woken[0])
        raise


async def _may_pause(ctx: ClientContext, case: tasks.Case, running: bool) -> None:
    status = await cases.status_of(ctx, case)
    if status != "open":  # closed by a person reads `closed` while its clean-up still runs
        raise Conflict(CLOSING)
    if not running:
        raise Conflict(ONLY_ENDED)


async def _wake_again(ctx: ClientContext, code: str, main: str) -> None:
    """The archive didn't happen: the case runs on."""
    try:
        found = await ctx.operaton.find_instances({"businessKey": code})
        await case_controls.activate_case(ctx.operaton, main, found)
    except ApiError:
        _log.exception("archive: couldn't wake a case after a failed archive")


async def _timers(ctx: ClientContext, code: str) -> list[Json]:
    out: list[Json] = []
    for i in await ctx.operaton.find_instances({"businessKey": code}):
        out += await ctx.operaton.all_jobs({"processInstanceId": i["id"], "timers": "true"})
    return out


async def _tasks(ctx: ClientContext, code: str) -> list[Json]:
    return await ctx.operaton.all_tasks({"processInstanceBusinessKey": code})


async def _dues(ctx: ClientContext, code: str) -> dict[str, dict[str, str]]:
    """Every due date of the case now, by timer and by task."""
    return {
        "jobs": {j["id"]: j["dueDate"] for j in await _timers(ctx, code) if j.get("dueDate")},
        "tasks": {t["id"]: t["due"] for t in await _tasks(ctx, code) if t.get("due")},
    }


# --- restore -------------------------------------------------------------------------------------


async def restore(ctx: ClientContext, user_id: UUID, code: str, body: RestoreIn) -> ArchiveOut:
    """Bring the case back for someone who may: 404/403 as `_for`, 409 when it isn't archived, 422
    when another case took one of its unique values meanwhile."""
    await _for(ctx, user_id, "restore", code)
    await restore_case(ctx, code, body.reason, by=user_id)
    return ArchiveOut(code=code, archived=False)


async def restore_case(
    ctx: ClientContext, code: str, reason: str | None, *, by: UUID | None
) -> None:
    """Bring the case back as it was, if `by` may as it is now (None: the system). A failure after
    it was woken pauses it again."""
    woken: tasks.Case | None = None
    found = await _write_down(ctx, code)
    try:
        # nobody hands a step on while its due date is written (issue 858); this lock first, as
        # more_time, and let go before what a failure does, which asks for a connection again
        async with (
            uniques.said(ctx, by, (), "/code"),
            reassign.moving(ctx, found.id) as held,
            handovers.on(ctx, held).db.begin() as conn,
        ):
            case = await endings.locked(conn, code)
            if case.archived_at is None:
                raise Conflict("The case isn't archived")
            if case.junked_at is not None:
                raise Conflict(IN_JUNK)
            if by is not None:
                await allowed(conn, by, "restore", case)
            status = await uniques.ending(conn, case.id)
            await uniques.recheck(conn, case.id, status)
            state = await _state(conn, code)
            if state is not None:
                woken = case
                await _wake(ctx, conn, case, state, datetime.now(UTC))
                await conn.execute(
                    text(
                        "insert into app.case_pauses (case_id, started_at, ended_at)"
                        " values (:c, :a, greatest(now(), :a))"
                    ),
                    {"c": case.id, "a": case.archived_at},
                )
            await conn.execute(
                text("update app.cases set archived_at = null, archive_state = null where id = :c"),
                {"c": case.id},
            )
            await endings.record_control(conn, case.id, "restore", reason, by, "client")
            await uniques.settle(conn, case.id, state=status)
    except BaseException:
        if woken is not None:
            await _pause_again(ctx, woken)
        raise


async def _pause_again(ctx: ClientContext, case: tasks.Case) -> None:
    """The restore wasn't saved: the case is paused as the archive left it."""

    async def pause() -> None:
        found = await _running(ctx, case.code)
        if any(i["id"] == case.process_instance_id for i in found):
            await case_controls.suspend_case(
                ctx.operaton, case.code, case.process_instance_id, found
            )

    try:
        try:
            async with ctx.db.begin() as conn:
                if (await endings.locked(conn, case.code)).archived_at is None:
                    return  # it was saved after all, or by another restore since
                await pause()
        except (SQLAlchemyError, OSError):  # the database is away: the likely reason
            await pause()
    except ApiError:
        _log.exception("archive: couldn't pause a case again after a failed restore")


def moved(
    was: str | None, now_due: str | None, created: str | None, archived: datetime, now: datetime
) -> datetime | None:
    """A due date moved on by the time the case was away: `was` as written down at the archive,
    else what it is now (a timer a migration made since, moved by its own share). None: none set."""
    for due in (was, now_due):
        at = time_or_none(due)
        if at is not None and at - now < DORMANT:
            since = archived if due is was or created is None else max(archived, time_of(created))
            return at + max(now - since, timedelta(0))
    return None


def dated(workflow: Mapping[str, Any]) -> set[str]:
    """The steps due on a date field's date (issue 514), approval steps too: a date in the world,
    which stays where it is."""
    slas = case_controls.task_slas(workflow)
    return {step for step, sla in slas.items() if case_controls.dated(sla)}


async def _moves(
    ctx: ClientContext,
    conn: AsyncConnection,
    case: tasks.Case,
    state: Mapping[str, Any],
    now: datetime,
) -> tuple[dict[str, datetime], dict[str, datetime], list[str], dict[str, datetime]]:
    """Where the restore puts each timer and each task's due date, the timers the worker works out
    again, and those of a real date, with it: they stay where they are."""
    assert (archived := case.archived_at) is not None
    workflow = (await tasks._workflows(conn, [case.release_version]))[case.release_version]
    real = dated(workflow)
    extended = await more_time.owned(more_time.within(ctx, conn), conn, case.id)
    jobs: dict[str, datetime] = {}
    anew: list[str] = []
    fixed: dict[str, datetime] = {}
    for j in await _timers(ctx, case.code):
        if j["id"] in extended:  # issue 720: `_wake` sets those
            continue
        timer = await _definition(ctx, j)
        if str(timer.get("jobConfiguration") or "").startswith("DATE: "):
            # a wait until a date, or a deadline counted from one; as written down, in case an
            # earlier try parked it
            if (at := time_or_none(state["jobs"].get(j["id"]) or j.get("dueDate"))) is not None:
                fixed[j["id"]] = at
            continue
        if str(timer.get("activityId")).removesuffix(
            "_breach"
        ) in real and case_controls.reset_on_recalculate(timer):
            anew.append(j["id"])  # a working-day one: the worker works it out again
            continue
        due = moved(
            state["jobs"].get(j["id"]), j.get("dueDate"), j.get("createTime"), archived, now
        )
        if due is not None:
            jobs[j["id"]] = due
    dues = {
        t["id"]: due
        for t in await _tasks(ctx, case.code)
        if t["taskDefinitionKey"] not in real
        and t["id"] not in extended
        and (due := moved(state["tasks"].get(t["id"]), t.get("due"), t["created"], archived, now))
    }
    return jobs, dues, anew, fixed


async def _wake(
    ctx: ClientContext,
    conn: AsyncConnection,
    case: tasks.Case,
    state: Mapping[str, Any],
    now: datetime,
) -> None:
    """The paused case runs on, each due date later by the time it was away. Its timers move while
    it is still paused, so none fires for that time; a task takes a new date only once awake."""
    engine, main, archived = ctx.operaton, case.process_instance_id, case.archived_at
    assert archived is not None
    instances = await engine.find_instances({"businessKey": case.code})
    if not any(i["id"] == main for i in instances):
        return  # an owner ended it meanwhile
    jobs, dues, anew, fixed = await _moves(ctx, conn, case, state, now)
    held = bool(state["held"])
    if held:  # none of them fires while it is awake, one of a real date neither
        jobs |= fixed
    # on hold before: awake only while its tasks take their dates, with no timer due in between
    parked = {k: max(d, now + PARKED) for k, d in jobs.items()} if held and dues else jobs
    for job, due in parked.items():
        await _set_job(ctx, job, due)
    for job in anew:
        await engine.recalculate_due(job)
    here = more_time.within(ctx, conn)
    await more_time.settle(here, case)
    if held and not dues:
        return
    if held:  # issue 720: those of an agreed date too
        extended = await more_time.owned(here, conn, case.id)
        for j in await _timers(ctx, case.code):
            if j["id"] in extended and time_of(j["dueDate"]) < now + PARKED:
                await _set_job(ctx, j["id"], now + PARKED)
    await case_controls.activate_case(engine, main, instances)
    for task, due in dues.items():
        await engine.set_task_due(task, due)
    await more_time.settle(here, case, timers=not held)  # a suspended task took no due date
    if held:
        await case_controls.suspend_case(engine, case.code, main, await _running(ctx, case.code))
        for job, due in jobs.items():
            await _set_job(ctx, job, due)
        await more_time.settle(here, case)


async def _write_down(ctx: ClientContext, code: str) -> tasks.Case:
    """Where each date the restore moves starts from, saved before the first one moves: a date the
    archive couldn't write down (a timer made or first set since) is read from the engine only
    once, or a restore tried again would move it twice. A transaction of its own, over before the
    restore's begins: one connection at a time."""
    async with ctx.db.begin() as conn:
        case, state = await endings.locked(conn, code), await _state(conn, code)
        if case.archived_at is None or state is None:
            return case
        now = datetime.now(UTC)
        jobs, dues, _, fixed = await _moves(ctx, conn, case, state, now)
        away = max(now - case.archived_at, timedelta(0))
        starts = {
            kind: {**state[kind], **{k: (at - away).isoformat() for k, at in found.items()}}
            for kind, found in (("jobs", jobs), ("tasks", dues))
        }
        starts["jobs"] |= {k: at.isoformat() for k, at in fixed.items()}
        await conn.execute(
            text("update app.cases set archive_state = :s where id = :c").bindparams(
                bindparam("s", type_=JSONB)
            ),
            {"s": {**state, **starts}, "c": case.id},
        )
    return case


async def _state(conn: AsyncConnection, code: str) -> Mapping[str, Any] | None:
    """What an archive wrote down of a case that ran; None for one that had ended."""
    found = await conn.execute(
        text("select archive_state from app.cases where code = :c"), {"c": code}
    )
    return found.scalar_one()


async def _running(ctx: ClientContext, code: str) -> list[Json]:
    return await ctx.operaton.find_instances({"businessKey": code})


async def _definition(ctx: ClientContext, job: Mapping[str, Any]) -> Json:
    """Which step a timer belongs to, and what it counts from."""
    if not job.get("jobDefinitionId"):
        return {}
    return await ctx.operaton.job_definition(job["jobDefinitionId"])


async def _set_job(ctx: ClientContext, job: str, due: datetime) -> None:
    try:
        await ctx.operaton.set_job_due(job, due)
    except NotFound:
        pass  # gone meanwhile: nothing left to move


# --- by itself -----------------------------------------------------------------------------------


async def sweep(ctx: ClientContext, now: datetime | None = None) -> int:
    """Archive the cases of each flow with `after_days` that ended that long ago (the worker's
    pass); counted again from a restore, so a case brought back stays that long. One that fails is
    tried again next pass and the others go on, until `GIVE_UP` fail with none archived between."""
    now = now or datetime.now(UTC)
    done = failed = 0
    async with ctx.db.connect() as conn:
        live = await releases.active_release(conn)
    if live is None:
        return 0
    for flow in live.workflow["flows"]:
        rule = control(live.workflow, flow["key"], "archive")
        days = rule.get("after_days")
        if not days:
            continue
        ended = await _ended(ctx, flow["key"], now - timedelta(days=days), bool(rule.get("when")))
        ripe = [c for c, v in ended.items() if start_rules.holds(rule, live.workflow, v)]
        for code in ripe[:SWEEP]:
            try:
                await archive_case(ctx, code, f"Ended more than {days} days ago", by=None)
                done, failed = done + 1, 0
            except (Conflict, Forbidden, NotFound):
                continue  # reopened, corrected, archived or deleted meanwhile
            except ApiError:
                _log.exception(
                    "archive: couldn't archive %s by itself; tried again next pass", code
                )
                failed += 1
                # shortcut: GIVE_UP old cases that always fail hold up the rest, skip them if seen
                if failed == GIVE_UP:
                    return done
    return done


async def _ended(
    ctx: ClientContext, flow: str, before: datetime, values: bool
) -> dict[str, dict[str, Any]]:
    """The flow's cases that ended (or came back from the archive) before `before`, oldest first,
    with their latest values when a condition reads them."""
    latest = (
        "(select jsonb_object_agg(field, value) from (select distinct on (field) field, value"
        " from app.case_values where case_id = c.id order by field, at desc, id desc) v)"
    )
    async with ctx.db.connect() as conn:
        rows = await conn.execute(
            text(
                f"select c.code, {latest if values else 'null::jsonb'} as latest from app.cases c"
                " join operaton.act_hi_procinst p on p.id_ = c.process_instance_id"
                " where c.flow_key = :f and c.archived_at is null"
                " and p.end_time_ at time zone 'UTC' < :b and not exists ("
                "select 1 from app.case_controls r where r.case_id = c.id"
                " and r.action = 'restore' and r.at >= :b) order by p.end_time_"
            ),
            {"f": flow, "b": before},
        )
        return {r.code: r.latest or {} for r in rows}


# --- the Archive page ----------------------------------------------------------------------------


@dataclass(frozen=True)
class Record:
    """The case's last archiving, or move to Junk (issue 556)."""

    at: datetime
    by_name: str | None
    reason: str | None


async def records(
    conn: AsyncConnection, codes: Collection[str], kind: Literal["archive", "junk"] = "archive"
) -> dict[str, Record]:
    """Who archived each of the archived cases (or moved it to Junk), when and why, by code."""
    at = "c.archived_at" if kind == "archive" else "c.junked_at"
    rows = await conn.execute(
        text(
            f"select distinct on (c.id) c.code, {at} as at, u.name, r.reason from app.cases c"
            " join app.case_controls r on r.case_id = c.id and r.action = :kind"
            " left join app.users u on u.id = r.by_user"
            f" where {at} is not null and c.code = any(:codes)"
            " order by c.id, r.at desc, r.id desc"
        ),
        {"codes": sorted(codes), "kind": kind},
    )
    return {r.code: Record(r.at, r.name, r.reason) for r in rows}


class ArchivedOut(BaseModel):
    model_config = ConfigDict(use_attribute_docstrings=True)

    code: str
    flow: str
    title: str
    status: cases.CaseStatus
    """How it ended; `open`: it still ran, and is paused."""
    archived_at: datetime
    by_name: str | None
    """Null: archived by itself, some days after it ended."""
    reason: str | None
    can_restore: bool
    can_junk: bool
    """The user may move it to Junk (issue 556)."""


async def reach(
    conn: AsyncConnection,
    before: datetime | None,
    allows: Callable[[Mapping[str, Any], Any], bool],
    *,
    junked: bool = False,
) -> dict[str, tuple[Any, Mapping[str, Any]]]:
    """The archived cases (`junked`: those in Junk) that `allows` says are theirs, by code, each
    with the workflow whose rules count. Asked before the list's cap, or cases they may not touch
    could fill it. `before`: only those moved there earlier, for the next page."""
    live = await releases.active_release(conn)
    if live is None:
        return {}
    at = "junked_at" if junked else "archived_at"
    rows = (
        await conn.execute(
            text(
                "select id, code, flow_key, release_version, created_by from app.cases"
                " where archived_at is not null and (junked_at is not null) = :junked"
                f" and deleting_at is null and (cast(:b as timestamptz) is null or {at} < :b)"
            ),
            {"junked": junked, "b": before},
        )
    ).all()
    own = await tasks._workflows(conn, {c.release_version for c in rows})
    ruled = [
        (c, endings.rules_from(live.workflow, own[c.release_version], c.flow_key)) for c in rows
    ]
    return {c.code: (c, rules) for c, rules in ruled if allows(rules, c)}


async def listed(
    ctx: ClientContext, user_id: UUID, before: datetime | None = None
) -> tuple[list[ArchivedOut], bool]:
    """The archived cases in the user's scope, last archived first, of the flows whose cases they
    may archive, restore or move to Junk; and whether there are more than the list's cap. `before`:
    only those archived earlier, for the next page."""
    async with ctx.db.connect() as conn:
        who = await actor(conn, user_id)
        theirs = await reach(
            conn,
            before,
            lambda rules, c: any(
                named(control(rules, c.flow_key, k), who, c.created_by) for k in SAID
            ),
        )
    if not theirs:
        return [], False
    rows, more = await cases.list_cases(ctx, user_id, archived=True, among=theirs)
    out = []
    async with ctx.db.connect() as conn:
        found = await records(conn, [r.code for r in rows])
        whens = {
            case.id: when
            for case, rules in (theirs[r.code] for r in rows)
            if (when := control(rules, case.flow_key, "restore").get("when"))
        }
        latest = (
            await cases._latest_values(conn, whens, scope._reads(list(whens.values())))
            if whens
            else {}
        )
        for r in rows:
            (case, rules), record = theirs[r.code], found.get(r.code)
            if record is None:  # restored meanwhile
                continue
            values = latest.get(case.id, {})
            out.append(
                ArchivedOut(
                    code=r.code,
                    flow=r.flow,
                    title=r.title,
                    status=r.status,
                    archived_at=record.at,
                    by_name=record.by_name,
                    reason=record.reason,
                    can_restore=may(rules, r.flow, "restore", who, case.created_by, values),
                    can_junk=may(rules, r.flow, "junk", who, case.created_by, values),
                )
            )
    return out, more


routes = client_router()


@routes.get(
    "/archive",
    responses={
        200: {
            "headers": {
                "X-Truncated": {
                    "description": "`true`: there are older ones; ask again with `before`."
                }
            }
        }
    },
)
async def get_archive(
    ctx: ClientCtx, uid: UserId, response: Response, before: AwareDatetime | None = None
) -> list[ArchivedOut]:
    """The archived cases the user may see, last archived first, with who archived each, when and
    why, at most 500: `before` (the last one's `archived_at`) gives the next ones. Empty for someone
    no flow lets archive or restore."""
    found, more = await listed(ctx, uid, before)
    if more:
        response.headers["X-Truncated"] = "true"
    return found


@routes.post("/cases/{code}/archive")
async def post_archive(code: str, body: ArchiveIn, ctx: ClientCtx, uid: UserId) -> ArchiveOut:
    """Take the case out of every list, queue, search and open count, with a reason; nothing of it
    is deleted. 403 unless the live release's `controls.archive` admits the user, 409 for a case
    that still runs when the flow archives ended cases only."""
    return await archive(ctx, uid, code, body)


@routes.post("/cases/{code}/restore")
async def post_restore(code: str, body: RestoreIn, ctx: ClientCtx, uid: UserId) -> ArchiveOut:
    """Bring an archived case back as it was, its deadlines later by the time it was away. 403
    unless the live release's `controls.restore` admits the user, 422 when another case took one
    of its unique values meanwhile."""
    return await restore(ctx, uid, code, body)
