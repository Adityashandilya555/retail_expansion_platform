"""Reassign a step assigned from a `user` field (#186): a wrong pick, or a person deactivated since.

A step with `performer: {from_field: <field>}` goes to whoever the field holds (the compiled
`operaton:assignee="${<field>}"`). A level-2 member of the step's stage department may hand the
open step to someone else the field could have picked (`tasks.pickable_department`). Doing so also
sets the field to that person, in the engine and in the case's values, so the later steps the
same field assigns follow; the case's activity records who reassigned it, from whom and to whom
(`app.task_reassignments`, vault migration 0015). Operaton is called as the service account.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import JSONB

from zm_api import tasks
from zm_api.context import ClientContext
from zm_api.errors import Conflict, FieldError, Forbidden, UnprocessableContent


def assigned_from(flow: Mapping[str, Any], task_def_key: str) -> str | None:
    """The `user` field a step of `flow` is assigned from, or None (a group's step, an approval,
    the initiator's)."""
    for t in tasks._flow_tasks(flow):
        if t["id"] == task_def_key:
            return t["performer"].get("from_field")
    return None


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
    view, field = found.view, found.field
    picked = {p.id: p for p in found.pickable.people}.get(str(to))
    if picked is None:
        raise UnprocessableContent(
            "This person can't take this step",
            errors=[
                FieldError(path="/user_id", message="Not someone this step can be assigned to")
            ],
        )
    before = view.task.get("assignee")
    if before == str(to):
        return Reassigned(task_id, picked.id, picked.name)
    # the rows commit only once the engine has the change; a failed call leaves both as they were
    async with ctx.db.begin() as conn:
        await conn.execute(
            text(
                "insert into app.case_values (case_id, field, value, release_version)"
                " values (:c, :f, :v, :r)"
            ).bindparams(bindparam("v", type_=JSONB)),
            {"c": view.case.id, "f": field, "v": str(to), "r": view.case.release_version},
        )
        await conn.execute(
            text(
                "insert into app.task_reassignments (case_id, task_def_key, operaton_task_id,"
                " field, from_user, to_user, by_user) values (:c, :t, :o, :f, :fr, :to, :by)"
            ),
            {
                "c": view.case.id,
                "t": view.task["taskDefinitionKey"],
                "o": task_id,
                "f": field,
                "fr": _uuid(before),
                "to": to,
                "by": by,
            },
        )
        await ctx.operaton.set_assignee(task_id, str(to))
        # the stage's own instance holds its copy of the field (`operaton:in variables="all"`);
        # the case's root passes it to the stages that start later
        for instance in dict.fromkeys(
            [view.task["processInstanceId"], view.case.process_instance_id]
        ):
            await ctx.operaton.set_variables(instance, {field: str(to)})
    return Reassigned(task_id, picked.id, picked.name)


def _uuid(value: Any) -> UUID | None:
    try:
        return UUID(str(value)) if value else None
    except ValueError:
        return None


async def candidates(ctx: ClientContext, user_id: UUID, task_id: str) -> tasks.Pickable:
    return (await reassignable(ctx, user_id, task_id)).pickable
