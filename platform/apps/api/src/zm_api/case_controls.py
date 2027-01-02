"""Withdraw, hold and resume a case (issue 220), as the flow's `controls` allow.

Withdraw correlates the flow's withdraw message (`zm_withdraw__<process key>`) to the case's main
instance: its interrupting event subprocess cancels every running stage and ends the case with
`case_status = withdrawn`. The engine answers 400 when nothing waits for the message (the case has
ended): that is 409 here.

Hold suspends every running instance of the case (the main one and each stage, sub-flow and
lane: they share the case's business key; a case another step opened has its own, and isn't held
with it) and sets `case_on_hold` on the main one, which the case list reads from history. A
suspended task can't be completed and its timers don't fire. Resume activates them again.

Unless the flow's `controls.hold.clock` is `keep_running`, a hold stops the case's clock too (issue
521): the resume moves each open deadline by the time held. The timers go first, while they are
still suspended (`move_timers`), so none that fell due meanwhile fires; the engine refuses to
change a suspended task, so the tasks' due dates follow right after (`_move_tasks`). The resume is
recorded last: until then the case reads as paused, and the worker sends nothing for it
(`zm_worker.working_days`). The dates it moves are kept in the hold's row before the first one
moves, so a resume that failed, or ran twice, never moves one twice. A working-day deadline is made
dormant again instead: the worker sets it, less the time held. A date read from a field stays.

`hold_case` is the hold without the permission check, for a system step (`by` None). A worker step
is an external task of the case's own instance: complete it first, then hold, since a suspended
instance refuses the task's complete.

Like `corrections`: the engine first, then one short write recording who did it and why for the
case's activity; a hold that fails part-way activates what it suspended.
"""

import json
import logging
from collections import Counter
from collections.abc import AsyncIterator, Collection, Mapping
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import BaseModel, StringConstraints
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from zm_api import approvals, cases, pauses, tasks
from zm_api.context import ClientContext
from zm_api.errors import ApiError, Conflict, FieldError, Forbidden, NotFound, UnprocessableContent
from zm_api.operaton import OperatonClient, time_of
from zm_compiler import process_key, withdraw_message
from zm_compiler.compile import DORMANT
from zm_schema import approvals as policy
from zm_schema.blocks import stage_steps, tasks_in
from zm_schema.semantics import duration_seconds

Engine = OperatonClient
"""The client project's engine, or the sandbox's."""

_log = logging.getLogger(__name__)

Control = Literal["withdraw", "hold", "close"]
ON_HOLD = "case_on_hold"
"""The main instance's variable while the case is held."""
HELD = "The case is on hold"


Reason = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)]
"""Bounded: it goes to the engine as a String variable (a varchar(4000) column)."""


class WithdrawIn(BaseModel):
    reason: Reason | None = None
    """Shown in the case's activity; required when the flow's `withdraw.reason_required`."""


class HoldIn(BaseModel):
    reason: Reason | None = None


class ControlOut(BaseModel):
    code: str
    status: Literal["withdrawn", "on_hold", "open"]


# --- who may (pure) ------------------------------------------------------------------------------


def control_of(workflow: Mapping[str, Any], flow_key: str, kind: Control) -> dict[str, Any] | None:
    flow = tasks._flow(workflow, flow_key) or {}
    return (flow.get("controls") or {}).get(kind)


def hold_clock(workflow: Mapping[str, Any], flow_key: str) -> str:
    """What a hold does to the flow's deadlines (issue 521); not set: `pause`."""
    return (control_of(workflow, flow_key, "hold") or {}).get("clock", "pause")


def may(
    workflow: Mapping[str, Any],
    flow_key: str,
    kind: Control,
    *,
    user_id: UUID,
    initiator: UUID | None,
    memberships: Mapping[str, int],
    roles: frozenset[str] | set[str],
) -> bool:
    """True if some entry of the flow's `controls.<kind>.who` admits the user: the initiator, a
    role's holder, or a member of the department at the entry's level or above; or a role they
    hold may do it (its `may`, #510). No control: no."""
    control = control_of(workflow, flow_key, kind)
    if control is None:
        return False
    org_roles = workflow.get("org", {}).get("roles") or []
    if any(r["key"] in roles and kind in r.get("may", []) for r in org_roles):
        return True
    for e in control["who"]:
        if e.get("initiator"):
            if initiator == user_id:
                return True
        elif "role" in e:
            if e["role"] in roles:
                return True
        elif memberships.get(e["department"], 0) >= e["level"]:
            return True
    return False


# --- the case ------------------------------------------------------------------------------------


async def _load(
    ctx: ClientContext, user_id: UUID, code: str, kind: Control
) -> tuple[tasks.Case, dict[str, Any]]:
    """The case and its release's workflow: 404 outside the user's scope (before any 403), 403
    unless the flow's control admits them."""
    async with ctx.db.connect() as conn:
        case = (await tasks._cases_by_code(conn, [code])).get(code)
        if case is None:
            raise NotFound("No such case")
        me = await tasks.person(conn, user_id)
    if not await cases.visible(ctx, user_id, case, me.levels):
        raise NotFound("No such case")
    async with ctx.db.connect() as conn:
        workflow = (
            await conn.execute(
                text("select workflow from app.releases where version = :v"),
                {"v": case.release_version},
            )
        ).scalar_one()
        initiator = (
            await conn.execute(
                text("select created_by from app.cases where id = :c"), {"c": case.id}
            )
        ).scalar_one()
    if not may(
        workflow,
        case.flow,
        kind,
        user_id=user_id,
        initiator=initiator,
        memberships=me.levels,
        roles=me.roles,
    ):
        verb = "withdraw" if kind == "withdraw" else "hold or resume"
        raise Forbidden(f"You can't {verb} this case")
    return case, workflow


async def _record(
    conn: AsyncConnection,
    case: tasks.Case,
    action: str,
    reason: str | None,
    user_id: UUID | None,
    clock: str | None = None,
    owner: bool = False,
    since: datetime | None = None,
) -> None:
    # when it is written, not when the transaction began: that may have waited for the case's lock
    await conn.execute(
        text(
            "insert into app.case_controls (case_id, action, reason, by_user, clock, by_kind, at)"
            " values (:c, :a, :r, :u, :k, :b, coalesce(:s, clock_timestamp()))"
        ),
        {
            "c": case.id,
            "a": action,
            "r": reason,
            "u": user_id,
            "k": clock,
            "b": "owner" if owner else "client",
            "s": since,
        },
    )


async def _running(ctx: ClientContext, case: tasks.Case) -> list[dict[str, Any]]:
    """The case's running instances, its main one first; 409 when it has ended."""
    found = await ctx.operaton.find_instances({"businessKey": case.code})
    if not any(i["id"] == case.process_instance_id for i in found):
        raise Conflict("The case has already ended")
    return sorted(found, key=lambda i: i["id"] != case.process_instance_id)


async def _not_closing(ctx: ClientContext, case: tasks.Case) -> None:
    """Issue 247: 409 while the case runs its finished stages' cleanup. A withdraw would cancel
    that cleanup, and a held cleanup would have nothing to resume it from. A running case a person
    closed (#526) reads `closed`."""
    if await cases.status_of(ctx, case) != "open":
        raise Conflict("The case is closing: its cleanup is running")


async def _set_suspended(
    ctx: ClientContext, instances: list[dict[str, Any]], suspended: bool
) -> None:
    await set_suspended(ctx.operaton, instances, suspended)


# --- the engine side, shared with the sandbox (issue 405): no database, no permission check -------


async def set_suspended(engine: Engine, instances: list[dict[str, Any]], suspended: bool) -> None:
    """Suspend (or activate) each instance; one failing puts the others back."""
    done: list[str] = []
    try:
        for i in instances:
            if bool(i.get("suspended")) != suspended:
                await engine.suspend(i["id"], suspended)
                done.append(i["id"])
    except BaseException:
        for instance_id in reversed(done):
            try:
                await engine.suspend(instance_id, not suspended)
            except ApiError:
                _log.exception("case control: couldn't put %s back", instance_id)
        raise


async def suspend_case(
    engine: Engine, business_key: str, main_id: str, instances: list[dict[str, Any]]
) -> None:
    """Hold: the flag on the main instance, then every running instance of the case suspended
    (main, stages, lanes), listed again for a stage that started meanwhile; a failure puts all
    of it back."""
    await engine.set_variables(main_id, {ON_HOLD: True})
    held: list[dict[str, Any]] = []
    try:
        batch = instances
        for _ in range(RELIST):  # until a fresh listing finds nothing still active
            active = [i for i in batch if not i.get("suspended")]
            if not active:
                break
            await set_suspended(engine, active, True)
            held += active
            batch = await engine.find_instances({"businessKey": business_key})
    except BaseException:
        await set_suspended(engine, [{**i, "suspended": True} for i in held], False)
        await engine.set_variables(main_id, {ON_HOLD: False})
        raise


async def activate_case(engine: Engine, main_id: str, instances: list[dict[str, Any]]) -> None:
    """Resume: the flag goes first (as hold sets it first), and comes back if activating fails."""
    await engine.set_variables(main_id, {ON_HOLD: False})
    try:
        await set_suspended(engine, instances, False)
    except BaseException:
        await engine.set_variables(main_id, {ON_HOLD: True})
        raise


def reset_on_recalculate(definition: Mapping[str, Any]) -> bool:
    """Whether a timer's job definition works its date out anew: from a date field (`DATE: ...`),
    or dormant until the worker sets it. Any other counts a duration from when it was made
    (`DURATION: P2D`), which would put a moved one back."""
    says = str(definition.get("jobConfiguration") or "")
    return says.startswith(("DATE: ", f"DURATION: {DORMANT}"))


async def move_timers(
    engine: Engine,
    instances: list[dict[str, Any]],
    held: timedelta,
    dues: Mapping[str, str] | None = None,
    but: Collection[str] = (),
) -> None:
    """Moves the suspended instances' timers by `held`, so none fires for the time on hold; `dues`
    names the ones to move, with their due dates before the first try (None: all, as they are),
    `but` the ones an agreed date sets (`more_time.owned`)."""
    for job, definition in await _timers(engine, instances):
        if job["id"] in but:
            continue
        if reset_on_recalculate(definition):
            await engine.recalculate_due(job["id"])
        elif dues is None or job["id"] in dues:
            was = job["dueDate"] if dues is None else dues[job["id"]]
            await engine.set_job_due(job["id"], time_of(was) + held)


async def _timers(
    engine: Engine, instances: list[dict[str, Any]]
) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    """The instances' timer jobs, each with its job definition."""
    ids = ",".join(i["id"] for i in instances)
    found = await engine.all_jobs({"processInstanceIds": ids, "timers": "true"})
    known = {d: await engine.job_definition(d) for d in {j["jobDefinitionId"] for j in found}}
    return [(j, known[j["jobDefinitionId"]]) for j in found if j.get("dueDate")]


def withdraw_values(reason: str | None, by: str) -> dict[str, Any]:
    """What the withdraw message carries: the case is no longer on hold."""
    return {"withdraw_reason": reason, "withdrawn_by": by, ON_HOLD: False}


# --- the clock (issue 521) ------------------------------------------------------------------------


async def _paused(conn: AsyncConnection, case: tasks.Case) -> pauses.Hold | None:
    """The hold the case is under; None when it isn't held, or its hold lets the clock run."""
    return (await pauses.holds(conn, [case.id])).get(case.code)


def _kept(hold: pauses.Hold) -> dict[str, str]:
    """The dates `_write_down` saved; 409 without them: the case was held anew since."""
    if hold.dues is None:
        raise Conflict("The case has changed meanwhile: try again")
    return hold.dues


async def _workflow(conn: AsyncConnection, case: tasks.Case) -> dict[str, Any]:
    found = await conn.execute(
        text("select workflow from app.releases where version = :v"),
        {"v": case.release_version},
    )
    return found.scalar_one()


def task_slas(workflow: Mapping[str, Any]) -> dict[str, Mapping[str, Any]]:
    """Step id -> its SLA, approval steps too."""
    out: dict[str, Mapping[str, Any]] = {}
    for flow in tasks.flat_flows(workflow):
        for stage in flow["stages"]:
            for t in tasks_in(stage_steps(stage)):
                out[t["id"]] = policy.task_sla(workflow, t)
                for i, step in enumerate(approvals.step_ids(t)):
                    out[step] = policy.task_sla(workflow, t, i)
    return out


def dated(sla: Mapping[str, Any]) -> bool:
    """Due on a date field: a real date, which a hold doesn't move."""
    return isinstance(sla.get("due"), Mapping)


async def _write_down(ctx: ClientContext, case: tasks.Case) -> None:
    """The due dates of a held case the resume moves (the calendar ones': timers and tasks), as they
    were when it was held, saved in the hold's row before anything moves. A transaction of its own,
    over before the resume's begins: one connection at a time, as `archives._write_down`."""
    async with _alone(ctx, case.code) as conn:
        hold = await _paused(conn, case)
        if hold is None or hold.dues is not None:
            return
        instances = await _running(ctx, case)
        if not instances[0].get("suspended"):
            return
        slas = task_slas(await _workflow(conn, case))
        now = {
            job["id"]: job["dueDate"]
            for job, definition in await _timers(ctx.operaton, instances)
            if not reset_on_recalculate(definition)
        } | {
            t["id"]: t["due"]
            for t in await _tasks(ctx, case)
            if t.get("due") and not dated(slas.get(t["taskDefinitionKey"], {}))
        }
        # an archive meanwhile moved them on already (issue 555)
        dues = {k: (time_of(due) - hold.moved).isoformat() for k, due in now.items()}
        await conn.execute(
            text("update app.case_controls set dues = cast(:d as jsonb) where id = :i"),
            {"d": json.dumps(dues), "i": hold.id},
        )


async def _tasks(ctx: ClientContext, case: tasks.Case) -> list[dict[str, Any]]:
    return await ctx.operaton.all_tasks({"processInstanceBusinessKey": case.code})


async def _move_tasks(
    ctx: ClientContext,
    conn: AsyncConnection,
    case: tasks.Case,
    hold: pauses.Hold,
    but: Collection[str],
) -> None:
    """The active tasks' due dates, `but` those of an agreed date; a working-day one is dormant
    until the worker's next pass."""
    dues = _kept(hold)
    slas = task_slas(await _workflow(conn, case))
    dormant = datetime.now(UTC) + timedelta(seconds=duration_seconds(DORMANT))
    for t in await _tasks(ctx, case):
        if t["id"] not in dues or t["id"] in but:
            continue
        working = slas.get(t["taskDefinitionKey"], {}).get("count") == "working"
        try:
            await ctx.operaton.set_task_due(
                t["id"], dormant if working else time_of(dues[t["id"]]) + hold.held
            )
        except NotFound:  # done meanwhile
            continue


# --- the actions ---------------------------------------------------------------------------------

RELIST = 5
"""Hold lists the case's instances again after suspending, for a stage that started meanwhile."""


@asynccontextmanager
async def _alone(ctx: ClientContext, code: str) -> AsyncIterator[AsyncConnection]:
    """The case's lock (`endings.locked`) around a control, so that none overlaps an archive; 409
    on an archived case (issue 555)."""
    from zm_api import endings  # it reads this module

    async with ctx.db.begin() as conn:
        tasks.refuse_archived(await endings.locked(conn, code))
        yield conn


async def withdraw(ctx: ClientContext, user_id: UUID, code: str, body: WithdrawIn) -> ControlOut:
    """End the case as withdrawn: every open task goes. 422 at `reason` when the flow needs one,
    409 when the case has ended. A held case is activated first (a suspended instance takes no
    message) and held again if the withdraw doesn't go through."""
    case, workflow = await _load(ctx, user_id, code, "withdraw")
    control = control_of(workflow, case.flow, "withdraw") or {}
    if control.get("reason_required") and not body.reason:
        raise UnprocessableContent(
            "Say why the case is withdrawn",
            errors=[FieldError(path="/reason", message="A reason is required")],
        )
    await _write_down(ctx, case)
    async with _alone(ctx, code) as conn:
        return await _withdraw(ctx, conn, user_id, case, body)


async def _withdraw(
    ctx: ClientContext, conn: AsyncConnection, user_id: UUID, case: tasks.Case, body: WithdrawIn
) -> ControlOut:
    instances = await _running(ctx, case)
    await _not_closing(ctx, case)
    held = bool(instances[0].get("suspended"))
    if held and (hold := await _paused(conn, case)) is not None:  # no breach closes the case first
        await move_timers(ctx.operaton, instances, hold.held, _kept(hold))
    await _set_suspended(ctx, instances, False)
    values = withdraw_values(body.reason, str(user_id))
    message = withdraw_message(process_key(ctx.client.slug, case.flow))
    ok = False
    try:
        ok = await ctx.operaton.correlate(message, case.process_instance_id, values)
    finally:
        if not ok and held:  # back on hold, as it was
            await _set_suspended(ctx, [{**i, "suspended": False} for i in instances], True)
    if not ok:
        raise Conflict("The case has already ended")
    await _record(conn, case, "withdraw", body.reason, user_id)
    return ControlOut(code=case.code, status="withdrawn")


async def _recorded(conn: AsyncConnection, case: tasks.Case) -> bool:
    """The case's hold is written down; not so when the process died right after suspending it. A
    held case that changed flow is still on hold (`dropped`)."""
    last = await conn.execute(
        text(
            "select action from app.case_controls where case_id = :c"
            " and action in ('hold', 'resume', 'withdraw', 'close')"
            " order by at desc, id desc limit 1"
        ),
        {"c": case.id},
    )
    return last.scalar_one_or_none() == "hold"


async def _stopped_at(conn: AsyncConnection, case: tasks.Case) -> datetime | None:
    """When a hold that was never written down stopped the case, as the engine remembers it:
    `suspend_case` sets the flag first, and so does each retry. None when that hold was undone.
    Never before the last resume, which the database's clock dated: the hold came after it."""
    first = await conn.execute(
        text(
            "with d as (select long_, time_ from operaton.act_hi_detail"
            " where proc_inst_id_ = :i and name_ = :n)"
            " select case when min(time_) is not null then greatest(min(time_) at time zone 'UTC',"
            " (select max(at) + interval '1 microsecond' from app.case_controls"
            " where case_id = :c and action = 'resume')) end from d where long_ = 1"
            " and time_ > coalesce((select max(time_) from d where long_ = 0), '-infinity')"
        ),
        {"i": case.process_instance_id, "n": ON_HOLD, "c": case.id},
    )
    return first.scalar_one()


async def hold_case(
    ctx: ClientContext,
    case: tasks.Case,
    reason: str | None,
    by: UUID | None,
    *,
    owner: bool = False,
) -> ControlOut:
    """Pause the case, without a permission check (`by` None: the system). 409 when it is already
    on hold or has ended. A hold cut short before it was recorded is finished. `owner`: the whole
    client is paused (issue 732), so a case in its cleanup is held too, the clock always stops, and
    a hold that lets its clock run gets this one on top."""
    held = False
    try:
        async with _alone(ctx, case.code) as conn:
            instances = await _running(ctx, case)
            if not owner:
                await _not_closing(ctx, case)
            recorded = await _recorded(conn, case)
            on_hold = bool(instances[0].get("suspended")) and recorded
            stopped = await _paused(conn, case)
            if on_hold and not (owner and stopped is None):
                raise Conflict("The case is already on hold")
            if not on_hold and stopped is not None and stopped.dues is not None:
                # its resume was cut short: a new hold would lose the dates that one kept
                raise Conflict("The case is being resumed: try again in a minute")
            if recorded and not on_hold:  # it runs: see `resume_case`
                await _record(conn, case, "resume", None, None, owner=owner)
            clock = "pause" if owner else hold_clock(await _workflow(conn, case), case.flow)
            cut = not recorded and any(i.get("suspended") for i in instances)
            since = await _stopped_at(conn, case) if cut else None  # before the flag is set again
            if not on_hold:
                await suspend_case(ctx.operaton, case.code, case.process_instance_id, instances)
                held = not cut  # that one stood still already: the next try finishes it
            await _record(conn, case, "hold", reason, by, clock, owner, since)
    except BaseException:  # nothing would say since when it is held
        if held:
            found = [{**i, "suspended": True} for i in await _running(ctx, case)]
            await activate_case(ctx.operaton, case.process_instance_id, found)
        raise
    return ControlOut(code=case.code, status="on_hold")


async def hold(ctx: ClientContext, user_id: UUID, code: str, body: HoldIn) -> ControlOut:
    """Hold the case: its tasks can't be done and its timers wait."""
    case, _ = await _load(ctx, user_id, code, "hold")
    return await hold_case(ctx, case, body.reason, user_id)


async def resume(ctx: ClientContext, user_id: UUID, code: str, body: HoldIn) -> ControlOut:
    """Go on with a held case. 409 when it isn't on hold."""
    case, _ = await _load(ctx, user_id, code, "hold")
    return await resume_case(ctx, case, body.reason, user_id)


async def resume_case(
    ctx: ClientContext,
    case: tasks.Case,
    reason: str | None,
    by: UUID | None,
    *,
    owner: bool = False,
) -> ControlOut:
    """Go on with a held case, without a permission check. 409 when it isn't on hold or has
    ended. Deadlines first, unless the hold let the clock run; see the module. Whatever fails puts
    the case back on hold, to be resumed again."""
    from zm_api import handovers, more_time, reassign  # they read this module

    await _write_down(ctx, case)
    # nobody hands a step on while its due date is written (issue 858); the order is `more_time`'s
    async with (
        reassign.moving(ctx, case.id) as held,
        _alone(handovers.on(ctx, held), case.code) as conn,
    ):
        here = more_time.within(ctx, conn)
        extended = await more_time.owned(here, conn, case.id)
        instances = await _running(ctx, case)
        hold = await _paused(conn, case)
        began = hold is not None and hold.dues is not None  # maybe a resume that was cut short
        if not instances[0].get("suspended") and not began:
            if not await _recorded(conn, case):
                raise Conflict("The case isn't on hold")
            # it runs, unrecorded: its hold was undone just as it was saved, or it let the clock run
            # and the process died on its resume (issue 732). No date has to move
            hold = None
        if hold is not None:
            await move_timers(ctx.operaton, instances, hold.held, _kept(hold), extended)
            await more_time.settle(here, case)  # issue 720: before any of them may fire
        await activate_case(ctx.operaton, case.process_instance_id, instances)
        try:
            if hold is not None:
                await _move_tasks(ctx, conn, case, hold, extended)
            await more_time.settle(here, case)  # the due dates: a suspended task takes none
            await _record(conn, case, "resume", reason, by, owner=owner)
        except BaseException:
            active = [{**i, "suspended": False} for i in instances]
            await suspend_case(ctx.operaton, case.code, case.process_instance_id, active)
            raise
    return ControlOut(code=case.code, status="open")


async def finish_resumes(ctx: ClientContext) -> Counter[str]:
    """The worker's pass: finishes each resume whose process died part-way (its hold's dates are
    kept and the flag is off, yet no resume is recorded). Counts `resumed`."""
    async with ctx.db.connect() as conn:
        codes = (
            await conn.execute(
                text(
                    "select c.code from app.case_controls h join app.cases c on c.id = h.case_id"
                    " where h.dues is not null and c.archived_at is null"
                    " and not exists (select from app.case_controls r"
                    " where r.case_id = h.case_id and (r.at, r.id) > (h.at, h.id)"
                    " and r.action in ('hold', 'resume', 'withdraw', 'close', 'change_flow'))"
                )
            )
        ).all()
        found = await tasks._cases_by_code(conn, [c for (c,) in codes]) if codes else {}
    done: Counter[str] = Counter()
    for case in found.values():
        try:
            if await ctx.operaton.variable(case.process_instance_id, ON_HOLD) is False:
                await resume_case(ctx, case, None, None)
                done["resumed"] += 1
        except (Conflict, NotFound):  # it ended, or the resume was still running and is done
            continue
        except Exception:  # one case's trouble isn't the others': the next pass tries again
            _log.exception("resume of %s not finished", case.code)
    return done
