"""Reassign a step assigned from a `user` field (#186): a wrong pick, or a person deactivated since.

A step with `performer: {from_field: <field>}` goes to whoever the field holds (the compiled
`operaton:assignee="${<field>}"`). A level-2 member of the step's stage department may hand the
open step to someone else the field could have picked (its `pick_from`, else
`tasks.pickable_department`). If they are level 2 in every department whose steps the field
assigns, this sets the field to that person on every running instance of the case and in the
case's values, and hands them every open step the field assigns that the old person held, so the
later steps follow. Otherwise only this step moves: a Management L2 handing off `fc_actuals` never
changes who does the Project steps. The case's activity records who reassigned it, from whom and
to whom (`app.task_reassignments`, vault migration 0015). The new value is a case value without a
submission, like the start form's: a field placed on the start form shows the person holding it
now. Operaton is called as the service account. The steps move first (one completed meanwhile
fails there, before anything else changed), then the variables, then the rows; a failure after
the first change puts the engine back as the case's rows still have it, so the two never disagree.

Who may reassign (#232) is the flow's `reassign` policy (`zm_api.takeover`: also who may see,
take and release a step, with exceptions per stage or step, issue 501), by default a member of the
stage's department above the step's level, with a reason. Whoever a list names may also hand the
step to themselves, for that step only. It covers any open step of the department, not
only one assigned from a field: a group's or role's step goes to a person who could do it
(`set_assignee`), or back to its group (`set_assignee(null)`). Takes, releases and a leaver's
steps are recorded in the same table (`kind`).
"""

import logging
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from dataclasses import field as dataclass_field
from datetime import UTC, datetime
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncConnection

from zm_api import approvals, notifications, scope, takeover, tasks
from zm_api.context import ClientContext
from zm_api.errors import Conflict, FieldError, Forbidden, UnprocessableContent
from zm_schema import approvals as policy

_log = logging.getLogger(__name__)
NO_GROUP = "This step is assigned from a person field, so it has no group"


def assigned_from(flow: Mapping[str, Any], task_def_key: str) -> str | None:
    """The `user` field a step of `flow` is assigned from, or None (a group's step, an approval,
    the initiator's)."""
    for t in tasks._flow_tasks(flow):
        if t["id"] == task_def_key:
            return t["performer"].get("from_field")
    return None


def field_departments(
    workflow: Mapping[str, Any], flow: Mapping[str, Any], field: str
) -> set[str | None]:
    """The departments of the stages holding the steps `field` assigns."""
    return {
        (tasks.stage_of(workflow, t["id"]) or {}).get("department")
        for t in tasks._flow_tasks(flow)
        if t["performer"].get("from_field") == field
    }


def changes_the_field(
    workflow: Mapping[str, Any], flow: Mapping[str, Any], field: str, levels: Mapping[str, int]
) -> bool:
    """True if a reassignment by a user with `levels` changes who the field names for the whole
    case: they are level 2 in every department whose steps it assigns."""
    return all(levels.get(d or "", 0) >= 2 for d in field_departments(workflow, flow, field))


def _step_def(flow: Mapping[str, Any], task_def_key: str) -> dict[str, Any] | None:
    base = task_def_key.split("__appr_", 1)[0]
    return next((t for t in tasks._flow_tasks(flow) if t["id"] == base), None)


def step_settings(flow: Mapping[str, Any] | None, task_def_key: str) -> dict[str, Any]:
    """The step's definition, a broadcast's step (issue 248) included, an approval step's being
    the task it approves; {} without one."""
    if flow is None:
        return {}
    sent = (b["step"] for b in flow.get("broadcasts") or [])
    return _step_def(flow, task_def_key) or next((s for s in sent if s["id"] == task_def_key), {})


def _performer(
    workflow: Mapping[str, Any], flow: Mapping[str, Any], task_def_key: str
) -> dict[str, Any] | None:
    """The `{department, level}` a step names: its performer's, or an approval step's chain link.
    None for a field, role or initiator step."""
    step = approvals.step_of(workflow, task_def_key)
    if step is not None:  # a relative or field approver (#217) names no level: None
        return policy.dept_level(step.approval["chain"][step.ids.index(task_def_key)])
    found = _step_def(flow, task_def_key)
    performer = found["performer"] if found else {}
    return performer if "department" in performer else None


def step_level(
    workflow: Mapping[str, Any],
    flow: Mapping[str, Any],
    task_def_key: str,
    holder_levels: Mapping[str, int] | None = None,
) -> int:
    """The step's level: a level step's own; for a field, role or initiator step, the current
    assignee's level in the stage's department, or 1 when nobody holds it or they aren't a
    member."""
    performer = _performer(workflow, flow, task_def_key)
    if performer is not None:
        return int(performer["level"])
    department = (tasks.stage_of(workflow, task_def_key) or {}).get("department", "")
    return (holder_levels or {}).get(department) or 1


def policy_of(flow: Mapping[str, Any] | None) -> tuple[Any, bool]:
    """The flow's `reassign` policy as `(by, reason_required)`; unset: `level_above`, required."""
    found = (flow or {}).get("reassign") or {}
    return found.get("by", "level_above"), found.get("reason_required", True)


def reason_required(flow: Mapping[str, Any] | None) -> bool:
    return policy_of(flow)[1]


def may_reassign(
    workflow: Mapping[str, Any],
    flow: Mapping[str, Any] | None,
    task_def_key: str,
    levels: Mapping[str, int],
    roles: Iterable[str] = (),
    holder_levels: Mapping[str, int] | None = None,
    facts: takeover.Facts = takeover.NOTHING,
) -> bool:
    """True if a user with `levels` and `roles` may reassign or release this open step of any
    kind (Decision 1 of #232): the flow's policy, or its exception for the step (issue 501).
    `level_above`: a member of the stage's department above the step's level; `same_or_above`: at
    its level or above; a list: any entry met (a level entry as `repair.may_repair`, a role entry
    by holding the role) on a case with these `facts`. Client admins and owners pass only by being
    named."""
    stage = tasks.stage_of(workflow, task_def_key)
    if flow is None or stage is None:
        return False
    by = takeover.by_of(flow, stage, task_def_key)
    if isinstance(by, list):
        return takeover.named(workflow, by, levels, set(roles), facts)
    mine = levels.get(stage["department"], 0)
    if by == "level_above":
        return mine > step_level(workflow, flow, task_def_key, holder_levels)
    if by == "same_or_above":
        return mine >= step_level(workflow, flow, task_def_key, holder_levels)
    return False


def standing(
    workflow: Mapping[str, Any],
    flow: Mapping[str, Any] | None,
    task_def_key: str,
    levels: Mapping[str, int],
    roles: Iterable[str] = (),
    holder_levels: Mapping[str, int] | None = None,
    facts: takeover.Facts = takeover.NOTHING,
) -> takeover.Standing | None:
    """What the policy gives the user on an open step that isn't theirs (issue 501); None: the
    default, level 2 and above of its department. A step outside every stage (an escalation) has
    no policy."""
    stage = tasks.stage_of(workflow, task_def_key)
    if flow is None or stage is None:
        return None
    by = takeover.by_of(flow, stage, task_def_key)
    if by == "level_above":
        return None
    may = may_reassign(workflow, flow, task_def_key, levels, roles, holder_levels, facts)
    if isinstance(by, list):
        return "takes" if may else "refused"
    return "reads" if may else None


async def facts(
    ctx: ClientContext,
    user_id: UUID,
    workflow: Mapping[str, Any],
    flow: Mapping[str, Any] | None,
    case_id: UUID,
) -> takeover.Facts:
    """What the flow's policy reads of the case and of the person: no query when it reads none."""
    fields = takeover.reads(workflow, flow)
    if not fields:
        return takeover.NOTHING
    async with ctx.db.connect() as conn:
        return takeover.Facts(
            await tasks.latest_values(conn, case_id, sorted(fields)),
            await scope.holdings(conn, user_id),
        )


async def _memberships(ctx: ClientContext, user_id: UUID) -> dict[str, int]:
    async with ctx.db.connect() as conn:
        rows = await conn.execute(
            text("select department, level from app.memberships where user_id = :id"),
            {"id": user_id},
        )
        return {r.department: r.level for r in rows}


async def _read(
    ctx: ClientContext,
    me: tasks.Person,
    workflow: Mapping[str, Any],
    flow: Mapping[str, Any] | None,
    task: Mapping[str, Any],
    case_id: UUID,
) -> tuple[dict[str, int] | None, takeover.Facts]:
    """The holder's levels, read only when the step's level depends on them, and the facts."""
    holder, held = _uuid(task.get("assignee")), None
    key = task["taskDefinitionKey"]
    if flow is not None and holder is not None and _performer(workflow, flow, key) is None:
        held = await _memberships(ctx, holder)
    if not takeover.reads(workflow, flow):
        return held, takeover.NOTHING
    return held, await facts(ctx, me.id, workflow, flow, case_id)


async def supervises(ctx: ClientContext, view: tasks.TaskView) -> bool:
    """`may_reassign` for the viewer of an open task."""
    workflow, me = view.release.workflow, view.me
    flow = tasks._flow(workflow, view.case.flow)
    held, known = await _read(ctx, me, workflow, flow, view.task, view.case.id)
    key = view.task["taskDefinitionKey"]
    return may_reassign(workflow, flow, key, me.levels, me.roles, held, known)


async def standing_on(
    ctx: ClientContext,
    me: tasks.Person,
    workflow: Mapping[str, Any],
    task: Mapping[str, Any],
    case: tasks.Case,
) -> takeover.Standing | None:
    """`standing` of `me` on an open task of `case`."""
    flow = tasks._flow(workflow, case.flow)
    if not (flow or {}).get("reassign"):
        return None
    held, known = await _read(ctx, me, workflow, flow, task, case.id)
    key = task["taskDefinitionKey"]
    return standing(workflow, flow, key, me.levels, me.roles, held, known)


async def groups_of(ctx: ClientContext, task_id: str) -> list[str]:
    """The candidate groups of an open task, sorted."""
    links = await ctx.operaton.identity_links(task_id)
    return sorted({link["groupId"] for link in links if link.get("groupId")})


Everyone = dict[UUID, tuple[tasks.Candidate, dict[str, int], set[str], dict[str, str]]]
"""Each active person: who, their levels, their roles and their regions by department."""


async def people(ctx: ClientContext) -> Everyone:
    """Every active person with their levels, roles and regions (issue 256), by name."""
    async with ctx.db.connect() as conn:
        rows = (
            await conn.execute(
                text(
                    "select u.id, u.name, u.email, m.department, m.level, m.region, h.role"
                    " from app.users u"
                    " left join app.memberships m on m.user_id = u.id"
                    " left join app.role_holders h on h.user_id = u.id"
                    " where u.status = 'active' and not u.is_system order by u.name, u.email"
                )
            )
        ).all()
    found: Everyone = {}
    for r in rows:
        _, levels, roles, regions = found.setdefault(
            r.id, (tasks.Candidate(str(r.id), r.name, str(r.email)), {}, set(), {})
        )
        if r.department is not None:
            levels[r.department] = r.level
            if r.region:
                regions[r.department] = r.region
        if r.role is not None:
            roles.add(r.role)
    return found


async def eligible(
    ctx: ClientContext, task_id: str, department: str | None
) -> list[tasks.Candidate]:
    """Who could do an open step that isn't assigned from a field: the active people in one of
    its candidate groups, or, for a step with none (the initiator's), the members of its stage's
    department. By name."""
    groups = set(await groups_of(ctx, task_id))
    return [
        who
        for uid, (who, levels, roles, regions) in (await people(ctx)).items()
        if (tasks.Person(uid, levels, frozenset(roles), regions).groups & groups)
        or (not groups and department in levels)
    ]


@dataclass(frozen=True)
class Reassignable:
    view: tasks.TaskView
    field: str | None
    """The person field the step is assigned from; None for a group's, role's or initiator's."""
    pickable: tasks.Pickable
    taking: str | None = None
    """The viewer's own id, when they may be picked only because the policy names them (issue
    501): the step alone becomes theirs, never the field's value."""


async def _with_me(
    ctx: ClientContext, view: tasks.TaskView, able: list[tasks.Candidate], barred: set[str]
) -> tuple[list[tasks.Candidate], str | None]:
    """`able` with the viewer first, and their id, when a list of the policy names them and they
    aren't among them (issue 501): taking the step over is reassigning it to oneself. Never
    someone barred from the step, or who already decided it for another of its approvers. Whoever
    holds it already stays among them, so the same request again is no error."""
    workflow, me, key = view.release.workflow, view.me, view.task["taskDefinitionKey"]
    if not (tasks._flow(workflow, view.case.flow) or {}).get("reassign"):
        return able, None
    mine = str(me.id)
    if mine in barred or any(p.id == mine for p in able):
        return able, None
    if view.task.get("assignee") != mine:
        if await standing_on(ctx, me, workflow, view.task, view.case) != "takes":
            return able, None
        if me.id in await tasks._deciders(ctx, workflow, key, view.case):
            return able, None
    found = (await people(ctx)).get(me.id)
    return ([found[0], *able], mine) if found else (able, None)


async def reassignable(
    ctx: ClientContext, user_id: UUID, task_id: str, to: UUID | None = None
) -> Reassignable:
    """The open step and who it may go to. 404 if the user can't see it (as opening it would
    be), 403 unless the flow's policy lets them reassign it. `to` is who it is being handed to:
    a step the engine already moved there (a retry of a cut-short reassignment) needs no check
    of the new holder's level."""
    view = await tasks.open_task(ctx, user_id, task_id)
    workflow = view.release.workflow
    flow = tasks._flow(workflow, view.case.flow)
    key = view.task["taskDefinitionKey"]
    already = to is not None and view.task.get("assignee") == str(to)
    if flow is None or not (already or await supervises(ctx, view)):
        raise Forbidden("You can't reassign this step")
    field = assigned_from(flow, key)
    stage = tasks.stage_of(workflow, key) or {}
    # separation of duties (#217): whoever may not approve the step is not offered it
    barred = {str(u) for u in await tasks.barred_approvers(ctx, view)}
    if field is None:
        names = {d["key"]: d["name"] for d in workflow["org"]["departments"]}
        department = stage.get("department")
        able = [p for p in await eligible(ctx, task_id, department) if p.id not in barred]
        able, taking = await _with_me(ctx, view, able, barred)
        return Reassignable(
            view, None, tasks.Pickable(names.get(department or "", department), able), taking
        )
    if (
        field in view.hidden
    ):  # who holds it is that field's value (this release's rules or the active one's)
        raise Forbidden("You can't see who this step is for, so you can't reassign it")
    # by the field's own limit (issue 508): the step goes to whom the field could have named
    limit = workflow.get("fields", {}).get(field, {}).get("pick_from")
    rule = {"x-zm-pick-from": limit} if limit else {}
    form = {"schema": {"properties": {field: {"x-zm-type": "user", **rule}}}}
    listed = await tasks._people_on(ctx, workflow, flow, form, field, {}, view.case.id)
    able, taking = await _with_me(
        ctx, view, [p for p in listed.people if p.id not in barred], barred
    )
    return Reassignable(view, field, replace(listed, people=able), taking)


@dataclass(frozen=True)
class Reassigned:
    task_id: str
    assignee: str | None
    """None: it went back to its group."""
    assignee_name: str | None


async def reassign(
    ctx: ClientContext,
    by: UUID,
    task_id: str,
    to: UUID | None,
    *,
    to_group: bool = False,
    reason: str | None = None,
) -> Reassigned:
    """Hand the open step to `to`, who must be someone who could do it (else 422), or, with
    `to_group`, back to its group (a step assigned from a field has none: 409). The reason is
    required unless the flow's policy says otherwise (422)."""
    found = await reassignable(ctx, by, task_id, None if to_group else to)
    view, name = found.view, found.field
    workflow = view.release.workflow
    if reason_required(tasks._flow(workflow, view.case.flow)) and not (reason or "").strip():
        raise UnprocessableContent(
            "A reason is needed",
            errors=[FieldError(path="/reason", message="Say why this step is moving")],
        )
    picked: tasks.Candidate | None = None
    group = None
    if to_group:
        if name is not None:
            raise Conflict(NO_GROUP)
        group = ",".join(await groups_of(ctx, task_id)) or None
        if group is None:  # an approver from a field (#217) has none either
            raise Conflict(NO_GROUP)
    else:
        if to is not None and to in await tasks.barred_approvers(ctx, view):
            raise UnprocessableContent(
                tasks.SELF_APPROVAL,
                errors=[FieldError(path="/user_id", message=tasks.SELF_APPROVAL)],
            )
        picked = {p.id: p for p in found.pickable.people}.get(str(to))
        if picked is None:
            raise UnprocessableContent(
                "This person can't take this step",
                errors=[
                    FieldError(path="/user_id", message="Not someone this step can be assigned to")
                ],
            )
    # one reassignment of a case at a time: two at once would split its steps between people. A
    # session-level lock on a connection of its own, which also reads and writes the rows (a
    # second pooled connection could starve the pool), so no transaction is open while the engine
    # is called (a transaction-scoped lock would hold one across every HTTP call)
    lock = f"zm_reassign:{view.case.id}"
    async with ctx.db.connect() as held:
        await held.execute(text("select pg_advisory_lock(hashtext(:k))"), {"k": lock})
        await held.commit()  # the lock outlives the transaction that took it
        try:
            done = _Done()
            try:
                note = Note((reason or "").strip() or None, group)
                alone = to is not None and found.taking == str(to)
                await _reassign(ctx, held, view, name, to, by, done, note, alone=alone)
            except BaseException:
                await _undo(ctx, name, done)
                raise
        finally:
            await held.rollback()  # whatever a failed statement left open, before the unlock
            await held.execute(text("select pg_advisory_unlock(hashtext(:k))"), {"k": lock})
            await held.commit()
    return Reassigned(task_id, picked.id if picked else None, picked.name if picked else None)


@dataclass(frozen=True)
class Note:
    """Why a step moved, and the group it went back to (comma-joined), for its row."""

    reason: str | None = None
    group: str | None = None


@dataclass
class _Done:
    """What the engine took so far, put back if a later call or the commit fails."""

    latest: Any = None
    """The field's value in the case's rows."""
    moved: list[Mapping[str, Any]] = dataclass_field(default_factory=list)
    """Each task handed on, as it was read before."""
    changed: list[tuple[str, Any]] = dataclass_field(default_factory=list)
    """Each instance set, with its own value before (the root's can be null while a stage's
    names someone)."""


def _asked(task: Mapping[str, Any]) -> bool:
    """Someone else is helping with it for now: a colleague asked, or an away cover."""
    return task.get("delegationState") == "PENDING"


def _holder(task: Mapping[str, Any]) -> str | None:
    """Whose step it is: its owner while a colleague helps (#553), else its assignee."""
    return task.get("owner") if _asked(task) else task.get("assignee")


async def _undo(ctx: ClientContext, name: str | None, done: _Done) -> None:
    """Put the engine back as the case's rows have it; a call that fails here is logged."""
    for task in done.moved:
        try:
            await ctx.operaton.restore_holder(task)
        except Exception:
            _log.exception("reassign: couldn't give task %s back", task["id"])
    for instance_id, before in done.changed:
        try:
            await ctx.operaton.set_variables(instance_id, {name or "": before})
        except Exception:
            _log.exception("reassign: couldn't restore %s on %s", name, instance_id)


async def _may_move(
    ctx: ClientContext, view: tasks.TaskView, flow: Mapping[str, Any], others: list[dict[str, Any]]
) -> bool:
    """Whether the flow's policy lets the viewer reassign each of the case's `others` too."""
    workflow, me = view.release.workflow, view.me
    if not flow.get("reassign"):
        return True  # the default: level 2 in every department the field assigns, checked already
    for t in others:
        held, known = await _read(ctx, me, workflow, flow, t, view.case.id)
        key = t["taskDefinitionKey"]
        if not may_reassign(workflow, flow, key, me.levels, me.roles, held, known):
            return False
    return True


async def _reassign(
    ctx: ClientContext,
    conn: AsyncConnection,
    view: tasks.TaskView,
    name: str | None,
    to: UUID | None,
    by: UUID,
    done: _Done,
    note: Note | None = None,
    alone: bool = False,
) -> None:
    """The reassignment, with the case's lock held by the caller on `conn`; `done` records each
    change the engine takes. A short transaction reads the field's value; every Operaton call
    runs with no transaction open (steps first: one completed meanwhile fails there, before
    anything changed; then the field's variables); one short transaction then writes the rows. An
    engine failure writes nothing. `alone`: only this step moves, whatever the caller's levels."""
    note = note or Note()
    task_id, code, new = view.task["id"], view.case.code, str(to)
    if name is None:
        return await _hand(ctx, conn, view, to, by, done, note)
    assert to is not None  # a step assigned from a field never goes back to a group
    workflow = view.release.workflow
    flow = tasks._flow(workflow, view.case.flow) or {"stages": []}
    whole = not alone and changes_the_field(workflow, flow, name, view.me.levels)
    latest = done.latest = (
        await conn.execute(
            text(
                "select value from app.case_values where case_id = :c and field = :f"
                " order by at desc, id desc limit 1"
            ),
            {"c": view.case.id, "f": name},
        )
    ).scalar_one_or_none()
    await conn.rollback()  # nothing stays open across the engine calls
    open_now = await ctx.operaton.all_tasks({"processInstanceBusinessKey": code})
    this = next((t for t in open_now if t["id"] == task_id), None)
    if this is None:
        raise Conflict("This step isn't open any more")
    holder = _holder(this)
    if this.get("assignee") == new and not _asked(this):
        held: list[dict[str, Any]] = []
    elif holder is None or not whole:
        held = [this]  # only this one: never every unassigned step, nor another department's
    else:
        # the steps the field assigns that this step's holder holds move with it
        held = [
            t
            for t in open_now
            if assigned_from(flow, t["taskDefinitionKey"]) == name and _holder(t) == holder
        ]
        if not await _may_move(ctx, view, flow, [t for t in held if t["id"] != task_id]):
            # an exception of the policy (issue 501) keeps one of them from the caller: only the
            # step they opened moves, and the field, which names who does the others, stays
            whole, held = False, [this]
    sets_field = whole and latest != new
    if not sets_field and not held:
        return  # done already
    for t in held:
        await ctx.operaton.hand(t["id"], new)
        done.moved.append(t)
    if sets_field:
        # every running instance of the case holds its own copy of the field (`operaton:in
        # variables="all"`), and a stage copies all of its variables back to the root when it
        # ends: each one gets the new value, or a parallel stage ending later would bring the
        # old person back
        for instance in await ctx.operaton.find_instances({"businessKey": code}):
            before = await ctx.operaton.variable(instance["id"], name)
            await ctx.operaton.set_variables(instance["id"], {name: new})
            done.changed.append((instance["id"], before))
    # the rows, in one short transaction once the engine has everything
    async with conn.begin():
        if sets_field:
            # the field's value from now on (the case's values show the person now holding it)
            await conn.execute(
                text(
                    "insert into app.case_values (case_id, field, value, release_version)"
                    " values (:c, :f, :v, :r)"
                ).bindparams(bindparam("v", type_=JSONB)),
                {"c": view.case.id, "f": name, "v": new, "r": view.case.release_version},
            )
        # #553: the other steps that moved with it leave their questions behind too
        await end_questions(conn, view, [t["id"] for t in held if t["id"] != task_id], by, to)
        # the activity says who did it, from whom and to whom: the step's holder, or, when only
        # the field changed (its holder already the new person), whom the field named before
        if held or sets_field:
            await record(
                conn,
                view,
                this["taskDefinitionKey"],
                task_id,
                by,
                field=name,
                from_user=_uuid(holder if held else latest),
                to_user=to,
                reason=note.reason,
            )


async def _hand(
    ctx: ClientContext,
    conn: AsyncConnection,
    view: tasks.TaskView,
    to: UUID | None,
    by: UUID,
    done: _Done,
    note: Note,
) -> None:
    """A step not assigned from a field: only this step moves, to `to` or back to its group."""
    task_id, new = view.task["id"], str(to) if to else None
    open_now = await ctx.operaton.all_tasks({"processInstanceBusinessKey": view.case.code})
    this = next((t for t in open_now if t["id"] == task_id), None)
    if this is None:
        raise Conflict("This step isn't open any more")
    holder = _holder(this)
    # handed to the colleague who was only asked, it becomes theirs: the question ends (#553)
    if this.get("assignee") == new and not _asked(this):
        return  # done already
    await ctx.operaton.hand(task_id, new)
    done.moved.append(this)
    async with conn.begin():
        await record(
            conn,
            view,
            this["taskDefinitionKey"],
            task_id,
            by,
            from_user=_uuid(holder),
            to_user=to,
            reason=note.reason,
            to_group=note.group if to is None else None,
        )


async def record(
    conn: AsyncConnection,
    view: tasks.TaskView,
    task_def_key: str,
    task_id: str,
    by: UUID,
    *,
    field: str | None = None,
    from_user: UUID | None = None,
    to_user: UUID | None = None,
    kind: Literal["reassign", "claim", "unclaim", "leave", "admin"] = "reassign",
    reason: str | None = None,
    to_group: str | None = None,
    by_kind: Literal["client", "owner"] = "client",
) -> None:
    """One row of `app.task_reassignments`, in the caller's transaction, after the engine took
    the change. `field` is empty for a step not assigned from a field."""
    await conn.execute(
        text(
            "insert into app.task_reassignments (case_id, task_def_key, operaton_task_id, field,"
            " from_user, to_user, by_user, kind, reason, to_group, by_kind)"
            " values (:c, :t, :o, :f, :fr, :to, :by, :k, :r, :g, :bk)"
        ),
        {
            "c": view.case.id,
            "t": task_def_key,
            "o": task_id,
            "f": field or "",
            "fr": from_user,
            "to": to_user,
            "by": by,
            "k": kind,
            "r": reason,
            "g": to_group,
            "bk": by_kind,
        },
    )
    if kind != "claim":  # #553: a step that changes hands takes no open question with it
        await end_questions(conn, view, [task_id], by, to_user)
    # #231; #423: a step the client admin gave someone is news to them too
    if kind in ("reassign", "admin") and to_user is not None and to_user != by:
        await notifications.emit(
            conn,
            "task_assigned",
            view.case.id,
            f"task_assigned:{task_id}:{to_user}:{int(datetime.now(UTC).timestamp() * 1000)}",
            task_id=task_id,
            task_key=task_def_key,
            actor=by,
            payload={"user": str(to_user)},
        )


HELP_CANCELLED = "help_cancelled"
"""The event telling a colleague their question was withdrawn (#553): the step changed hands."""


async def end_questions(
    conn: AsyncConnection,
    view: tasks.TaskView,
    task_ids: Iterable[str],
    by: UUID,
    to: UUID | None = None,
) -> None:
    """Close the open Ask a colleague and away delegations of `task_ids`, in the caller's
    transaction, once the engine handed the steps on (#553): the new holder may ask again, the
    worker's away sweep never hands them back, and whatever the colleague answered stays in
    `values`. Each colleague asked is told, unless they did it themselves or the step is now theirs
    (`to`)."""
    ids = list(task_ids)
    if not ids:
        return
    ended = (
        await conn.execute(
            text(
                "update app.task_delegations set resolved_at = now()"
                " where operaton_task_id = any(:ids) and resolved_at is null"
                " returning operaton_task_id, task_def_key, delegate, kind"
            ),
            {"ids": ids},
        )
    ).all()
    for row in ended:
        if row.kind != "ask" or row.delegate in (by, to):
            continue
        await notifications.emit(
            conn,
            HELP_CANCELLED,
            view.case.id,
            f"{HELP_CANCELLED}:{row.operaton_task_id}:{row.delegate}"
            f":{int(datetime.now(UTC).timestamp() * 1000)}",
            task_id=row.operaton_task_id,
            task_key=row.task_def_key,
            actor=by,
            payload={"user": str(row.delegate)},
        )


def _uuid(value: Any) -> UUID | None:
    try:
        return UUID(str(value)) if value else None
    except ValueError:
        return None


@dataclass(frozen=True)
class Candidates:
    pickable: tasks.Pickable
    holder_name: str | None
    """Who holds the step now, by name, whatever their status (a deactivated holder is the usual
    reason to reassign); None if nobody does."""
    moves_field: bool
    """True if reassigning changes the field for the whole case (its later steps follow);
    False: only this step moves (`changes_the_field`)."""
    reason_required: bool = True
    """The flow's policy asks for a reason."""
    has_group: bool = False
    """True for a step not assigned from a field: it can go back to its group."""


async def candidates(ctx: ClientContext, user_id: UUID, task_id: str) -> Candidates:
    found = await reassignable(ctx, user_id, task_id)
    view = found.view
    holder = _uuid(view.task.get("assignee"))
    async with ctx.db.connect() as conn:
        names = await tasks.names_of(conn, [holder] if holder else [])
    workflow = view.release.workflow
    flow = tasks._flow(workflow, view.case.flow) or {"stages": []}
    return Candidates(
        found.pickable,
        names.get(str(holder), tasks.UNKNOWN_PERSON) if holder else None,
        found.field is not None and changes_the_field(workflow, flow, found.field, view.me.levels),
        reason_required(flow),
        found.field is None,
    )
