"""`GET /app/cases` and `GET /app/cases/{code}` (#91): the HTTP side of `zm_api.cases`."""

from dataclasses import asdict
from datetime import datetime
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import Query, Response
from pydantic import BaseModel, ConfigDict, JsonValue

from zm_api import (
    case_controls,
    case_priority,
    cases,
    comments,
    corrections,
    endings,
    field_history,
    go_on,
    holders,
    hooks,
    overwrite_reviews,
    preview,
    repair,
    start_rules,
)
from zm_api.context import ClientCtx, Preview, UserId, Viewer, client_router
from zm_api.errors import NotFound
from zm_api.triggers import TriggerOut
from zm_schema.models import PriorityLevel

routes = client_router()


class _Model(BaseModel):
    model_config = ConfigDict(use_attribute_docstrings=True)


class StageOut(_Model):
    key: str
    name: str
    department: str
    state: cases.StageState
    """`closed`: the case was closed in this stage, or the close cancelled it while it ran.
    `skipped`: a repair skipped it, or its run_if didn't hold. `rejected`: an approval rejected
    it and ended only this stage (`on_reject: end_stage`); the case goes on."""
    started_at: datetime | None
    ended_at: datetime | None
    via: str | None = None
    """The sub-flow use holding the stage, or None (S3-54)."""
    via_name: str | None = None
    """That sub-flow's name: shown as a group label over its stages."""
    paused_seconds: int = 0
    """How long the case stood still since the stage started, archived (issue 555) or on a hold that
    pauses its clock (issue 521): leave it out of the days in the stage."""
    due_at: datetime | None = None
    """When an open stage is overdue (issue 520): its `sla_days` after it started, on the client's
    working days if it counts those, later by the time the case stood still. Null without one."""
    triggers: list[TriggerOut] | None = None
    """What the stage waits for, each `met`, `open` or `failed` (issue 549): only on the page of an
    open case; null in a list."""
    ended_case: bool | None = None
    """True: the case was closed or rejected by this stage (issue 731). No stage has it when a
    person closed or withdrew the case: it stopped in each `closed` stage that had started."""


class FieldOption(_Model):
    value: str
    label: str


class ReceivableField(_Model):
    key: str
    label: str
    type: str
    """The field's type: what input to show and what value to send."""
    options: list[FieldOption] = []
    """select: the values it may take."""


class ReceivableOut(_Model):
    key: str
    label: str
    fields: list[ReceivableField]
    """The values the event fills, all optional."""


class DepartmentRef(_Model):
    key: str
    name: str


class HolderOut(_Model):
    state: holders.HolderState
    """`taken`: by the person in `name`. `not_taken`: offered to `group`. `hidden`: a field the
    user may not see decides who gets the step, so nothing more is told."""
    departments: list[DepartmentRef]
    """The departments of the levels the step is offered to, else its stage's."""
    user_id: UUID | None = None
    name: str | None = None
    group: str | None = None
    """In words, e.g. "Design · L1" or "Role: Store manager"; null when it is offered to people
    by name."""


class DepartmentStatusOut(_Model):
    department: str
    name: str
    """The department's name."""
    key: str
    label: str


class CaseRow(_Model):
    code: str
    flow: str
    title: str
    """The case's first text start field (e.g. the site's name), else its code."""
    status: Literal["open", "closing", "completed", "rejected", "closed", "withdrawn"]
    stages: list[StageOut]
    fields: dict[str, Any]
    """The case's latest saved values of its start fields and of the fields the live release's
    lists, cards and case headers name (issue 462), without fields hidden from the user's level."""
    open_tasks: int
    my_tasks: int
    created_at: datetime
    release_version: int
    """The release the case started on, which its start values were captured on."""
    status_key: str | None = None
    status_label: str | None = None
    """The main business status, as the flow's `status_from` picks it (S3-33, issue 465); null
    before any."""
    statuses: list[DepartmentStatusOut] = []
    """The last status each department's own work gave the case (issue 465)."""
    on_hold: bool = False
    """The case is on hold (issue 220): its tasks can't be submitted until it resumes."""
    hidden: list[str] = []
    """The fields those pages name that the user may not see on this case, whether or not it has a
    value: show them as hidden, and never search, sort or filter by them."""
    holders: list[HolderOut] = []
    """Who holds the case's open steps, each different holder once (issue 460): a colleague who
    only helps with a step isn't its holder."""
    priority: PriorityLevel | None = None
    """How urgent the case is now (issue 558); null when its flow sets no priority."""
    business_code: str | None = None
    """Its business code (issue 482), e.g. its CA code, to show beside `code`; null until that field
    is filled, or when the user may not see it."""


class FieldOut(_Model):
    key: str
    label: str
    """The label in the release the sections follow: a renamed field shows its new one."""
    type: str | None
    value: Any
    since: int | None
    """Set when the case's release didn't have the field: the release that added it (no value;
    the shell shows "added in vN")."""
    property: dict[str, Any] | None = None
    """The field's JSON-schema property in the case's own release (type, options, bounds), for an
    input of its kind; none for a document or computed field."""
    unit: str | None = None
    """A number or computed field's unit in that release ("1,200 sq ft", issue 339): a computed
    field has no property to carry it."""
    can_correct: bool = False
    """The user may correct this value: `POST /app/cases/{code}/fields/{field}/correct`."""
    named_only: bool | None = None
    """Set when the field is on no form and the user is no client admin: show it only in a block
    whose `sections` names `_other`."""


class SectionOut(_Model):
    key: str
    title: str
    fields: list[FieldOut]


class OpenTaskOut(_Model):
    id: str
    name: str
    stage: str | None
    assignee: str | None
    """Who holds it, never a colleague who only helps with it; null too when a field the user may
    not see decides who gets the step."""
    can_act: bool
    """The user may submit it (else they see it as their department's lead)."""
    can_reassign: bool = False
    """The user may hand it to someone else (S3-12): it is assigned from a person field, and they
    are level 2 in its stage's department. `POST /app/tasks/{id}/assignee`."""
    item: str | None = None
    """The item the task is for inside a for-each block (a store, a vendor); null outside one."""
    can_escalate: bool = False
    """The user may escalate it by hand (issue 248): `POST /app/tasks/{id}/escalate`."""
    kind: Literal["step", "missing_details", "missing_approval"] = "step"
    """`missing_details`: not a step but a request with its own page,
    `/app/missing-details/{id}` (issue 718). `missing_approval` (issue 844) opens as a task."""


class OpenStepOut(_Model):
    """An open step of the case, whoever may act on it (issue 463). Reading its line gives nobody
    the step's form."""

    task: str | None = None
    """Its id in `tasks` when the user has it there; null for anyone else's step."""
    name: str
    item: str | None = None
    """Inside a for-each block, the item it is for; null when the user may not see the list."""
    holder: HolderOut
    own_department: bool
    """It is with a department the user belongs to (one of `holder.departments`)."""
    due: datetime | None = None
    """Its deadline; null without one, or when `due_hidden`."""
    due_hidden: bool = False
    """The deadline is a date field the user may not see."""
    more_time: str | None = None
    """Its task id when the user may give it more time, or ask for it (issue 720)."""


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
    """`stage_closed`: the case was closed in the stage, or the close cut it short. `rejected`
    (issue 552): `task_name` rejected the case; `label` the reason picked, `reason` the comment.
    With no task (issue 546), what `stage` waits for could no longer happen: `reason` says why.
    `deadline_notice` (issue 516): a deadline told `to_name` that `task_name` is still open."""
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
    """`reassigned`: who holds it now. `help_asked`: the colleague asked; `help_answered`: who had
    asked (issue 500). `escalated`: whom it went to, by hand or, with nobody in `by`, by its SLA
    (issue 463); null when a field the user may not see names that person."""
    action: (
        Literal[
            "move",
            "skip",
            "reopen",
            "step",
            "keep",
            "ask",
            "filled",
            "waived",
            "refused",
            "later_steps",
            "handover",
            "by_rule",
            "asked",
            "given",
            "too_late",
        ]
        | None
    ) = None
    """`repaired`: what was done; `stage` is its target. `settled` (issue 367): the owner's choice
    on a move with changed decisions, `keep`, `reopen` (of `stage`) or `ask` for the approvals it
    lacks (issue 844). `details` (issue 424): missing details `filled` in or `waived` (with its
    `reason`), `label` their fields; or a missing approval `refused` or `waived`, `label` its name.
    `reassigned` (issue 499): `later_steps`, its person field changed too. `escalated`: `handover`
    when the SLA, or a person by hand (issue 506), gave the step to `to_name` alone. `priority`:
    `by_rule` when someone gave the case back to its flow's rule. `more_time` (issue 720): `asked`,
    `given`, `refused`, or `too_late` when the step had ended."""
    reason: str | None = None
    """`repaired`, `corrected`: why. `settled`: how the reopen went, once the worker ran it; its
    `label` is the release it moved to."""
    field: str | None = None
    """`corrected`: the field's key and label, and its values (null when hidden from the user).
    `priority` (issue 558): the levels in `old` and `new`; nobody in `by`: a new value changed
    it. `more_time`: the due dates before and after."""
    label: str | None = None
    old: JsonValue | None = None
    new: JsonValue | None = None
    outcome: (
        Literal[
            "approve", "reject", "send_back", "outcome", "end_stage", "reject_case", "close_case"
        ]
        | None
    ) = None
    """`sla_breach`: what the breach did. `outcome`: it pressed the button in `label`. `reason`: the
    one its rule gives."""
    deadline: str | None = None
    """What the system did by itself (`sla_breach`, `deadline_notice`, an `escalated` with nobody in
    `by`): the deadline that caused it, e.g. "30 days after it was due" (issue 516)."""
    connector: Literal["done", "refused", "by_hand"] | None = None
    """`submitted` by a connector's step (issue 245), not a person's form: how it ended."""


class StartingOut(_Model):
    stage: str
    name: str
    stuck: bool = False
    """The stage's start (or `step`) failed every retry: it waits for an admin (issue 261)."""
    step: str | None = None
    """A step inside the running stage that waits for its job, a rule step (issue 261): the
    stage is continuing, not moving to."""


class LinkedCase(_Model):
    id: UUID
    code: str
    step: str
    """The parent's step that opened the child."""
    result: Literal["completed", "rejected", "withdrawn"] | None = None
    """How the child ended; null while it runs."""
    archived: bool = False
    """It is archived (issue 555): in no list, its page still opens."""


class ArchivedState(_Model):
    at: datetime
    by_name: str | None
    """Null: archived by itself, some days after the case ended."""
    reason: str | None


class AutoStart(_Model):
    kind: Literal["date_rule", "schedule"]
    key: str
    """The date rule's key, or the scheduled flow's."""
    label: str
    """What the case header says: the rule key, or "Every <every>"."""


class GoOnOffer(_Model):
    step: str
    name: str
    team: str
    """Who is late: the department, or the role, that does the step."""


class CaseDetail(CaseRow):
    started_from: LinkedCase | None = None
    """The case whose step opened this one (issue 223), with the child's own result."""
    linked: list[LinkedCase] = []
    """The cases this case's steps opened, oldest first."""
    started_automatically: AutoStart | None = None
    """Set when a date rule or a schedule started the case (issue 246), by the system user."""
    can_repair: bool = False
    """The user may repair the case: move it to a stage, skip one, reopen it. `POST
    /app/cases/{code}/repair`."""
    go_on: list[GoOnOffer] = []
    """The late steps the user can let the case go on without now (issue 775): `POST
    /app/cases/{code}/go-on`."""
    can_withdraw: bool = False
    """The user may withdraw the open case: `POST /app/cases/{code}/withdraw` (issue 220)."""
    withdraw_reason_required: bool = False
    can_close: bool = False
    """The user may close the case: `POST /app/cases/{code}/close` (issue 526)."""
    archived: ArchivedState | None = None
    """Set while the case is archived (issue 555): it is in no list, and nothing of it can be done
    until it is restored."""
    junked: bool = False
    """It is in Junk (issue 556): it has to be taken out before it can be restored."""
    can_archive: bool = False
    """The user may archive the case as it is now: `POST /app/cases/{code}/archive`."""
    can_restore: bool = False
    """The user may bring the archived case back: `POST /app/cases/{code}/restore`."""
    can_set_priority: bool = False
    """The user may set how urgent the open case is: `POST /app/cases/{code}/priority` (issue
    558)."""
    priority_by_hand: bool = False
    """Someone set `priority`: the flow's rule doesn't count until they give it back."""
    can_hold: bool = False
    start_rules: bool = False
    """The flow has start rules (issue 394): `GET /app/cases/{code}/start-rules` lists the ones the
    user may use now."""
    """The user may hold the open case, or resume it when `on_hold`: `POST /app/cases/{code}/hold`
    and `/resume`."""
    receivable: list[ReceivableOut] = []
    """Events the user may mark received (issue 244): `POST /app/cases/{code}/events/{key}`. Offered
    while the case is open; 409 there when nothing of it waits for the event now."""
    sections: list[SectionOut]
    """The start form of the newer of the active release and the case's own, as the user sees
    it, filled with the case's values; a removed field shows while the case has a value for it.
    Then what each step filled in, in a section `step.<task id>` (issue 476), a field on two forms
    once. A value whose field none of them places comes last, in the section `_other`: one that is
    on no form at all (a connector or an event wrote it) only for a client admin, or when the case
    page has a `case_fields` block that names `_other`."""
    tasks: list[OpenTaskOut]
    open_steps: list[OpenStepOut] = []
    """Every open step of the case, oldest first, with who holds it and its deadline: for anyone
    who may see the case, under the same field rule as `holders`."""
    overwrites: list[overwrite_reviews.OverwriteOut] = []
    """Answers one person replaced for another although both steps were open, and a rule reads them
    (issue 644): for a client admin and whoever may correct the field, to accept (`POST
    /app/cases/{code}/overwrites/{id}/accept`) or correct. Gone once either is done."""
    history: list[DecisionOut]
    """Committed submissions, oldest first."""
    events: list[EventOut]
    """The case's activity (S2-29): created first, then each stage run's start and end and each
    submission, oldest first. No values: only what, which stage or task, who and when."""
    starting: list[StartingOut] = []
    """Stages the case is moving to (issue 261): the step before them is done, and the engine starts
    them within seconds. Show "Moving to <name>…"; `stuck`, "waiting for an admin"."""


def _row(row: cases.CaseRow) -> dict[str, Any]:
    return {
        **row.__dict__,
        "stages": [s.__dict__ for s in row.stages],
        "holders": [asdict(h) for h in row.holders],
        "statuses": [asdict(s) for s in row.statuses],
    }


def _steps(detail: cases.CaseDetail) -> list[dict[str, Any]]:
    """The open steps' lines, each with its task id only where the user already has the task."""
    listed = {t.id for t in detail.open_tasks}
    out = []
    for s in detail.open_steps:
        line = asdict(s)
        task = line.pop("id")
        line |= {"task": task if task in listed else None}
        out.append({**line, "more_time": task if s.more_time else None})
    return out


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
    status: Literal["open", "closing", "completed", "rejected", "closed", "withdrawn"]
    | None = None,
    status_key: str | None = None,
    status_of: str | None = None,
) -> list[CaseRow]:
    """Every case of the client (newest first, up to 500) with its stage states. `status` is the
    lifecycle; `status_key` a business status of the flow (S3-33): the case's main one, or with
    `status_of` that department's (`*`: any department's, issue 465). Under a preview token (#42):
    mock cases of the draft (S3-42)."""
    if isinstance(uid, Preview):
        view = await preview.open_view(ctx, uid)
        rows = preview.list_cases(view, flow, status, status_key, status_of)
        return [CaseRow(**_row(r)) for r in rows]
    found, truncated = await cases.list_cases(ctx, uid, flow, status, status_key, status_of)
    if truncated:
        response.headers["X-Truncated"] = "true"
    return [CaseRow(**_row(r)) for r in found]


class CaseCodeOut(BaseModel):
    code: str
    """The case code, which its own link has."""


@routes.get("/case-code")
async def find_case(
    code: Annotated[str, Query(min_length=1, max_length=200)], ctx: ClientCtx, uid: Viewer
) -> CaseCodeOut:
    """The case a code names, by its case code or its business code (issue 482), as
    `GET /cases/{code}` finds it: for a code with a `/`, which no path can hold. 404 likewise."""
    if isinstance(uid, Preview):
        return CaseCodeOut(code=preview.get_case(await preview.open_view(ctx, uid), code).row.code)
    return CaseCodeOut(code=(await cases.get_case(ctx, uid, code)).row.code)


@routes.get("/cases/{code}")
async def get_case(code: str, ctx: ClientCtx, uid: Viewer) -> CaseDetail:
    """One case: its stages with times, values by section, open tasks, decisions and activity.
    `code` is its case code, or its business code (issue 482): the answer has the case code."""
    if isinstance(uid, Preview):
        detail = preview.get_case(await preview.open_view(ctx, uid), code)
    else:
        detail = await cases.get_case(ctx, uid, code)
    return CaseDetail(
        **_row(detail.row),
        can_repair=detail.can_repair,
        started_from=None if detail.started_from is None else detail.started_from.__dict__,
        linked=[c.__dict__ for c in detail.linked],
        started_automatically=(
            None if detail.started_automatically is None else detail.started_automatically.__dict__
        ),
        go_on=[g.__dict__ for g in detail.go_on],
        can_withdraw=detail.can_withdraw,
        can_set_priority=detail.can_set_priority,
        priority_by_hand=detail.priority_by_hand,
        withdraw_reason_required=detail.withdraw_reason_required,
        can_close=detail.can_close,
        archived=None if detail.archived is None else detail.archived.__dict__,
        junked=detail.junked,
        can_archive=detail.can_archive,
        can_restore=detail.can_restore,
        can_hold=detail.can_hold,
        start_rules=detail.start_rules,
        receivable=detail.receivable,
        sections=[s.__dict__ for s in detail.sections],
        tasks=[t.__dict__ for t in detail.open_tasks],
        open_steps=_steps(detail),
        overwrites=detail.overwrites,
        history=[d.__dict__ for d in detail.history],
        events=[e.__dict__ for e in detail.events],
        starting=[s.__dict__ for s in detail.starting],
    )


@routes.get("/cases/{code}/repair/steps")
async def get_repair_steps(code: str, ctx: ClientCtx, uid: UserId) -> list[repair.RepairStepOut]:
    """The steps a repair can reopen now, one by one. 403 unless the user may repair the case."""
    return await repair.steps(ctx, uid, "client", code)


@routes.get("/cases/{code}/repair/preview")
async def preview_repair(
    code: str,
    ctx: ClientCtx,
    uid: UserId,
    action: repair.Action,
    stage: str,
    branches: Annotated[list[str] | None, Query()] = None,
    step: str | None = None,
) -> repair.RepairPreviewOut:
    """What a repair would cancel (open tasks) and start, and who is told; changes nothing.
    403 unless the user may repair the case (the flow's `repair_by`), 409 when the case, stage or
    step isn't in a state the action needs."""
    return await repair.preview(ctx, uid, "client", code, action, stage, branches, step)


@routes.post("/cases/{code}/repair")
async def post_repair(
    code: str, body: repair.RepairIn, ctx: ClientCtx, uid: UserId
) -> repair.RepairOut:
    """Move the case to a stage, skip a running stage, reopen one step or reopen a closed case,
    with a reason that the case's activity shows. 422 with the engine's message when it refuses,
    and nothing is recorded."""
    return await repair.repair(ctx, uid, "client", code, body)


@routes.post("/cases/{code}/go-on")
async def post_go_on(code: str, body: go_on.GoOnIn, ctx: ClientCtx, uid: UserId) -> go_on.GoOnOut:
    """Let the case go on without a step that is late (issue 775), with a reason its activity
    shows; the step stays open for its team. 403 unless the step's `go_on_without` names the user,
    409 when the case doesn't wait for the step, is on hold or has ended, or when a later rule,
    assignee or approver needs what the step fills."""
    return await go_on.go_on(ctx, uid, code, body)


@routes.post("/cases/{code}/withdraw")
async def post_withdraw(
    code: str, body: case_controls.WithdrawIn, ctx: ClientCtx, uid: UserId
) -> case_controls.ControlOut:
    """End the case as withdrawn (issue 220): every open task goes. 403 unless the flow's
    `controls.withdraw` admits the user, 422 at `reason` when it needs one, 409 when the case has
    already ended."""
    return await case_controls.withdraw(ctx, uid, code, body)


@routes.post("/cases/{code}/priority")
async def post_priority(
    code: str, body: case_priority.PriorityIn, ctx: ClientCtx, uid: UserId
) -> case_priority.PriorityOut:
    """Set how urgent the case is, with a reason, or give it back to its flow's rule (issue 558).
    403 unless the flow's `priority.set_by` admits the user, 409 when the case has ended or is
    archived, 422 at `level` when it has that level already."""
    return await case_priority.set_level(ctx, uid, code, body)


@routes.get("/cases/{code}/close/preview")
async def preview_close(code: str, ctx: ClientCtx, uid: UserId) -> endings.ClosePreviewOut:
    """What closing the case would do: the open steps that go and the clean-up that would run;
    changes nothing. 403 unless the flow's `controls.close` admits the user, 409 once it ended."""
    return await endings.preview(ctx, uid, "client", code)


@routes.post("/cases/{code}/close")
async def post_close(
    code: str, body: endings.CloseIn, ctx: ClientCtx, uid: UserId
) -> endings.CloseOut:
    """Close the case with a reason (issue 526): every open task goes and it ends as closed, after
    its finished stages' clean-up steps unless they are skipped. 403 unless the live release's
    `controls.close` admits the user, 409 when the case has already ended."""
    return await endings.close(ctx, uid, "client", code, body)


@routes.get("/cases/{code}/start-rules")
async def get_start_rules(code: str, ctx: ClientCtx, uid: UserId) -> list[start_rules.OfferOut]:
    """The flow's start rules (issue 394) the user may use on the case now: an on-demand step and
    where it would open, or a stage that can start before the stages it waits for end."""
    return await start_rules.available(ctx, uid, code)


@routes.post("/cases/{code}/start-rules/{rule}")
async def post_start_rule(
    code: str, rule: str, ctx: ClientCtx, uid: UserId
) -> start_rules.OfferOut:
    """Use a start rule on the case: what it opened, and where. 404 for a rule the case's
    release doesn't have, 403 when it doesn't admit the user, 409 when it can't open now (the
    case is held or ended, the condition doesn't hold, nothing it waits on is pending, the stage
    already started, or the step is open as many times as the rule allows)."""
    return await start_rules.start(ctx, uid, code, rule)


@routes.post("/cases/{code}/hold")
async def post_hold(
    code: str, body: case_controls.HoldIn, ctx: ClientCtx, uid: UserId
) -> case_controls.ControlOut:
    """Put the case on hold: its tasks can't be submitted and its timers wait until it resumes.
    403 unless the flow's `controls.hold` admits the user, 409 when it is on hold or ended."""
    return await case_controls.hold(ctx, uid, code, body)


@routes.post("/cases/{code}/resume")
async def post_resume(
    code: str, body: case_controls.HoldIn, ctx: ClientCtx, uid: UserId
) -> case_controls.ControlOut:
    """Go on with a held case. 403 as hold, 409 when it isn't on hold."""
    return await case_controls.resume(ctx, uid, code, body)


@routes.post("/cases/{code}/events/{key}")
async def post_received(
    code: str, key: str, body: hooks.ReceivedIn, ctx: ClientCtx, uid: UserId
) -> hooks.ReceivedOut:
    """Mark an event from outside received by hand (issue 244): save the values as the user's
    submission and move on whatever of the case waits for it. 403 unless the user is in the
    department of a stage that waits for it, 422 for a value its field refuses, 409 when nothing
    waits for it now."""
    return await hooks.mark_received(ctx, uid, code, key, body)


@routes.get("/cases/{code}/fields/{field}/correct/preview")
async def preview_correction(
    code: str, field: str, ctx: ClientCtx, uid: UserId, value: str
) -> corrections.CorrectionPreviewOut:
    """What correcting the field to `value` (JSON) touches: whether it reaches the engine, and the
    finished stages that already went by the old value. 404 out of the user's scope, 403 unless the
    flow's `correct_by` admits them or for a field hidden from them."""
    return await corrections.preview(
        ctx, uid, "client", code, field, corrections.parse_value(value)
    )


class AcceptIn(BaseModel):
    model_config = ConfigDict(extra="forbid", use_attribute_docstrings=True)

    seen: int
    """The review's `seen`: what the case said when the user looked."""


@routes.post("/cases/{code}/overwrites/{review}/accept", status_code=204)
async def accept_overwrite(
    code: str, review: int, body: AcceptIn, ctx: ClientCtx, uid: UserId
) -> None:
    """What the case says may stand, though one person's answer replaced another's (issue 644). 404
    for a case out of the user's scope, a review that isn't theirs to close, or one that is closed;
    409 when the value changed since they looked."""
    detail = await cases.get_case(ctx, uid, code)
    if all(o.id != review for o in detail.overwrites):
        raise NotFound("Nobody has to look at this any more")
    async with ctx.db.connect() as conn:
        case = (await cases.tasks._cases_by_code(conn, [detail.row.code]))[detail.row.code]
    await overwrite_reviews.accept(ctx, uid, case.id, review, body.seen)


@routes.post("/cases/{code}/fields/{field}/correct")
async def post_correction(
    code: str, field: str, body: corrections.CorrectionIn, ctx: ClientCtx, uid: UserId
) -> corrections.CorrectionOut:
    """Replace the field's value with a reason; the old one stays in its history. 422 with the
    field's error at `value` when it refuses the value, and for a value equal to the current."""
    return await corrections.correct(ctx, uid, "client", code, field, body)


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
    reason: str | None = None
    """A correction's reason."""


class FieldHistoryOut(_Model):
    entries: list[FieldChangeOut]
    """Newest first, at most 500."""


@routes.get("/cases/{code}/history")
async def get_history(
    code: str, ctx: ClientCtx, uid: Viewer, field: str | None = None
) -> FieldHistoryOut:
    """Who changed `field`, from what and when; without `field`, every field the user can see,
    merged by time. 404 out of the user's scope, 403 for a field hidden from them, or on no form
    where the case page doesn't show it to them (`sections`)."""
    if isinstance(uid, Preview):
        return FieldHistoryOut(entries=[])
    found = await field_history.history(ctx, uid, code, field)
    return FieldHistoryOut(entries=[FieldChangeOut(**e.__dict__) for e in found])


@routes.get("/cases/{code}/comments")
async def list_comments(
    code: str, ctx: ClientCtx, uid: UserId, task: str | None = None
) -> list[comments.CommentOut]:
    """The case's comments, case and task ones, oldest first; `task` (an Operaton task id)
    narrows them to that task's. 404 for a case outside the user's scope."""
    return await comments.list_comments(ctx, uid, code, task)


@routes.get("/cases/{code}/comments/people")
async def comment_people(
    code: str, ctx: ClientCtx, uid: UserId, q: str | None = None
) -> list[comments.PersonRef]:
    """Whom a comment on the case may mention: the active people who can see it, by name, at
    most 200; `q` keeps those whose name contains it."""
    return await comments.mentionable(ctx, uid, code, q)


@routes.post("/cases/{code}/comments", status_code=201)
async def post_comment(
    code: str, body: comments.CommentIn, ctx: ClientCtx, uid: UserId
) -> comments.CommentOut:
    """Comment on the case, or on one of its open tasks (`task_id`). Anyone who can see the case
    may; a mention of someone who can't is 422 at `mentions.<i>`."""
    return await comments.post(ctx, uid, code, body)


@routes.patch("/cases/{code}/comments/{comment_id}")
async def edit_comment(
    code: str, comment_id: int, body: comments.CommentEdit, ctx: ClientCtx, uid: UserId
) -> comments.CommentOut:
    """Change a comment's body: its author only, within 15 minutes (else 409)."""
    return await comments.edit(ctx, uid, code, comment_id, body.body)
