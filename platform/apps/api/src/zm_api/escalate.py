"""Escalate an open step by hand (issue 248): raise it to the level above, a department level or a
role's holders, with a reason, without stopping or sending back the work.

The flow's `escalate_to` lists the targets it allows; such a flow's stage processes carry a
non-interrupting message event subprocess (`zm_escalate`, see the compiler). The API correlates
that message to the stage's instance (the step's own process instance) with the target's candidate
groups, the new task's name ("Escalation: <step> on <case>"), the reason and the escalation's id;
the engine opens the escalation task in the same transaction, and the original step stays open
with its assignee. The target answers by submitting the task with a note (its comment), and may
reassign it like any step (issue 232's rules). Each escalation is recorded in
`app.case_escalations` for the case's activity, with who raised it.

That is `escalate_action` unset (`note`). `add` and `reassign` (issue 506) open nothing: they change
who may do the step itself, as an SLA's escalation of the same name does, and are told and kept as
an `escalated` event with who raised it (`_hand_on`).

The message start's subscription exists only while the stage runs, so a step of a stage that has
ended, of a cleanup process (issue 247) or of a release before `escalate_to` gets 409. A held case
(issue 220) is refused before the engine is asked: a suspended instance takes no message.
"""

import logging
import re
from collections.abc import Iterable, Mapping
from datetime import datetime
from typing import Annotated, Any, Literal
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncConnection

from zm_api import handovers, notifications, reassign, tasks
from zm_api.context import ClientContext, ClientCtx, UserId, client_router
from zm_api.errors import Conflict, FieldError, Forbidden, NotFound, UnprocessableContent
from zm_compiler import ESCALATE_MESSAGE, ESCALATION_TASK
from zm_schema import role_group
from zm_schema.groups import REGION_SEP, level_groups

routes = client_router()
_log = logging.getLogger(__name__)

LEVEL_GROUP = re.compile(r"^(?P<department>.+)__L(?P<level>[0-9]+)$")
NOT_THEIRS = "Only who holds this step, or may reassign it, can escalate it"
NAME_MAX = 250
"""Operaton keeps a task's name in a varchar(255)."""

Reason = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)]


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", use_attribute_docstrings=True)


class LevelTarget(_Model):
    department: str
    level: Annotated[int, Field(ge=1)]


class RoleTarget(_Model):
    role: str


Target = Literal["next_level"] | LevelTarget | RoleTarget


class EscalateIn(_Model):
    target: Target
    """One of the flow's `escalate_to` entries: `next_level`, a department level, or a role."""
    reason: Reason
    """Why: the target sees it on the escalation task, and the case's activity shows it."""


Action = Literal["note", "add", "reassign"]


class TargetOut(_Model):
    target: Target
    label: str
    """What the person picks from, e.g. "Next level up (Legal L2)", "Legal L3", "CFO"."""
    action: Action
    """What escalating does to the step (issue 506): `note`, nothing, and the target answers with a
    note; `add`, the target may do it too; `reassign`, only the target may."""


class EscalateOut(_Model):
    id: UUID
    task_id: str | None
    """The escalation task the target got; null if the engine didn't list it yet. The step itself
    when they may do it (`add`, `reassign`)."""
    target_label: str
    action: Action


class EscalationOut(_Model):
    """An escalation task's context: the step it was raised on, by whom and why."""

    id: UUID
    case_code: str
    step: str
    """The escalated step's name."""
    target_label: str
    reason: str
    by_name: str | None
    at: datetime


# --- targets (pure) -----------------------------------------------------------------------------


def allowed(workflow: Mapping[str, Any], flow_key: str) -> list[Any]:
    """The flow's `escalate_to`, or [] when its steps can't be escalated by hand."""
    flow = next((f for f in workflow.get("flows", []) if f["key"] == flow_key), {})
    return list(flow.get("escalate_to") or [])


def action_of(workflow: Mapping[str, Any], flow_key: str) -> Action:
    """What escalating a step of the flow by hand does to it."""
    flow = next((f for f in workflow.get("flows", []) if f["key"] == flow_key), {})
    return flow.get("escalate_action") or "note"


def as_json(target: Target) -> Any:
    return target if isinstance(target, str) else target.model_dump()


def level_label(workflow: Mapping[str, Any], department: str, level: int) -> str:
    names = {d["key"]: d["name"] for d in workflow["org"]["departments"]}
    return f"{names.get(department, department)} L{level}"


def role_label(workflow: Mapping[str, Any], role: str) -> str:
    return next((r["name"] for r in workflow["org"].get("roles", []) if r["key"] == role), role)


def group_label(workflow: Mapping[str, Any], group: str) -> str:
    """A candidate group in words (#423): "Audit · L1", "Audit · L1 · West", "Role: Store
    manager"; any other group as it is."""
    if group.startswith("role__"):
        return f"Role: {role_label(workflow, group.removeprefix('role__'))}"
    base, sep, region = group.partition(REGION_SEP)
    if not (m := LEVEL_GROUP.fullmatch(base)):
        return group
    names = {d["key"]: d["name"] for d in workflow["org"]["departments"]}
    words = f"{names.get(m['department'], m['department'])} · L{m['level']}"
    regions = {r["key"]: r["name"] for r in workflow["org"].get("regions", [])}
    return f"{words} · {regions.get(region, region)}" if sep else words


def next_level(
    workflow: Mapping[str, Any], groups: Iterable[str], fallback: tuple[str, int] | None
) -> tuple[str, int] | None:
    """The level above the step's: the lowest level among its candidate groups (its performer's,
    as `or_above` adds the higher ones), else `fallback` (the stage's department at its holder's
    level); None when there is no level above."""
    found = [(m["department"], int(m["level"])) for g in groups if (m := LEVEL_GROUP.fullmatch(g))]
    at = min(found, key=lambda x: x[1]) if found else fallback
    if at is None:
        return None
    department, level = at
    above = [n for n in sorted(tasks._org_levels(workflow).get(department, [])) if n > level]
    return (department, above[0]) if above else None


def resolve(
    workflow: Mapping[str, Any], target: Any, up: tuple[str, int] | None
) -> tuple[list[str], str]:
    """(candidate groups, label) of a target: a level and the levels above it, or a role."""
    levels = tasks._org_levels(workflow)
    if target == "next_level":
        if up is None:
            raise UnprocessableContent(
                "This step has no level above it to escalate to",
                errors=[FieldError(path="/target", message="No level above")],
            )
        department, level = up
    elif "role" in target:
        return [role_group(target["role"])], role_label(workflow, target["role"])
    else:
        department, level = target["department"], target["level"]
    return level_groups(levels, department, level, True), level_label(workflow, department, level)


# --- the step -----------------------------------------------------------------------------------


async def _step(
    ctx: ClientContext, user_id: UUID, task_id: str
) -> tuple[tasks.TaskView, list[Any]]:
    """The step as the user sees it (404 if they can't) and its flow's targets (403: none)."""
    view = await tasks.open_task(ctx, user_id, task_id)
    if view.form_key == ESCALATION_TASK:
        raise Conflict("This is an escalation already: answer it, or reassign it")
    targets = allowed(view.release.workflow, view.case.flow)
    if not targets:
        raise Forbidden("Steps of this flow can't be escalated")
    return view, targets


async def _up(ctx: ClientContext, view: tasks.TaskView, task_id: str) -> tuple[str, int] | None:
    """The level above the step's: from its candidate groups; for a step assigned to one person
    (no level group), the level above its holder's in the stage's department (L1 if none)."""
    links = await ctx.operaton.identity_links(task_id)
    groups = [link["groupId"] for link in links if link.get("groupId")]
    fallback = None
    if not any(LEVEL_GROUP.fullmatch(g) for g in groups):
        stage = tasks.stage_of(view.release.workflow, view.task["taskDefinitionKey"])
        holder = view.task.get("assignee")
        level = 0
        if stage and holder:
            try:
                async with ctx.db.connect() as conn:
                    me = await tasks.person(conn, UUID(holder))
                level = me.levels.get(stage["department"], 0)
            except (ValueError, NotFound):
                level = 0
        fallback = (stage["department"], level or 1) if stage else None
    return next_level(view.release.workflow, groups, fallback)


async def targets(ctx: ClientContext, user_id: UUID, task_id: str) -> list[TargetOut]:
    """The targets the step may be escalated to, labelled; `next_level` only when one exists."""
    view, entries = await _step(ctx, user_id, task_id)
    workflow = view.release.workflow
    does = action_of(workflow, view.case.flow)
    up = await _up(ctx, view, task_id) if "next_level" in entries else None
    out = []
    for e in entries:
        if e == "next_level":
            if up is not None:
                label = f"Next level up ({level_label(workflow, *up)})"
                out.append(TargetOut(target="next_level", label=label, action=does))
        elif "role" in e:
            label = role_label(workflow, e["role"])
            out.append(TargetOut(target=RoleTarget(**e), label=label, action=does))
        else:
            label = level_label(workflow, e["department"], e["level"])
            out.append(TargetOut(target=LevelTarget(**e), label=label, action=does))
    return out


async def escalate(
    ctx: ClientContext, user_id: UUID, task_id: str, body: EscalateIn
) -> EscalateOut:
    """Open an escalation task for the target; the step carries on, or, as the flow says, goes to
    them (`_hand_on`). 403 when the flow allows no escalation, 422 at `target` when it isn't one of
    the flow's, 409 when the case is on hold or the step's stage takes no escalation (it ended, or
    its release is older)."""
    view, entries = await _step(ctx, user_id, task_id)
    target = as_json(body.target)
    if target not in entries:
        raise UnprocessableContent(
            "This flow doesn't escalate to that target",
            errors=[FieldError(path="/target", message="Not one of the flow's targets")],
        )
    if view.task.get("suspended"):  # issue 220: a suspended instance takes no message
        raise Conflict("The case is on hold")
    up = await _up(ctx, view, task_id) if target == "next_level" else None
    groups, label = resolve(view.release.workflow, target, up)
    if (does := action_of(view.release.workflow, view.case.flow)) != "note":
        return await _hand_on(ctx, view, groups, label, body.reason, does)
    eid = uuid4()
    name = f"Escalation: {view.item.name} on {view.case.code}"[:NAME_MAX]
    instance = view.task["processInstanceId"]
    values = {
        "zm_esc_groups": ",".join(groups),
        "zm_esc_name": name,
        "zm_esc_reason": body.reason,
        "zm_esc_id": str(eid),
    }
    if not await ctx.operaton.correlate(ESCALATE_MESSAGE, instance, values):
        raise Conflict("This step's stage doesn't take escalations")
    query = {
        "processInstanceId": instance,
        "taskDefinitionKey": ESCALATION_TASK,
        "taskVariables": [{"name": "zm_escalation", "operator": "eq", "value": str(eid)}],
    }
    opened = await ctx.operaton.list_tasks(query, max_results=1)
    opened_id = str(opened[0]["id"]) if opened else None
    stage = tasks.stage_of(view.release.workflow, view.task["taskDefinitionKey"])
    async with ctx.db.begin() as conn:
        await conn.execute(
            text(
                "insert into app.case_escalations (id, case_id, stage, task_def_key, task_id,"
                " target, target_label, reason, escalation_task, by_user) values (:id, :c, :s,"
                " :k, :t, :target, :label, :r, :e, :u)"
            ).bindparams(bindparam("target", type_=JSONB)),
            {
                "id": eid,
                "c": view.case.id,
                "s": stage["key"] if stage else None,
                "k": view.task["taskDefinitionKey"],
                "t": task_id,
                "target": target,
                "label": label,
                "r": body.reason,
                "e": opened_id,
                "u": user_id,
            },
        )
    return EscalateOut(id=eid, task_id=opened_id, target_label=label, action="note")


async def _hand_on(
    ctx: ClientContext,
    view: tasks.TaskView,
    groups: list[str],
    label: str,
    reason: str,
    does: Literal["add", "reassign"],
) -> EscalateOut:
    """Issue 506: `groups` may do the step too (`add`), or alone (`reassign`). Either way nobody
    holds it now, as a step someone holds can be taken by no one else; with `add` whoever held it
    may take it again. All of it, or, put back, none.

    A note takes nothing from anyone. This does, so it is for who holds the step, may take it or may
    reassign it (else 403), and never leaves it with nobody who can do it (422). A later deadline
    doesn't undo it (`handovers.grant`)."""
    task, me, task_id = view.task, view.me.id, view.task["id"]
    holder = reassign._holder(task)  # its owner while a colleague helps
    theirs = holder == str(me) or (holder is None and view.editable)
    if not (theirs or await reassign.supervises(ctx, view)):
        raise Forbidden(NOT_THEIRS)
    key = task["taskDefinitionKey"]
    barred = await tasks.barred_approvers(ctx, view)
    barred |= set(await tasks._deciders(ctx, view.release.workflow, key, view.case))
    if not any(
        uid not in barred
        and tasks.Person(uid, levels, frozenset(roles), regions).groups & set(groups)
        for uid, (_, levels, roles, regions) in (await reassign.people(ctx)).items()
    ):
        none = f"Nobody at {label} can do this step now"
        raise UnprocessableContent(none, errors=[FieldError(path="/target", message=none)])
    eid, engine = uuid4(), ctx.operaton
    async with handovers.handing(ctx, view.case.id, [task_id]) as conn:
        await _still_theirs(ctx, conn, view)
        had = await _offered(ctx, task_id)
        want: Links = {"groupId": set(groups), "userId": set()}
        if does == "add":
            want = {k: had[k] | want[k] for k in had}
            want["userId"] |= {holder} if holder else set()
        granted = await handovers.granted(ctx, task_id)
        try:
            # before the links: a deadline that fires in between leaves them alone
            theirs_too = granted if does == "add" else None
            await handovers.grant(ctx, task_id, handovers.grant_of(groups, theirs_too))
            await _offer(ctx, task_id, _but(want, had))  # first: never out of everyone's reach
            await _withdraw(ctx, task_id, _but(had, want))
            await engine.hand(task_id, None)  # last: nobody it was taken from can claim it now
            await conn.rollback()  # nothing stays open from the engine calls
            async with conn.begin():
                await reassign.end_questions(conn, view.case.id, [task_id], me)
                await handovers.cancel(conn, [task_id])
                if holder is not None:
                    await reassign._tell_moved(
                        conn, view, key, task_id, me, tasks._person_uuid(holder), None
                    )
                await notifications.emit(
                    conn,
                    "escalated",
                    view.case.id,
                    f"escalated:by_hand:{eid}",
                    task_id=task_id,
                    task_key=key,
                    actor=me,
                    payload={
                        "groups": groups,
                        "label": label,
                        "reason": reason,
                        "action": "handover" if does == "reassign" else None,
                    },
                )
        except BaseException:
            try:
                now_has = await _offered(ctx, task_id)
                await _offer(ctx, task_id, _but(had, now_has))
                await engine.restore_holder(task)
                await _withdraw(ctx, task_id, _but(now_has, had))
                await handovers.grant(ctx, task_id, granted)
            except Exception:
                _log.exception("escalate: couldn't put task %s back", task_id)
            raise
    return EscalateOut(id=eid, task_id=task_id, target_label=label, action=does)


async def _still_theirs(ctx: ClientContext, held: AsyncConnection, view: tasks.TaskView) -> None:
    """Within the case's lock: the step is as they saw it (else 409), and who isn't its holder is
    still offered it, or may still reassign it (else 403)."""
    await handovers.refuse_if_moved(ctx, view.task, view.offered)
    holder = reassign._holder(view.task)
    if holder == str(view.me.id):
        return
    me = await tasks.person(held, view.me.id)
    await held.rollback()  # nothing stays open across the engine calls
    offered = holder is None and any(g in me.groups or u == str(me.id) for g, u in view.offered)
    if not (offered or await reassign.supervises(handovers.on(ctx, held), view, me)):
        raise Forbidden(NOT_THEIRS)


Links = dict[str, set[str]]
"""The groups (`groupId`) and people (`userId`) a step is offered to."""


async def _offered(ctx: ClientContext, task_id: str) -> Links:
    links = await ctx.operaton.identity_links(task_id)
    return {k: {x[k] for x in links if x.get(k)} for k in ("groupId", "userId")}


def _but(links: Links, without: Links) -> Links:
    return {k: v - without[k] for k, v in links.items()}


async def _offer(ctx: ClientContext, task_id: str, links: Links) -> None:
    for group in sorted(links["groupId"]):
        await ctx.operaton.add_candidate_group(task_id, group)
    for user in sorted(links["userId"]):
        await ctx.operaton.add_candidate_user(task_id, user)


async def _withdraw(ctx: ClientContext, task_id: str, links: Links) -> None:
    for group in sorted(links["groupId"]):
        await ctx.operaton.delete_candidate_group(task_id, group)
    for user in sorted(links["userId"]):
        await ctx.operaton.delete_candidate_user(task_id, user)


async def escalation(ctx: ClientContext, user_id: UUID, task_id: str) -> EscalationOut:
    """The context of an escalation task the user may open; 404 for any other task."""
    view = await tasks.open_task(ctx, user_id, task_id)
    if view.form_key != ESCALATION_TASK:
        raise NotFound("This task isn't an escalation")
    async with ctx.db.connect() as conn:
        row = (
            await conn.execute(
                text(
                    "select e.id, e.task_def_key, e.target_label, e.reason, e.at, u.name as by_name"
                    " from app.case_escalations e left join app.users u on u.id = e.by_user"
                    " where e.escalation_task = :t"
                ),
                {"t": task_id},
            )
        ).one_or_none()
    if row is None:
        raise NotFound("No record of this escalation")
    from zm_api.cases import task_name  # cases imports tasks, as this module does

    return EscalationOut(
        id=row.id,
        case_code=view.case.code,
        step=task_name(view.release.workflow, row.task_def_key),
        target_label=row.target_label,
        reason=row.reason,
        by_name=row.by_name,
        at=row.at,
    )


# --- routes -------------------------------------------------------------------------------------


@routes.get("/tasks/{task_id}/escalate")
async def get_targets(task_id: str, ctx: ClientCtx, uid: UserId) -> list[TargetOut]:
    """Who the open step may be escalated to (issue 248). 403 when its flow allows none."""
    return await targets(ctx, uid, task_id)


@routes.post("/tasks/{task_id}/escalate")
async def post_escalate(task_id: str, body: EscalateIn, ctx: ClientCtx, uid: UserId) -> EscalateOut:
    """Escalate the open step with a reason: the target gets an "Escalation" task, and the step
    stays open with its assignee; or, as the target's `action` says, they may do the step itself
    (issue 506), which only who holds it, may take it or may reassign it may decide (403). 403 when
    the flow allows no escalation, 422 at `target` for a target the flow doesn't list, that nobody
    who can do the step holds, or `next_level` with no level above, 409 when the case is on hold,
    the step changed hands meanwhile or its stage takes no escalation."""
    return await escalate(ctx, uid, task_id, body)


@routes.get("/tasks/{task_id}/escalation")
async def get_escalation(task_id: str, ctx: ClientCtx, uid: UserId) -> EscalationOut:
    """An escalation task's context: the step, who raised it and why. 404 for another task."""
    return await escalation(ctx, uid, task_id)
