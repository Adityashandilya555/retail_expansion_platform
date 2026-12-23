"""Withdraw, hold and resume a case (issue 220), as the flow's `controls` allow.

Withdraw correlates the flow's withdraw message (`zm_withdraw__<process key>`) to the case's main
instance: its interrupting event subprocess cancels every running stage and ends the case with
`case_status = withdrawn`. The engine answers 400 when nothing waits for the message (the case has
ended): that is 409 here.

Hold suspends every running instance of the case (the main one and each stage, sub-flow and
lane: they share the case's business key; a case another step opened has its own, and isn't held
with it) and sets `case_on_hold` on the main one, which the case list reads from history. A
suspended task can't be completed and its timers don't fire; their due dates don't move, so an
SLA that fell due while held fires on resume. Resume activates them again.

`hold_case` is the hold without the permission check, for a system step (`by` None). A worker step
is an external task of the case's own instance: complete it first, then hold, since a suspended
instance refuses the task's complete.

Like `corrections`: the engine first, then one short write recording who did it and why for the
case's activity; a hold that fails part-way activates what it suspended.
"""

import logging
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import BaseModel, StringConstraints
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from zm_api import cases, tasks
from zm_api.context import ClientContext
from zm_api.errors import ApiError, Conflict, FieldError, Forbidden, NotFound, UnprocessableContent
from zm_api.operaton import OperatonClient
from zm_compiler import process_key, withdraw_message
from zm_compiler.compile import DORMANT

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
    conn: AsyncConnection, case: tasks.Case, action: str, reason: str | None, user_id: UUID | None
) -> None:
    await conn.execute(
        text(
            "insert into app.case_controls (case_id, action, reason, by_user)"
            " values (:c, :a, :r, :u)"
        ),
        {"c": case.id, "a": action, "r": reason, "u": user_id},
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


def withdraw_values(reason: str | None, by: str) -> dict[str, Any]:
    """What the withdraw message carries: the case is no longer on hold."""
    return {"withdraw_reason": reason, "withdrawn_by": by, ON_HOLD: False}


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
    async with _alone(ctx, code) as conn:
        return await _withdraw(ctx, conn, user_id, case, body)


async def _withdraw(
    ctx: ClientContext, conn: AsyncConnection, user_id: UUID, case: tasks.Case, body: WithdrawIn
) -> ControlOut:
    instances = await _running(ctx, case)
    await _not_closing(ctx, case)
    held = bool(instances[0].get("suspended"))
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


async def hold_case(
    ctx: ClientContext, case: tasks.Case, reason: str | None, by: UUID | None
) -> ControlOut:
    """Pause the case, without a permission check (`by` None: the system). 409 when it is already
    on hold or has ended."""
    async with _alone(ctx, case.code) as conn:
        instances = await _running(ctx, case)
        await _not_closing(ctx, case)
        if instances[0].get("suspended"):
            raise Conflict("The case is already on hold")
        await suspend_case(ctx.operaton, case.code, case.process_instance_id, instances)
        await _record(conn, case, "hold", reason, by)
    return ControlOut(code=case.code, status="on_hold")


async def hold(ctx: ClientContext, user_id: UUID, code: str, body: HoldIn) -> ControlOut:
    """Pause the case: its tasks can't be done and its timers wait."""
    case, _ = await _load(ctx, user_id, code, "hold")
    return await hold_case(ctx, case, body.reason, user_id)


async def resume(ctx: ClientContext, user_id: UUID, code: str, body: HoldIn) -> ControlOut:
    """Go on with a held case. 409 when it isn't on hold."""
    case, _ = await _load(ctx, user_id, code, "hold")
    return await resume_case(ctx, case, body.reason, user_id)


async def resume_case(
    ctx: ClientContext, case: tasks.Case, reason: str | None, by: UUID | None
) -> ControlOut:
    """Go on with a held case, without a permission check. 409 when it isn't on hold or has
    ended. The flag goes first (as hold sets it first), and comes back if activating fails."""
    async with _alone(ctx, case.code) as conn:
        instances = await _running(ctx, case)
        if not instances[0].get("suspended"):
            raise Conflict("The case isn't on hold")
        await activate_case(ctx.operaton, case.process_instance_id, instances)
        await _record(conn, case, "resume", reason, by)
    return ControlOut(code=case.code, status="open")
