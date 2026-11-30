"""`/app/cases` and `/app/tasks` (#26): the HTTP side of `zm_api.tasks`."""

from datetime import datetime
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import Header
from pydantic import BaseModel, ConfigDict, Field

from zm_api import cases, preview, releases, tasks
from zm_api import scope as case_scope
from zm_api.context import ClientCtx, Preview, UserId, Viewer, client_router
from zm_api.errors import BadRequest, NotFound

routes = client_router()


class _Model(BaseModel):
    model_config = ConfigDict(use_attribute_docstrings=True, populate_by_name=True)


class CaseIn(_Model):
    flow: str
    """Key of one of the workflow's flows."""
    values: dict[str, Any] = {}
    """The flow's start form, field key → value."""


class CaseOut(_Model):
    id: UUID
    code: str
    """e.g. `MX-0001`; also the Operaton business key."""
    flow: str
    release_version: int
    process_instance_id: str
    created_at: datetime


class TaskItem(_Model):
    id: str
    name: str
    flow: str
    case_code: str
    stage: str | None
    """Key of the stage the task belongs to."""
    created: datetime
    assignee: str | None
    form_key: str | None
    """Operaton's form key, `zm:<task id>`."""


class FormOut(_Model):
    form_schema: dict[str, Any] = Field(alias="schema")
    """JSON Schema 2020-12 for the submission, without sections hidden from this user."""
    layout: list[dict[str, Any]]


class TaskDetail(_Model):
    task: TaskItem
    case: CaseOut
    editable: bool
    """False when the user may only read the task (level 2+ in its department)."""
    form: FormOut
    show: dict[str, Any]
    """Read-only values from earlier steps, by field key."""
    show_labels: dict[str, str]
    """The label of each field `show` may hold, from the release."""


class SubmitIn(_Model):
    values: dict[str, Any] = {}
    outcome: str | None = None
    """One of the task's outcome ids, when it has outcomes."""
    comment: str | None = None


class SubmitOut(_Model):
    submission_id: UUID
    status: Literal["pending", "completed", "committed", "failed"]
    """`committed` normally; `pending`/`completed` while a repeated request's first is running."""
    case_id: UUID
    release_version: int


class PersonOut(_Model):
    id: UUID
    name: str
    email: str
    """Tells two people of the same name apart."""


class PeopleOut(_Model):
    department: str | None
    """The name of the department whose active members may be picked; null when anyone active
    may. With `people` empty, nobody there can be picked yet."""
    people: list[PersonOut]
    """By name."""


def _task(item: tasks.TaskItem) -> TaskItem:
    return TaskItem(**item.__dict__)


@routes.post("/cases", status_code=201)
async def start_case(body: CaseIn, ctx: ClientCtx, uid: UserId) -> CaseOut:
    """Start a case of one of the workflow's flows, with its start form's values."""
    case = await tasks.start_case(ctx, uid, body.flow, body.values)
    return CaseOut(**case.__dict__)


@routes.get("/tasks")
async def list_tasks(
    ctx: ClientCtx,
    uid: Viewer,
    scope: Literal["mine", "team"] = "mine",
    flow: str | None = None,
    case: str | None = None,
) -> list[TaskItem]:
    """`mine`: the user's tasks and their groups' unclaimed ones. `team` (level 2+): every task
    of their departments. `flow` and `case` (a case code) narrow the list. Under a preview token
    (#42): the draft's tasks for the role, on made-up cases."""
    if isinstance(uid, Preview):
        release = await preview.draft_release(ctx)
        return [_task(t) for t in preview.list_tasks(release, uid, scope, flow, case)]
    found = await tasks.list_tasks(ctx, uid, scope, flow, case)
    if scope == "team":  # only what opening it would show (#56): its case in their scope
        async with ctx.db.connect() as conn:
            me = await tasks.person(conn, uid)
            who = await case_scope.viewer(conn, uid, me.levels, ())
            active = await releases.active_release(conn)
        if who.scope != "all":
            inbox = {t.case_code for t in await tasks.list_tasks(ctx, uid, "mine", flow, case)}
            # a team task's stage is open, so its department counts as reached: kept where their
            # level there reaches department-wide (a mixed-level lead: Ops L2 `department` but
            # Legal L2 `own` sees Ops' team tasks, and only their own cases' in Legal)
            departments = {
                st["key"]: st["department"]
                for fl in (active.workflow["flows"] if active else [])
                for st in fl["stages"]
            }
            found = [
                t
                for t in found
                if t.case_code in who.own | inbox
                or departments.get(t.stage or "") in who.departments
            ]
    return [_task(t) for t in found]


@routes.get("/tasks/{task_id}")
async def get_task(task_id: str, ctx: ClientCtx, uid: Viewer) -> TaskDetail:
    """One task with its case, its form as this user sees it, and the values it shows."""
    made_up = None
    if isinstance(uid, Preview):
        view, made_up = preview.open_task(await preview.draft_release(ctx), uid, task_id)
    else:
        view = await tasks.open_task(ctx, uid, task_id)
        # one they may submit is theirs; one they may only read needs its case in their scope
        # (#56), or a lead whose level is `own` would read any department task by id
        if not view.editable and not await cases.visible(ctx, uid, view.case, view.me.levels):
            raise NotFound("No such task")
    if made_up is None:  # the task's release's rules and the active one's (#56)
        async with ctx.db.connect() as conn:
            hidden = await tasks.hidden_now(conn, view.release.workflow, view.me.levels)
    else:
        hidden = tasks.hidden_fields(view.release.workflow, view.me.levels)
    fields = [f for f in view.form["schema"].get("x-zm-show", []) if f not in hidden]
    defs = view.release.workflow.get("fields", {})
    show = (
        made_up
        if made_up is not None
        else await tasks.shown_values(ctx, view.case.id, fields, defs)
    )
    return TaskDetail(
        task=_task(view.item),
        case=CaseOut(**view.case.__dict__),
        editable=view.editable,
        form=FormOut(**view.form),
        show=show,
        show_labels=tasks.field_labels(view.release.workflow, fields),
    )


@routes.get("/fields/{field}/people")
async def people_to_pick(
    field: str,
    ctx: ClientCtx,
    uid: UserId,
    task_id: str | None = None,
    flow: str | None = None,
) -> PeopleOut:
    """Who may be picked for a `user` field, by name: on an open task the user may submit
    (`task_id`, by the task's own release) or on the start form of a flow they may start
    (`flow`); send exactly one. The active members of the department of the earliest stage, in
    the flow's order, that holds a step the field assigns, or anyone active when it assigns none.
    Any other task, flow or field: 404."""
    if task_id is not None and flow is None:
        found = await tasks.people_for_task(ctx, uid, task_id, field)
    elif flow is not None and task_id is None:
        found = await tasks.people_for_start(ctx, uid, flow, field)
    else:
        raise BadRequest("Send exactly one of task_id or flow")
    return PeopleOut(
        department=found.department,
        people=[PersonOut(id=UUID(p.id), name=p.name, email=p.email) for p in found.people],
    )


@routes.post("/tasks/{task_id}/submit")
async def submit_task(
    task_id: str,
    body: SubmitIn,
    ctx: ClientCtx,
    uid: UserId,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> SubmitOut:
    """Submit a task. Send a fresh `Idempotency-Key` per submission; repeating a key returns the
    first result instead of submitting again."""
    if not idempotency_key or len(idempotency_key) > 200:
        raise BadRequest("Send an Idempotency-Key header (up to 200 characters)")
    sub = await tasks.submit(
        ctx,
        uid,
        task_id,
        body.values,
        outcome=body.outcome,
        comment=body.comment,
        idempotency_key=idempotency_key,
    )
    return SubmitOut(
        submission_id=sub.id,
        status=sub.status,
        case_id=sub.case_id,
        release_version=sub.release_version,
    )
