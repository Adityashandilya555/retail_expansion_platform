"""Reassign a step assigned from a `user` field (#186): a wrong pick, or a person deactivated since.

A step with `performer: {from_field: <field>}` goes to whoever the field holds (the compiled
`operaton:assignee="${<field>}"`). A level-2 member of the step's stage department may hand the
open step to someone else the field could have picked (`tasks.pickable_department`). If they are
level 2 in every department whose steps the field assigns, this sets the field to that person on
every running instance of the case and in the case's values, and hands them every open step the
field assigns that the old person held, so the later steps follow. Otherwise only this step moves:
a Management L2 handing off `fc_actuals` never changes who does the Project steps. The case's
activity records who reassigned it, from whom and to whom
(`app.task_reassignments`, vault migration 0015). The new value is a case value without a
submission, like the start form's: a field placed on the start form shows the person holding it
now. Operaton is called as the service account. The steps move first (one completed meanwhile
fails there, before anything else changed), then the variables, then the rows; a failure after
the first change puts the engine back as the case's rows still have it, so the two never disagree.
"""

import logging
from collections.abc import Mapping
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from typing import Any
from uuid import UUID

from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncConnection

from zm_api import tasks
from zm_api.context import ClientContext
from zm_api.errors import Conflict, FieldError, Forbidden, UnprocessableContent

_log = logging.getLogger(__name__)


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


def may_reassign(
    workflow: Mapping[str, Any],
    flow: Mapping[str, Any] | None,
    task_def_key: str,
    levels: Mapping[str, int],
) -> bool:
    """True if a user with `levels` may reassign this open step: it is assigned from a field, and
    they are level 2 or more in its stage's department."""
    if flow is None or assigned_from(flow, task_def_key) is None:
        return False
    stage = tasks.stage_of(workflow, task_def_key)
    return stage is not None and levels.get(stage["department"], 0) >= 2


@dataclass(frozen=True)
class Reassignable:
    view: tasks.TaskView
    field: str
    pickable: tasks.Pickable


async def reassignable(ctx: ClientContext, user_id: UUID, task_id: str) -> Reassignable:
    """The open step and who it may go to. 404 if the user can't see it (as opening it would
    be), 409 if it isn't assigned from a field, 403 unless they are its stage's level 2."""
    view = await tasks.open_task(ctx, user_id, task_id)
    workflow = view.release.workflow
    flow = tasks._flow(workflow, view.case.flow)
    key = view.task["taskDefinitionKey"]
    field = assigned_from(flow, key) if flow else None
    if flow is None or field is None:
        raise Conflict("This step isn't assigned from a person field, so it can't be reassigned")
    if not may_reassign(workflow, flow, key, view.me.levels):
        stage = tasks.stage_of(workflow, key) or {}
        names = {d["key"]: d["name"] for d in workflow["org"]["departments"]}
        dept = names.get(stage.get("department", ""), stage.get("department", "its department"))
        raise Forbidden(f"Only a level-2 member of {dept} can reassign this step")
    if (
        field in view.hidden
    ):  # who holds it is that field's value (this release's rules or the active one's)
        raise Forbidden("You can't see who this step is for, so you can't reassign it")
    form = {"schema": {"properties": {field: {"x-zm-type": "user"}}}}
    found = await tasks.people_for(ctx, flow, form)
    return Reassignable(view, field, tasks._listed(workflow, flow, field, found))


@dataclass(frozen=True)
class Reassigned:
    task_id: str
    assignee: str
    assignee_name: str


async def reassign(ctx: ClientContext, by: UUID, task_id: str, to: UUID) -> Reassigned:
    """Hand the open step to `to`, who must be someone the field could pick (else 422)."""
    found = await reassignable(ctx, by, task_id)
    view, name = found.view, found.field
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
                await _reassign(ctx, held, view, name, to, by, done)
            except BaseException:
                await _undo(ctx, name, done)
                raise
        finally:
            await held.rollback()  # whatever a failed statement left open, before the unlock
            await held.execute(text("select pg_advisory_unlock(hashtext(:k))"), {"k": lock})
            await held.commit()
    return Reassigned(task_id, picked.id, picked.name)


@dataclass
class _Done:
    """What the engine took so far, put back if a later call or the commit fails."""

    holder: str | None = None
    latest: Any = None
    """The field's value in the case's rows."""
    moved: list[str] = dataclass_field(default_factory=list)
    changed: list[tuple[str, Any]] = dataclass_field(default_factory=list)
    """Each instance set, with its own value before (the root's can be null while a stage's
    names someone)."""


async def _undo(ctx: ClientContext, name: str, done: _Done) -> None:
    """Put the engine back as the case's rows have it; a call that fails here is logged."""
    for task_id in done.moved:
        try:
            await ctx.operaton.set_assignee(task_id, done.holder)
        except Exception:
            _log.exception("reassign: couldn't give task %s back", task_id)
    for instance_id, before in done.changed:
        try:
            await ctx.operaton.set_variables(instance_id, {name: before})
        except Exception:
            _log.exception("reassign: couldn't restore %s on %s", name, instance_id)


async def _reassign(
    ctx: ClientContext,
    conn: AsyncConnection,
    view: tasks.TaskView,
    name: str,
    to: UUID,
    by: UUID,
    done: _Done,
) -> None:
    """The reassignment, with the case's lock held by the caller on `conn`; `done` records each
    change the engine takes. A short transaction reads the field's value; every Operaton call
    runs with no transaction open (steps first: one completed meanwhile fails there, before
    anything changed; then the field's variables); one short transaction then writes the rows. An
    engine failure writes nothing."""
    task_id, code, new = view.task["id"], view.case.code, str(to)
    workflow = view.release.workflow
    flow = tasks._flow(workflow, view.case.flow) or {"stages": []}
    whole = changes_the_field(workflow, flow, name, view.me.levels)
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
    holder = done.holder = this.get("assignee")
    if holder == new:
        held: list[dict[str, Any]] = []
    elif holder is None or not whole:
        held = [this]  # only this one: never every unassigned step, nor another department's
    else:
        # the steps the field assigns that this step's holder holds move with it
        held = [
            t
            for t in open_now
            if assigned_from(flow, t["taskDefinitionKey"]) == name and t.get("assignee") == holder
        ]
    sets_field = whole and latest != new
    if not sets_field and not held:
        return  # done already
    for t in held:
        await ctx.operaton.set_assignee(t["id"], new)
        done.moved.append(t["id"])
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
        # the activity says who did it, from whom and to whom: the step's holder, or, when only
        # the field changed (its holder already the new person), whom the field named before
        if held or sets_field:
            await conn.execute(
                text(
                    "insert into app.task_reassignments (case_id, task_def_key, operaton_task_id,"
                    " field, from_user, to_user, by_user) values (:c, :t, :o, :f, :fr, :to, :by)"
                ),
                {
                    "c": view.case.id,
                    "t": this["taskDefinitionKey"],
                    "o": task_id,
                    "f": name,
                    "fr": _uuid(holder if held else latest),
                    "to": to,
                    "by": by,
                },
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
        changes_the_field(workflow, flow, found.field, view.me.levels),
    )
