"""Going on without a team that is late (issue 775).

A lane's step may name who can let the case go on without it (`go_on_without`). It runs in the
case's main process from the start, and its stage waits for it at a gate (`go_on_gate`): the press
is one write to that stage's own instance, which opens the gate as the step being done would. The
step stays open, whoever has it, and what it fills later goes to the case; the stage's end no longer
closes it. A stage that runs again waits for it again.

What says that the case went on, who let it and why is the event the step's team is told by
(`app.events`, kind `went_on`), saved once the engine did it. An answer that was lost is made good
by pressing again: the main instance's `went_on_flag` says that it happened, and for which wait.

The locks are `more_time`'s, in its order, so no submit, hold or repair comes in between."""

from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from zm_api import (
    case_controls,
    cases,
    imports,
    missing_details,
    more_time,
    notifications,
    rework,
    tasks,
)
from zm_api.context import ClientContext
from zm_api.errors import Conflict, Forbidden, NotFound
from zm_api.operaton import Json
from zm_api.repair import admits
from zm_api.step_gates import activities
from zm_compiler.compile import go_on_gate, side_node, step_go_flag, went_on_flag
from zm_schema.blocks import tasks_in


class GoOnIn(BaseModel):
    step: str
    reason: case_controls.Reason


class GoOnOut(BaseModel):
    code: str
    step: str


@dataclass(frozen=True)
class Offer:
    """A step the case can go on without now."""

    step: str
    name: str
    team: str
    """Who is late: the department, or the role, that does the step."""


def _find(
    workflow: Mapping[str, Any], flow_key: str, step: str
) -> tuple[Json, Mapping[str, Any]] | None:
    """(the step, its stage) where the builder let somebody go on without it."""
    for s in (tasks._flow(workflow, flow_key) or {}).get("stages", []):
        for t in tasks_in(s.get("tasks") or []):
            if t["id"] == step and t.get("go_on_without"):
                return t, s
    return None


def _step_of(task_def_key: str) -> str:
    """The step a task belongs to: itself, or the one it approves."""
    return tasks.step_id(task_def_key).partition("__appr_")[0]


def team_of(workflow: Mapping[str, Any], flow_key: str, key: str) -> str:
    """Who does the step (`key`: a task of it, its approval's too): its role, else its
    department."""
    key = _step_of(key)
    org = workflow.get("org") or {}
    step = notifications._task(workflow, flow_key, key) or {}
    role = (step.get("performer") or {}).get("role")
    if role is not None:
        return next((r["name"] for r in org.get("roles") or [] if r["key"] == role), role)
    own = notifications.department_of(workflow, flow_key, key)
    return next((d["name"] for d in org.get("departments") or [] if d["key"] == own), key)


def _dedupe(gate: str) -> str:
    """One row for each time a stage waited: pressed again, nothing is told twice."""
    return f"{notifications.WENT_ON}:{gate}"


async def events(conn: AsyncConnection, case_id: UUID) -> Sequence[Any]:
    """Each time the case went on without a step: which, who let it, when and why, and the `gate`
    its stage waited at."""
    found = await conn.execute(
        text(
            "select e.task_key, e.stage, e.at, e.actor, u.name as by_name,"
            " e.payload ->> 'reason' as reason, substr(e.dedupe, :n) as gate from app.events e"
            " left join app.users u on u.id = e.actor"
            " where e.case_id = :c and e.kind = :k order by e.at, e.id"
        ),
        {"c": case_id, "k": notifications.WENT_ON, "n": len(_dedupe("")) + 1},
    )
    return found.all()


def flags(flow: Mapping[str, Any]) -> list[str]:
    """What `offered` reads of the case's main instance."""
    steps = [t for s in flow["stages"] for t in tasks_in(s.get("tasks") or [])]
    return [went_on_flag(t["id"]) for t in steps if t.get("go_on_without")]


def offered(
    workflow: Mapping[str, Any],
    case: tasks.Case,
    open_steps: Iterable[str],
    running: Collection[str],
    variables: Mapping[str, Any],
    recorded: Collection[str],
    levels: Mapping[str, int],
    roles: Collection[str],
) -> list[Offer]:
    """The steps the user can let the case go on without, from what the case page has read: open
    (`open_steps`: their keys), in a stage that runs (`running`: their keys), and not gone on
    without since it began to wait (`variables`: the main instance's), unless that isn't `recorded`
    (the gates of `events`): its answer was lost. The press asks the engine."""
    out = []
    for key in dict.fromkeys(_step_of(k) for k in open_steps):
        found = _find(workflow, case.flow, key)
        if found is None:
            continue
        went = variables.get(went_on_flag(key))
        if went in recorded if went else found[1]["key"] not in running:
            continue
        if admits(found[0]["go_on_without"], levels, roles):
            out.append(Offer(key, found[0]["name"], team_of(workflow, case.flow, key)))
    return out


async def go_on(ctx: ClientContext, user_id: UUID, code: str, body: GoOnIn) -> GoOnOut:
    """Let the case go on without a step that is open still. 404 out of the user's scope, 403
    unless the step names them, 409 when the case doesn't wait for it, is on hold or has ended, or
    when something later can't do without what the step fills."""
    async with ctx.db.connect() as conn:
        case = (await tasks._cases_by_code(conn, [code])).get(code)
        me = await tasks.person(conn, user_id)
    if case is None or not await cases.visible(ctx, user_id, case, me.levels):
        raise NotFound("No such case")
    async with more_time._locked(ctx, case) as here, here.db.connect() as conn:
        # read again under the lock: a release change may have moved it
        case = (await tasks._cases_by_code(conn, [code]))[code]
        workflow = (await tasks._workflows(conn, [case.release_version]))[case.release_version]
        found = _find(workflow, case.flow, body.step)
        if found is None:
            raise NotFound("No such step")
        step, stage = found
        if not admits(step["go_on_without"], me.levels, me.roles):
            raise Forbidden(f"You can't let this case go on without {step['name']}")
        instances = await case_controls._running(here, case)
        await case_controls._not_closing(here, case)
        if any(i.get("suspended") for i in instances):
            raise Conflict("The case is on hold: resume it first")
        main = case.process_instance_id
        tree = activities(await here.operaton.activity_instances(main))
        if not any(a.get("activityId") == side_node(step["id"]) for a in tree):
            raise Conflict(f"{step['name']} isn't open any more")
        process = f"{instances[0]['definitionKey']}__{stage['key']}"
        waits, gate = None, ""
        for i in instances:
            if i.get("definitionKey") == process:
                for a in activities(await here.operaton.activity_instances(i["id"])):
                    if a.get("activityId") == go_on_gate(step["id"]):
                        waits, gate = i["id"], a["id"]
        if waits is None:  # pressed again: recorded now if it wasn't
            gate = await here.operaton.variable(main, went_on_flag(step["id"]))
            if not gate:
                raise Conflict(f"The case isn't waiting for {step['name']} now")
        else:
            await rework.refuse_if_paused(here, case, workflow, step["id"])
            hidden = await tasks.hidden_now(conn, workflow, me.levels)
            await _refuse(here, conn, case, workflow, step, hidden)
        open_ = await here.operaton.all_tasks({"processInstanceId": main})
        its = [t for t in open_ if _step_of(t["taskDefinitionKey"]) == step["id"]]
        await notifications.emit(
            conn,
            notifications.WENT_ON,
            case.id,
            _dedupe(gate),
            task_id=its[0]["id"] if its else None,
            task_key=its[0]["taskDefinitionKey"] if its else step["id"],
            stage=stage["key"],
            actor=user_id,
            # an approval of several people is a task for each
            payload={"reason": body.reason, "tasks": [t["id"] for t in its]},
        )
        if waits is not None:
            # last: if it fails nothing is saved, and if only its answer is lost, see above
            await here.operaton.set_variable(waits, step_go_flag(step["id"]), "true")
    return GoOnOut(code=code, step=step["id"])


async def _refuse(
    ctx: ClientContext,
    conn: AsyncConnection,
    case: tasks.Case,
    workflow: Mapping[str, Any],
    step: Mapping[str, Any],
    hidden: Collection[str],
) -> None:
    """409 when a rule, an assignee or an approver after the step needs a value it fills and the
    case hasn't got, or while an open request asks for a missing detail of another step."""
    if owed := await missing_details.owed_beside(ctx, case, workflow, step["id"], hidden):
        raise Conflict(owed)
    fields = workflow.get("fields") or {}
    values = (await cases._latest_values(conn, [case.id], fields)).get(case.id, {})
    marks = {f"m_{s['key']}": s["key"] for s in (tasks._flow(workflow, case.flow) or {})["stages"]}
    now = await ctx.operaton.values(case.process_instance_id)
    done = [k for m, k in marks.items() if now.get(m) in ("done", "skipped")]
    needed = imports.placed_in(workflow, case.flow).without_step(step["id"], done, values)
    if not needed:
        return
    said = []
    for key, readers in needed.items():
        label = (
            f"the button pressed on {step['name']}"
            if not key
            else "a detail you can't see"
            if key in hidden
            else fields.get(key, {}).get("label", key)
        )
        said.append(f"{label} (needed by {', '.join(readers)})")
    raise Conflict(f"The case can't go on without {step['name']} yet. Missing: {'; '.join(said)}")
