"""`/app/cases` and `/app/tasks` (#26): the HTTP side of `zm_api.tasks`."""

from collections.abc import Mapping
from datetime import date, datetime
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import Header, Query, Response
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from zm_api import (
    approvals,
    business_codes,
    corrections,
    delegation,
    preview,
    reassign,
    returned,
    rework,
    sending,
    step_drafts,
    taken,
    tasks,
    uniques,
)
from zm_api import missing_details as missing
from zm_api.context import ClientCtx, Preview, UserId, Viewer, client_router
from zm_api.errors import BadRequest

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
    due: datetime | None = None
    """When the task is due (its SLA); null without one."""
    assignee_name: str | None = None
    """Who holds it, by name (S3-34)."""
    priority: int = 50
    """25 low, 50 normal, 75 high, 100 urgent: the step's own, else its case's (issue 558)."""
    follow_up: datetime | None = None
    """Until when the holder put it aside; null: no follow-up."""
    item: str | None = None
    """The item the task is for inside a for-each block (a store, a vendor); null outside one."""
    kind: Literal["step", "missing_details", "missing_approval"] = "step"
    """`missing_details` (issue 424): a request for details a release requires of a moved case; `id`
    is the request's (`GET /app/missing-details/{id}`), not a task's. `missing_approval` (issue
    844): an approval the case's step was done without; opened and sent as a task, by its `id`."""
    release_version: int | None = None
    """A missing-details request's: the release that asked for them."""
    business_code: str | None = None
    """The case's business code (issue 482), e.g. its CA code, beside `case_code`; null until it is
    filled, or when the user may not see that field."""
    decision: bool = False
    """It is a decision: an approval, or a step with two buttons or more to pick from."""
    on_hold: bool = False
    """Its case is on hold: the step can't be submitted until it resumes."""
    held: bool = False
    """Someone has it whom I may not know (issue 712): no `assignee` then."""
    sending: Literal["waiting", "begun"] | None = None
    """I submitted it, and it is saved but not at the next step yet (issue 747): `waiting` for its
    turn, when I can still take it back to change it, or `begun`."""


class FormOut(_Model):
    form_schema: dict[str, Any] = Field(alias="schema")
    """JSON Schema 2020-12 for the submission, without sections hidden from this user."""
    layout: list[dict[str, Any]]


class ApprovalLinkOut(_Model):
    name: str
    """Who approves, in words: "Legal L2", "One level above the initiator", a field's label."""
    department: str | None = None
    department_name: str | None = None
    level: int | None = None
    """Set for a fixed department level approver only (issue 217)."""
    status: Literal["approved", "pending", "sent_back", "rejected", "skipped"]
    """This approver's decision in the current round (a send back starts a new one)."""
    by: UUID | None = None
    by_name: str | None = None
    at: datetime | None = None


class ReasonOut(_Model):
    id: str
    label: str


class SendBackTargetOut(_Model):
    task_id: str
    name: str


class ApprovalOut(_Model):
    """On an approval step (#52): the chain's progress, the reject reasons and where Send back
    can go. With one target the outcome is `send_back`; with several, `send_back__<task_id>`."""

    chain: list[ApprovalLinkOut]
    reasons: list[ReasonOut]
    send_back_targets: list[SendBackTargetOut]


class ClashOut(_Model):
    """A unique value of this case (issue 481) another case held first, on a rule that warns."""

    label: str
    """The rule's name, e.g. "CA code"."""
    message: str
    """Names the other case only when the user may see it."""
    accepted_by: str | None = None
    accepted_reason: str | None = None
    accepted_at: datetime | None = None
    """Null: whoever approves this step must accept it, with a reason."""


class TaskDetail(_Model):
    task: TaskItem
    case: CaseOut
    editable: bool
    """False when the user may only read the task: someone else's the flow's policy shows them."""
    read_only_reason: str | None = None
    """Why a step the user is a candidate for is read-only to them: separation of duties."""
    can_release: bool = False
    """The user holds the step and is kept from doing it (`read_only_reason`): they can still give
    it back to its group."""
    form: FormOut
    show: dict[str, Any]
    """Read-only values from earlier steps, by field key."""
    show_labels: dict[str, str]
    """The label of each field `show` may hold, from the release."""
    show_types: dict[str, str]
    """The type of each field `show` may hold, from the release: how its value reads (a currency
    with ₹, issue 338)."""
    show_units: dict[str, str]
    """The unit of each measured field `show` may hold, from the release: "1,200 sq ft", issue
    339. A field without one is left out."""
    prefill: dict[str, Any] = {}
    """Starting values for the form (#53): a line_items field with `x-zm-seed-from` gets the
    rows the case recorded for that field, when the user may see it, and one with
    `x-zm-default-from` that field's latest value (issue 475). Over them, on a step that came
    back, its earlier answers (issue 474), and over those the ones saved since; a locked field
    (`readOnly` in the form) always has the other field's value."""
    given: dict[str, Any] = {}
    """The latest values of the earlier steps' fields that the form's formulas (issue 475) and
    limits (issue 480) read, those the user may see: the form computes and checks with them. On a
    step that asks for a field a rule needs (issue 492), those that limit that field."""
    approval: ApprovalOut | None = None
    """Only on an approval step (#52)."""
    clashes: list[ClashOut] = []
    """On an approval step only: approving needs `clash_reason` while one isn't accepted."""
    delegation: "DelegationOut | None" = None
    """The colleague asked about this step and their answers, for whoever asked or was asked
    (S3-34); the form is prefilled from the answers."""
    seen: dict[str, int] = {}
    """What the form's fields held as it was opened (issue 477), to send back with the submit. A
    field with no value yet is left out, and so is one whose answer here was typed before someone
    saved the case's: the form doesn't show theirs, so submitting asks. `*` stands for the fields
    hidden from the user, all at once: it changes when any of them is saved, and says no more."""
    watched: "dict[str, WatchedOut | None]" = {}
    """The case's newest value of each field on the page, null without one: a later read that has
    another row says a value changed under an open page. A decision sends the ids back."""
    draft: "StepDraftOut | None" = None
    """The answers saved for this step so far (issue 478), when the user may know of them; the form
    is prefilled from them."""
    earlier: "EarlierOut | None" = None
    """On a step that came back (issue 474): the submission its form opens with. On an approval
    step: what was submitted the round before, to compare."""
    returned: "ReturnedOut | None" = None
    """Who sent the step back (issue 474), when it was a person."""
    saving: bool = False
    """True while an earlier step's details are still being saved (issue 446): the step waits for
    them (`editable` is false and `read_only_reason` says so), instead of a form missing them."""


class SubmitIn(_Model):
    values: dict[str, Any] = {}
    outcome: str | None = None
    """One of the task's outcome ids, when it has outcomes."""
    comment: str | None = None
    reason: str | None = None
    """A rejection's reason id, when the approval lists reasons (#52): required then, and only
    with `reject`."""
    clash_reason: Annotated[
        str | None, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)
    ] = None
    """Why another case may hold the same value too (issue 481): to approve a case with a clash."""
    draft_version: int | None = None
    """The version of the step's draft the form shows, 0 without one (issue 478): 409
    `draft_changed` when newer answers were saved since. Left out: not compared."""
    seen: dict[str, int] | None = None
    """The task detail's `seen` as the form was opened (issue 477): 409 `value_changed`, with both
    values in `changed`, when this would replace a value saved since; sent again with each one's
    `seen`, it replaces it. A field hidden from the user is never in `changed`: when only such a one
    was saved since, a plain 409. Left out: not compared."""
    watched: dict[str, int | None] | None = None
    """On a decision (`task.decision`), the row (`id`) of each value in the task detail's `watched`
    as the page shows it, null for one with no value: 409 `shown_changed` when one the decision goes
    by is another now. Left out: not compared."""
    replace_reason: Annotated[
        str | None, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)
    ] = None
    """Why this replaces an answer another person gave while this step was open, needed where
    `changed` says `needs_reason` (issue 644)."""


class WatchedOut(_Model):
    """The case's newest value of a field on the page: which row it is, and who saved it when."""

    id: int
    at: datetime
    by_name: str | None
    value: Any = None
    """Only of one that is in neither `show` nor `given`: a field this form fills, or what a locked
    one takes its value from. People by name."""


class DelegationOut(_Model):
    by_name: str
    """The colleague asked."""
    values: dict[str, Any] | None
    """What they filled in; null until they answer."""
    resolved_at: datetime | None
    fields: list[str] | None = None
    """The fields they were asked for (issue 554); null: any."""
    kind: str = "ask"
    """`away`: a cover, who does the whole step, its decision too; else asked to help."""
    filled: list[str] = []
    """The labels of what they filled in."""
    missing: list[str] = []
    """Once they answered: the labels of the fields the step still needs before its submit."""


class EarlierOut(_Model):
    by_name: str
    """Who submitted it."""
    at: datetime
    latest: bool = False
    """The form opens with the case's latest values instead (`on_return`)."""
    form: FormOut | None = None
    """Only on an approval step: the approved step's form as this user sees it, to draw `values`
    read-only."""
    values: dict[str, Any] = {}
    """Only with `form`: people by name, without what is hidden from this user."""


class ReturnedOut(_Model):
    by_name: str
    at: datetime
    comment: str | None
    """What they wrote, as the case's history shows it."""


class SavedFieldOut(_Model):
    by: UUID | None
    """Null, as every name here, when I may not know who has the step (issue 712)."""
    by_name: str | None
    at: datetime


class DraftFileOut(_Model):
    id: UUID
    """For `GET /app/files/{id}/download`."""
    field: str
    name: str
    uploaded_by_name: str | None


class StepDraftOut(_Model):
    version: int
    """Send it with the next save; another save in between makes that one 409."""
    visible: bool
    """False: answers are saved, and taking the step shows them."""
    saved_at: datetime | None
    saved_by_name: str | None
    fields: dict[str, SavedFieldOut]
    """Who saved each field last, and when."""
    files: list[DraftFileOut]
    """The draft's uploads nobody has submitted yet."""


class StepDraftIn(_Model):
    values: dict[str, Any]
    """The fields that changed since the last save; null clears one. A field left out keeps what was
    saved."""
    version: int = Field(ge=0)
    """The draft's version this save is based on; 0 when nothing was saved yet."""
    seen: dict[str, int] | None = None
    """The task detail's `seen` as the form was opened (issue 477): kept with these answers, so the
    form opened again still tells a value someone else saved before this save."""


def _draft_out(found: step_drafts.Shown) -> StepDraftOut:
    return StepDraftOut(
        version=found.version,
        visible=found.visible,
        saved_at=found.saved_at,
        saved_by_name=found.saved_by_name,
        fields={
            k: SavedFieldOut(by=f.by, by_name=f.by_name, at=f.at)
            for k, f in (found.fields or {}).items()
        },
        files=[DraftFileOut(**f.__dict__) for f in found.files],
    )


class SubmitOut(_Model):
    submission_id: UUID | None
    """Null when a colleague's answer went back to the step's owner (`resolved`)."""
    status: Literal["pending", "completed", "committed", "failed", "resolved"]
    """`committed` normally; `pending`/`completed` while a repeated request's first is running.
    `completed` with a 202 (issue 446): the engine took the step; its details are still being
    saved. `pending` with a 202: it is saved and still on its way to the engine."""
    case_id: UUID | None
    release_version: int | None
    message: str | None = None
    """With a 202: what to tell the submitter."""


class PersonOut(_Model):
    id: UUID
    name: str
    email: str
    """Tells two people of the same name apart."""


class PeopleOut(_Model):
    department: str | None
    """Whose active members may be picked, by name: a department, or each department and role
    the field lists ("Design or CFO"); null when anyone active may, or by region alone. With
    `people` empty, nobody there can be picked yet."""
    people: list[PersonOut]
    """By name."""
    waits_for: str | None = None
    """The label of the field that says the case's region, while it is empty and the list needs
    it: people limited to the case's region are left out until it is filled."""


def _task(item: tasks.TaskItem) -> TaskItem:
    return TaskItem(**item.__dict__)


@routes.post(
    "/cases",
    status_code=201,
    responses={200: {"model": CaseOut, "description": "A repeat: the case its key started"}},
)
async def start_case(
    body: CaseIn,
    ctx: ClientCtx,
    uid: UserId,
    response: Response,
    idempotency_key: Annotated[
        str | None, Header(alias="Idempotency-Key", min_length=1, max_length=200)
    ] = None,
) -> CaseOut:
    """Start a case of one of the workflow's flows, with its start form's values. With an
    `Idempotency-Key` (one per opened form, kept across retries), sending it again returns the
    case the first request started, 200 instead of 201; the same key for another flow is 409."""
    case, started = await tasks.start_case(ctx, uid, body.flow, body.values, idempotency_key)
    if not started:
        response.status_code = 200
    return CaseOut(**case.__dict__)


@routes.get("/tasks")
async def list_tasks(
    ctx: ClientCtx,
    uid: Viewer,
    scope: Literal["mine", "team"] = "mine",
    flow: str | None = None,
    case: str | None = None,
) -> list[TaskItem]:
    """`mine`: the user's tasks and their groups' unclaimed ones. `team`: the others' steps each
    flow's policy lets them see on the cases they see, by default every task of the departments
    they are level 2 or above in; 403 for someone no policy names. `flow` and `case` (a
    case code) narrow the list. Under a preview token (#42): the draft's tasks for the role, on
    made-up cases."""
    if isinstance(uid, Preview):
        view = await preview.open_view(ctx, uid)
        return [_task(t) for t in preview.list_tasks(view, scope, flow, case)]
    found = await sending.marked(ctx, uid, await tasks.list_tasks(ctx, uid, scope, flow, case))
    return [_task(t) for t in await business_codes.on_tasks(ctx, uid, found)]


class TakenOut(_Model):
    task_id: str
    name: str
    item: str | None
    """The item it is for inside a for-each block; null outside one."""
    case_code: str
    flow: str
    stage: str | None
    by_name: str | None
    """Who has it; null when the user may not see who."""


@routes.get("/tasks/taken")
async def taken_steps(ctx: ClientCtx, uid: Viewer, case: str | None = None) -> list[TakenOut]:
    """Open steps someone else has now, as "Taken by <name>" (issue 500): those the user held
    before and, with `case` (a case code they see), those offered to them. A status only, as the
    flow's `taken_visible_to` allows: it opens nothing the user couldn't open."""
    if isinstance(uid, Preview):
        found = preview.taken_steps(await preview.open_view(ctx, uid), case)
    else:
        found = await taken.find(ctx, uid, case)
    return [TakenOut(**t.__dict__) for t in found]


@routes.get("/tasks/{task_id}")
async def get_task(task_id: str, ctx: ClientCtx, uid: Viewer) -> TaskDetail:
    """One task with its case, its form as this user sees it, and the values it shows."""
    made_up = None
    if isinstance(uid, Preview):
        view, made_up = preview.open_task(await preview.open_view(ctx, uid), task_id)
    else:
        view = await tasks.open_task(ctx, uid, task_id)  # 404 outside the user's scope (#56)
    # issue 446: an earlier step's values aren't written yet: the step waits for them
    saving = made_up is None and view.editable and await tasks.unsaved(ctx, view.case.id, task_id)
    # issue 550: what its stage relied on was reopened
    paused = (
        await rework.paused(ctx, view.case, view.release.workflow, view.form_key)
        if made_up is None and view.editable
        else None
    )
    item = (
        view.item if isinstance(uid, Preview) else (await sending.marked(ctx, uid, [view.item]))[0]
    )
    editable = view.editable and not saving and paused is None and item.sending is None
    # the task's release's rules and the active one's (#56), read once with the task
    hidden = (
        view.hidden
        if made_up is None
        else tasks.hidden_fields(view.release.workflow, view.me.levels)
    )
    unsure = hidden | tasks.each_filled(view.release.workflow, view.form_key)
    page = tasks.on_page(view, hidden)
    fields, reads = page.shows, page.reads
    defs = view.release.workflow.get("fields", {})
    guarded = tasks.guarded_fields(view) if made_up is None and editable else []
    rows: dict[str, Any] = {}
    show = made_up or {}
    watched: dict[str, WatchedOut | None] = {}
    if made_up is None:
        # read first, and all at once: what the page shows is from one moment, and whatever is saved
        # from here on is newer
        asked = sorted({*fields, *page.judged, *guarded})
        rows, values = await tasks.newest_named(ctx, view.case.id, asked, defs)
        show = {k: v for k, v in values.items() if k in fields}
        show |= await tasks.table_people(ctx, view, fields)
        fills = {*guarded} - view.hidden
        drawn = show.keys() | reads
        watched = {
            k: WatchedOut(
                id=r.id,
                at=r.at,
                by_name=r.by_name,
                value=values[k] if k in fills or k not in drawn else None,
            )
            if (r := rows.get(k)) is not None
            else None
            for k in sorted({*page.judged} | fills)
        }
        if view.entries is not None:
            watched[tasks.UNNAMED] = WatchedOut(id=view.entries, at=view.item.created, by_name=None)
    seeds = {
        k: p["x-zm-seed-from"]
        for k, p in view.form["schema"].get("properties", {}).items()
        if p.get("x-zm-seed-from") and p["x-zm-seed-from"] not in hidden
    }
    prefill: dict[str, Any] = {}
    held = [rows[k] for k in guarded if k in rows]
    given = {k: rows[k].value for k in sorted(reads & rows.keys())}
    locked: dict[str, Any] = {}
    needs = {*seeds.values(), *tasks.starts_from(view.form)}
    if needs and made_up is None:
        async with ctx.db.connect() as conn:
            found = await tasks.latest_values(conn, view.case.id, sorted(needs))
        if returned.on_return(view) == "empty":  # not with what this step was given before
            found = {k: v for k, v in found.items() if k not in view.form["schema"]["properties"]}
        prefill = {k: found[src] for k, src in seeds.items() if isinstance(found.get(src), list)}
        opens, locked = tasks.starting(view.form, found, unsure)
        prefill |= opens
    asked = draft = None
    came = returned.Returned()
    if made_up is None:
        came = await returned.for_view(ctx, uid, view)
        prefill |= came.answers
        asked = await delegation.for_task(ctx, uid, view.task["id"])
        if asked is not None and asked.values:
            props = view.form["schema"].get("properties", {})
            prefill |= {k: v for k, v in asked.values.items() if k in props and k not in hidden}
        draft = await step_drafts.for_view(ctx, uid, view)
        if draft is not None:  # issue 478: over both, a cleared field stays cleared
            prefill = {k: v for k, v in (prefill | draft.values).items() if v is not None}
        prefill |= locked  # issue 475: over whatever was saved or answered before
        if not view.editable or (draft is not None and not draft.visible):  # read-only: by name
            prefill = await returned.named(ctx, view, prefill)
    limits = await tasks.asked_limits(ctx, view) if made_up is None else {}
    # an answer the form opens with that isn't the case's newest (an earlier round's, a
    # colleague's, a saved draft's) was given before it, or the form would hide the newer one
    typed = {k: came.earlier.at for k in came.answers} if came.earlier else {}
    if asked is not None and asked.values and asked.resolved_at is not None:
        typed |= dict.fromkeys(asked.values, asked.resolved_at)
    saved = (draft.fields or {}) if draft is not None else {}
    known = tasks.known(view, held) if guarded else {}
    seen = {}
    for r in held:
        if prefill.get(r.field) == r.value or (
            saved[r.field].saw(known[r.field], r.at)
            if r.field in saved
            else r.field not in typed or r.at <= typed[r.field]
        ):
            seen[r.field] = r.id
        elif r.field in view.hidden:  # it can't be shown the newer one to choose: typed anew
            prefill.pop(r.field, None)
    secret = view.hidden.intersection(guarded)
    seen = {k: v for k, v in seen.items() if k not in secret}
    if secret:
        seen[tasks.UNNAMED] = known[min(secret)]
    # the form key is the step id (`zm:<id>`; preview tasks carry only that)
    step = approvals.step_of(view.release.workflow, view.form_key)
    form = tasks.with_locked(view.form, locked)
    approval = None
    if step is not None:
        wf = view.release.workflow
        # issue 218: inside a for-each the chain has one step, this open one, and the decisions
        # of the same id are other items'
        each = tasks.for_each_field(wf, view.form_key) is not None
        decided = [] if made_up is not None or each else await tasks.decisions(ctx, view.case.id)
        approval = ApprovalOut(
            chain=[
                ApprovalLinkOut(**link.__dict__)
                for link in approvals.chain(
                    step,
                    decided,
                    {d["key"]: d["name"] for d in wf["org"]["departments"]},
                    tasks.field_labels(wf, wf.get("fields", {})),
                    view.form_key,
                )
            ],
            reasons=[ReasonOut(**r) for r in step.reasons],
            send_back_targets=[SendBackTargetOut(**t) for t in step.targets()],
        )
    clashes = []
    if step is not None and made_up is None and view.unique and isinstance(uid, UUID):
        clashes = [
            ClashOut(
                label=c.label,
                message=c.message,
                accepted_by=c.accepted_by,
                accepted_reason=c.accepted_reason,
                accepted_at=c.accepted_at,
            )
            for c in await uniques.clashes_for(ctx, uid, view.unique, view.case.id)
        ]
    kept_from = view.read_only_reason is not None and not saving and paused is None
    drawable = list(dict.fromkeys([*fields, *page.judged]))  # a change of any is told by its name
    return TaskDetail(
        task=_task(item),
        case=CaseOut(**view.case.__dict__),
        editable=editable,
        read_only_reason=tasks.SENDING
        if item.sending
        else tasks.UNSAVED
        if saving
        else paused or view.read_only_reason,
        # one assigned from a field has no group to go back to
        can_release=kept_from
        and view.task.get("assignee") == str(uid)
        and await reassign.goes_back_to(ctx, view.task["id"], lambda: reassign.kept_from(ctx, view))
        is not None,
        form=FormOut(**(uniques.marked(form, view.unique) if editable else form)),
        show=show,
        show_labels=tasks.field_labels(view.release.workflow, drawable),
        show_types=tasks.field_types(view.release.workflow, drawable),
        show_units=tasks.field_units(view.release.workflow, drawable),
        prefill=prefill,
        given=given | {k: v for k, v in limits.items() if k not in hidden},
        approval=approval,
        clashes=clashes,
        seen=seen,
        watched=watched,
        delegation=_delegation_out(asked, view, prefill) if asked is not None else None,
        draft=_draft_out(draft) if draft is not None else None,
        earlier=EarlierOut(**came.earlier.__dict__) if came.earlier else None,
        returned=ReturnedOut(**came.by.__dict__) if came.by else None,
        saving=saving,
    )


def _delegation_out(
    asked: delegation.Delegation, view: tasks.TaskView, prefill: Mapping[str, Any]
) -> DelegationOut:
    props = view.form["schema"].get("properties", {})
    done = asked.resolved_at is not None and asked.values is not None
    return DelegationOut(
        **asked.__dict__,
        filled=[p.get("title") or k for k, p in props.items() if k in (asked.values or {})],
        missing=tasks.still_missing(view.form, prefill) if done else [],
    )


@routes.get("/fields/{field}/people")
async def people_to_pick(
    field: str,
    ctx: ClientCtx,
    uid: UserId,
    task_id: str | None = None,
    flow: str | None = None,
    missing_details: UUID | None = None,
    case_code: str | None = None,
    typed: Annotated[list[str] | None, Query()] = None,
) -> PeopleOut:
    """Who may be picked for a `user` field, by name: on an open task the user may submit
    (`task_id`, by the task's own release), on the start form of a flow they may start (`flow`),
    in a request for missing details asked of them (`missing_details`), or as a correction of a
    case's value they may correct (`case_code`); send exactly one. Those the field's `pick_from`
    names; without one the active members of the department of the earliest stage, in the flow's
    order, that holds a step the field assigns, or anyone active when it assigns none.
    `typed` (`<field>:<value>`, repeated) is what the form holds now of the fields that say the
    case's region: a region field's option (empty when cleared), or a lookup's pick.
    Any other task, flow or field: 404."""
    if [task_id, flow, missing_details, case_code].count(None) != 3:
        raise BadRequest("Send exactly one of task_id, flow, missing_details and case_code")
    now = {k: v for k, _, v in (x.partition(":") for x in typed or [])}
    if task_id is not None:
        found = await tasks.people_for_task(ctx, uid, task_id, field, now)
    elif flow is not None:
        found = await tasks.people_for_start(ctx, uid, flow, field, now)
    elif missing_details is not None:
        found = await missing.people(ctx, uid, missing_details, field, now)
    else:
        found = await corrections.people(ctx, uid, str(case_code), field)
    return PeopleOut(
        department=found.department,
        people=[PersonOut(id=UUID(p.id), name=p.name, email=p.email) for p in found.people],
        waits_for=found.waits_for,
    )


@routes.patch("/tasks/{task_id}/draft")
async def save_draft(task_id: str, body: StepDraftIn, ctx: ClientCtx, uid: UserId) -> StepDraftOut:
    """Save the answers of the step I hold, as far as they go: they stay with the step whoever
    holds it next, and count for nothing until it is submitted. Only the changed fields, with the
    `version` last read: 409 `draft_changed` when someone saved in between (read the task again),
    409 while nobody or someone else holds the step."""
    return _draft_out(
        await step_drafts.save(ctx, uid, task_id, body.values, body.version, body.seen)
    )


@routes.post("/tasks/{task_id}/submit")
async def submit_task(
    task_id: str,
    body: SubmitIn,
    ctx: ClientCtx,
    uid: UserId,
    response: Response,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> SubmitOut:
    """Submit a task. Send a fresh `Idempotency-Key` per submission; repeating a key returns the
    first result instead of submitting again, so keep the key until an answer comes. 202 with
    `pending` when it is saved and takes longer than a few seconds to send: if it can't be sent
    after all, the answers are the step's draft again and the sender gets a notice (issue 747). 202
    "Taken; its details are being saved" when the
    engine took the step but its values aren't written yet (issue 446); 409 "The previous step's
    details are still being saved" while another step of the case is in that state."""
    if not idempotency_key or len(idempotency_key) > 200:
        raise BadRequest("Send an Idempotency-Key header (up to 200 characters)")
    resolved = await delegation.submit_as_delegate(
        ctx,
        uid,
        task_id,
        body.values,
        comment=body.comment,
        seen=body.seen,
        key=idempotency_key,
        draft_version=body.draft_version,
    )
    if resolved is not None:  # a colleague's answer: it goes back to the owner, nothing is booked
        return SubmitOut(submission_id=None, status="resolved", case_id=None, release_version=None)
    sub = await tasks.submit(
        ctx,
        uid,
        task_id,
        body.values,
        outcome=body.outcome,
        comment=body.comment,
        reason=body.reason,
        clash_reason=body.clash_reason,
        idempotency_key=idempotency_key,
        draft_version=body.draft_version,
        seen=body.seen,
        watched=body.watched,
        replace_reason=body.replace_reason,
    )
    if sub.status != "pending":  # else `sending` does it, or the worker's `sweep_away`
        await delegation.covered(ctx, uid, task_id)
    # `pending`: saved and still on its way to the engine, or it got no clear answer
    taken = sub.status in ("pending", "completed")
    if taken:
        response.status_code = 202
    return SubmitOut(
        submission_id=sub.id,
        status=sub.status,
        case_id=sub.case_id,
        release_version=sub.release_version,
        message={"pending": tasks.SENDING, "completed": tasks.TAKEN}.get(sub.status),
    )


@routes.post("/tasks/{task_id}/take-back", status_code=204)
async def take_back(task_id: str, ctx: ClientCtx, uid: UserId) -> None:
    """Change a submission of mine that is saved and not sent yet (`sending: "waiting"` on the
    step): its answers are the step's draft again. 409 once it is being sent."""
    await sending.take_back(ctx, uid, task_id)


class ReassignIn(_Model):
    user_id: UUID | None = None
    """Who takes the step: someone who could do it. Leave out with `to_group`."""
    user_ids: list[UUID] | None = Field(default=None, max_length=20)
    """Instead of `user_id`: several people who could do it, only they may take it, and the first
    to take it has it (issue 712). One alone is as `user_id`."""
    to_group: bool | None = None
    """Send the step back to its group (not for a step assigned from a person field)."""
    reason: str | None = None
    """Required unless the flow's policy says otherwise."""
    task_ids: list[str] | None = Field(default=None, max_length=49)
    """Other open steps to move with this one, of this case or another (issue 499). Without it
    only this step moves."""
    later_steps: bool | None = None
    """Also change the person field the steps are assigned from, so the later steps it assigns go
    to them too. Off, the field stays as it is."""

    @model_validator(mode="after")
    def _one_way(self) -> "ReassignIn":
        if self.user_ids and (self.user_id or self.to_group):
            raise ValueError("Give the step to `user_ids`, to `user_id` or `to_group`: only one")
        return self


class NotMovedOut(_Model):
    task_id: str
    name: str
    case_code: str
    reason: str


class ReassignOut(_Model):
    task_id: str
    assignee: UUID | None
    """Null: it went back to its group, or to several people (`offered_to`)."""
    assignee_name: str | None
    offered_to: list[str] = []
    """The names of the several people who may take it now."""
    moved: list[str]
    """Every step that moved, this one first."""
    not_moved: list[NotMovedOut]
    """Steps of other cases that failed after this one had moved, and why."""


class CandidatesOut(PeopleOut):
    holder_name: str | None
    """Who holds the step now, whatever their status; null if nobody does."""
    moves_field: bool
    """True: I may also change who gets the later steps from its person field (`later_steps`)."""
    reason_required: bool = True
    """The flow's policy asks for a reason."""
    has_group: bool = False
    """True: the step can go back to its group."""
    away: dict[UUID, date] = {}
    """Whoever of `people` is away today, and their last day."""
    offered_to: list[str] = []
    """The names of the several people it was given to, while nobody has taken it."""
    holding: bool = False
    """True: I may give it away only because I hold it, so no other step moves with it."""


@routes.get("/tasks/{task_id}/assignee/candidates")
async def reassign_candidates(task_id: str, ctx: ClientCtx, uid: UserId) -> CandidatesOut:
    """Who an open step may be handed to: the people its person field could pick, or those who
    could do it. Whoever the flow's policy lets reassign it (403); one the user can't see is
    404."""
    found = await reassign.candidates(ctx, uid, task_id)
    return CandidatesOut(
        department=found.pickable.department,
        people=[
            PersonOut(id=UUID(p.id), name=p.name, email=p.email) for p in found.pickable.people
        ],
        holder_name=found.holder_name,
        moves_field=found.moves_field,
        reason_required=found.reason_required,
        has_group=found.has_group,
        waits_for=found.pickable.waits_for,
        away={UUID(k): v for k, v in found.away.items()},
        offered_to=found.offered_to,
        holding=found.holding,
    )


@routes.post("/tasks/{task_id}/assignee")
async def reassign_task(task_id: str, body: ReassignIn, ctx: ClientCtx, uid: UserId) -> ReassignOut:
    """Hand an open step to someone else, to several people of whom the first to take it has it
    (`user_ids`), or back to its group (`to_group`): it leaves the
    current person's inbox and the case's activity records who did it and why. Only this step
    moves, and the steps in `task_ids`; `later_steps` also changes the person field it comes from.
    Someone who couldn't do it is 422; access as for the candidates. Each step is checked on its
    own before any moves: if one of several can't, nothing moves and the 422 names it (one I can't
    see is a 404 that names none). Cases then move one by one; `not_moved` lists what a later one
    left behind."""
    done = await reassign.reassign(
        ctx,
        uid,
        task_id,
        body.user_id,
        to_group=bool(body.to_group),
        reason=body.reason,
        others=body.task_ids or [],
        later_steps=bool(body.later_steps),
        several=body.user_ids or [],
    )
    return ReassignOut(
        task_id=done.task_id,
        assignee=UUID(done.assignee) if done.assignee else None,
        assignee_name=done.assignee_name,
        offered_to=done.offered_to,
        moved=done.moved,
        not_moved=[NotMovedOut(**n.__dict__) for n in done.not_moved],
    )


class FollowUpIn(_Model):
    at: datetime | None
    """When the task returns to the holder's Now list: in the future; null clears it."""


@routes.put("/tasks/{task_id}/follow-up")
async def set_follow_up(task_id: str, body: FollowUpIn, ctx: ClientCtx, uid: UserId) -> TaskItem:
    """Put a step I hold aside until `at` (or back with null). 409 "Take it first" when nobody
    holds it and "With <name>" for another person's; 422 for a time that isn't in the future."""
    return _task(await tasks.set_follow_up(ctx, uid, task_id, body.at))


class HeldOut(_Model):
    task_id: str
    assignee: UUID | None
    assignee_name: str | None


@routes.post("/tasks/{task_id}/claim")
async def claim_task(task_id: str, ctx: ClientCtx, uid: UserId) -> HeldOut:
    """Take the step for me; 409 "With <name>" if someone else holds it."""
    done = await delegation.claim(ctx, uid, task_id)
    return HeldOut(
        task_id=done.task_id,
        assignee=UUID(done.assignee) if done.assignee else None,
        assignee_name=done.assignee_name,
    )


@routes.post("/tasks/{task_id}/unclaim")
async def unclaim_task(task_id: str, ctx: ClientCtx, uid: UserId) -> HeldOut:
    """Give the step back to its group: the holder, or someone who may reassign it."""
    done = await delegation.unclaim(ctx, uid, task_id)
    return HeldOut(task_id=done.task_id, assignee=None, assignee_name=None)


class DelegateIn(_Model):
    to: UUID
    reason: str | None = None
    fields: list[str] | None = None
    """The form's fields I need from them (issue 554); none: any."""


@routes.post("/tasks/{task_id}/delegate")
async def delegate_task(task_id: str, body: DelegateIn, ctx: ClientCtx, uid: UserId) -> HeldOut:
    """Ask a colleague to help with the step I hold: they get the task, I stay its owner and
    submit it after their answer."""
    done = await delegation.delegate(ctx, uid, task_id, body.to, body.reason, body.fields or ())
    return HeldOut(
        task_id=done.task_id, assignee=UUID(done.assignee), assignee_name=done.assignee_name
    )


@routes.get("/tasks/{task_id}/colleagues")
async def colleagues(task_id: str, ctx: ClientCtx, uid: UserId) -> list[PersonOut]:
    """Whom I may ask about the step I hold, by name (for an approval step, only those who could
    do it); 403 unless I hold it."""
    found = await delegation.colleagues(ctx, uid, task_id)
    return [PersonOut(id=UUID(p.id), name=p.name, email=p.email) for p in found]


class TeamTaskOut(TaskItem):
    age_hours: int
    """How long the step has been open."""
    can_take: bool = False
    """Nobody holds it and the flow's policy lets me take it (issue 501)."""
    offered_to: list[str] = []
    """Nobody holds it: the names of the several people it was given to (issue 712)."""


@routes.get("/team/tasks")
async def team_tasks(ctx: ClientCtx, uid: UserId) -> list[TeamTaskOut]:
    """Exactly the open steps the flows' policies let me reassign, on the cases I see, with their
    holder, age and stage; 403 for someone below level 2 whom no policy names (issue 501)."""
    found = await delegation.team_tasks(ctx, uid)
    items = await business_codes.on_tasks(ctx, uid, [t.item for t in found])
    return [
        TeamTaskOut(
            **item.__dict__,
            age_hours=t.age_hours,
            can_take=t.can_take,
            offered_to=list(t.offered_to),
        )
        for t, item in zip(found, items, strict=True)
    ]
