"""`GET /app/cases` and `GET /app/cases/{code}` (#91): the HTTP side of `zm_api.cases`."""

from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from fastapi import Response
from pydantic import BaseModel, ConfigDict, JsonValue

from zm_api import cases, field_history, preview
from zm_api.context import ClientCtx, Preview, Viewer, client_router

routes = client_router()


class _Model(BaseModel):
    model_config = ConfigDict(use_attribute_docstrings=True)


class StageOut(_Model):
    key: str
    name: str
    department: str
    state: Literal["queued", "open", "done", "closed"]
    """`closed`: the case was closed in this stage, or the close cancelled it while it ran."""
    started_at: datetime | None
    ended_at: datetime | None


class CaseRow(_Model):
    code: str
    flow: str
    title: str
    """The case's first text start field (e.g. the site's name), else its code."""
    status: Literal["open", "completed", "closed"]
    stages: list[StageOut]
    fields: dict[str, Any]
    """Start-form values, without fields hidden from the user's level."""
    open_tasks: int
    my_tasks: int
    created_at: datetime
    release_version: int
    """The release the case started on, which its start values were captured on."""


class FieldOut(_Model):
    key: str
    label: str
    """The label in the release the sections follow: a renamed field shows its new one."""
    type: str | None
    value: Any
    since: int | None
    """Set when the case's release didn't have the field: the release that added it (no value;
    the shell shows "added in vN")."""


class SectionOut(_Model):
    key: str
    title: str
    fields: list[FieldOut]


class OpenTaskOut(_Model):
    id: str
    name: str
    stage: str | None
    assignee: str | None
    can_act: bool
    """The user may submit it (else they see it as their department's lead)."""
    can_reassign: bool = False
    """The user may hand it to someone else (S3-12): it is assigned from a person field, and they
    are level 2 in its stage's department. `POST /app/tasks/{id}/assignee`."""


class DecisionOut(_Model):
    task: str
    task_name: str
    by: UUID
    by_name: str | None
    outcome: str | None
    comment: str | None
    at: datetime
    outcome_label: str | None = None
    """The outcome as the step names it, e.g. "Send back to Due diligence" (#52)."""
    reason: str | None = None
    """A rejection's reason id (#52)."""
    reason_label: str | None = None


class EventOut(_Model):
    kind: cases.EventKind
    """`stage_closed`: the case was closed in the stage, or the close cut it short."""
    at: datetime
    stage: str | None = None
    task: str | None = None
    """The submitted task's id."""
    task_name: str | None = None
    by: UUID | None = None
    """Who started the case, submitted the task or reassigned it."""
    by_name: str | None = None
    from_name: str | None = None
    """`reassigned` (S3-12): who held the step before; null if nobody did."""
    to_name: str | None = None
    """`reassigned`: who holds it now."""


class CaseDetail(CaseRow):
    sections: list[SectionOut]
    """The start form of the newer of the active release and the case's own, as the user sees
    it, filled with the case's values; a removed field shows while the case has a value for it.
    A value whose field that form no longer places comes last, in the section `_other`."""
    tasks: list[OpenTaskOut]
    history: list[DecisionOut]
    """Committed submissions, oldest first."""
    events: list[EventOut]
    """The case's activity (S2-29): created first, then each stage run's start and end and each
    submission, oldest first. No values: only what, which stage or task, who and when."""


def _row(row: cases.CaseRow) -> dict[str, Any]:
    return {**row.__dict__, "stages": [s.__dict__ for s in row.stages]}


@routes.get(
    "/cases",
    responses={
        200: {"headers": {"X-Truncated": {"description": "`true`: more than 500 matched."}}}
    },
)
async def list_cases(
    ctx: ClientCtx,
    uid: Viewer,
    response: Response,
    flow: str | None = None,
    status: Literal["open", "completed", "closed"] | None = None,
) -> list[CaseRow]:
    """Every case of the client (newest first, up to 500) with its stage states. Under a preview
    token (#42): made-up cases of the draft's flows, one per stage."""
    if isinstance(uid, Preview):
        release = await preview.draft_release(ctx)
        return [CaseRow(**_row(r)) for r in preview.list_cases(release, uid, flow, status)]
    found, truncated = await cases.list_cases(ctx, uid, flow, status)
    if truncated:
        response.headers["X-Truncated"] = "true"
    return [CaseRow(**_row(r)) for r in found]


@routes.get("/cases/{code}")
async def get_case(code: str, ctx: ClientCtx, uid: Viewer) -> CaseDetail:
    """One case: its stages with times, values by section, open tasks, decisions and activity."""
    if isinstance(uid, Preview):
        detail = preview.get_case(await preview.draft_release(ctx), uid, code)
    else:
        detail = await cases.get_case(ctx, uid, code)
    return CaseDetail(
        **_row(detail.row),
        sections=[s.__dict__ for s in detail.sections],
        tasks=[t.__dict__ for t in detail.open_tasks],
        history=[d.__dict__ for d in detail.history],
        events=[e.__dict__ for e in detail.events],
    )


class FieldChangeOut(_Model):
    field: str
    label: str
    at: datetime
    old: JsonValue | None
    """The value before (raw JSON); null for the first."""
    new: JsonValue | None
    by: UUID | None
    by_name: str | None
    step: str | None
    """The task def key of the step that made the change."""
    step_name: str | None
    source: Literal["start", "submission", "reassign", "correction", "engine"]


class FieldHistoryOut(_Model):
    entries: list[FieldChangeOut]
    """Newest first, at most 500."""


@routes.get("/cases/{code}/history")
async def get_history(
    code: str, ctx: ClientCtx, uid: Viewer, field: str | None = None
) -> FieldHistoryOut:
    """Who changed `field`, from what and when; without `field`, every field the user can see,
    merged by time. 404 out of the user's scope, 403 for a field hidden from them."""
    if isinstance(uid, Preview):
        return FieldHistoryOut(entries=[])
    found = await field_history.history(ctx, uid, code, field)
    return FieldHistoryOut(entries=[FieldChangeOut(**e.__dict__) for e in found])
