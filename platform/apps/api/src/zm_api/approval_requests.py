"""Deciding a missing approval (issue 844): what `missing_approvals` asks for, as a step of My work.

A request opens as a task does, by the id `missing:<request>`: the approval step's own form, with
Approve and Refuse for its buttons, over what its task's answers were. So the task page, its files,
its checks and its separation of duties are the normal ones (`tasks.open_task`, `tasks.submit`).

- **Approve** is saved as the approval step's own submission, one for each time the step was done
  that lacks it, so it counts as that approval wherever one is read. One that takes several people
  stays open until enough have approved.
- **Refuse** needs a comment and never moves the case back: it holds the case until a client admin
  asks again, waives it with a reason, redoes the stage or closes the case.

Who may not decide: whoever did the work or decided another step of it, as for any approval
(`tasks._kept`), whoever filled in a missing detail of it, and whoever approved it already.
"""

import hashlib
import json
import logging
from collections import Counter
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Annotated, Any, Literal, get_args
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator
from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.engine import Row
from sqlalchemy.exc import TimeoutError as PoolTimeout
from sqlalchemy.ext.asyncio import AsyncConnection

from zm_api import (
    approvals,
    barred,
    business_codes,
    case_priority,
    cases,
    corrections,
    escalate,
    handovers,
    holders,
    hooks,
    migration,
    missing_approvals,
    missing_details,
    notifications,
    org_moves,
    overwrite_reviews,
    reassign,
    releases,
    tasks,
    uniques,
)
from zm_api.context import ClientContext, ClientCtx, UserId, client_context
from zm_api.errors import (
    BUSY,
    ApiError,
    Conflict,
    Forbidden,
    NotFound,
    UnprocessableContent,
)
from zm_api.missing_approvals import HOLDS, RUNS, Entry, groups_of, placed, users_of
from zm_api.people import client_admin
from zm_api.recheck import Rule
from zm_api.releases import ReleaseRow
from zm_schema import group_id
from zm_schema.approvals import END, points
from zm_schema.blocks import is_block, sequences, tasks_in
from zm_schema.groups import role_group
from zm_schema.models import Calendar, Weekday, after_keys
from zm_schema.uniques import rules_for

_log = logging.getLogger(__name__)

PREFIX = "missing:"
"""A request's id as a task's."""
APPROVE, REFUSE = "approve", "refuse"
ENDED = {
    "approved": "Already decided: it was approved",
    "refused": "Already decided: it was refused",
    "waived": "Already decided: a client admin let the site go on without it",
    "not_needed": "This approval isn't needed any more",
}
NOT_ASKED = "This approval isn't asked for now"
NEVER_DONE = "Its step was never done: open the site to go back to it, or let it go on without"


def is_one(task_id: str) -> bool:
    return task_id.startswith(PREFIX)


@dataclass(frozen=True)
class Found:
    """A request with the release its case runs on, whose names it is read by."""

    row: Row[Any]
    release: ReleaseRow
    rule: Rule
    asked: list[Entry]
    """Whom it is asked of, each level where the org moves since took it."""

    @property
    def step(self) -> str:
        return self.rule.id

    @property
    def groups(self) -> set[str]:
        return groups_of(self.asked, {})

    @property
    def users(self) -> set[str]:
        return users_of(self.asked)

    def asks(self, groups: Collection[str], users: Collection[str]) -> bool:
        return bool(self.groups & set(groups) or self.users & set(users))


def _rule(workflow: Mapping[str, Any], flow: str, step: str) -> Rule | None:
    """Approval step `step` with its task; None when the release has no such step."""
    found = approvals.step_of(workflow, step)
    stage = tasks.stage_of(workflow, step)
    if found is None or stage is None:
        return None
    return Rule("approval", step, stage["key"], None, found.task)


ASKED = f"(a.closed_at is not null or {RUNS})"
"""Decided, or still asked for: an ended case's live request is there for nobody."""


async def find(conn: AsyncConnection, where: str, params: Mapping[str, Any]) -> list[Found]:
    """The requests of cases not archived that `where` names, the oldest first; without those
    whose step the case's release no longer has (`missing_approvals.settle` closes them)."""
    rows = await missing_approvals._rows(conn, f"({where}) and c.archived_at is null", params)
    if not rows:
        return []
    known = {r.runs_on: await missing_approvals._release(conn, r.runs_on) for r in rows}
    named = await tasks._workflows(conn, {r.release_version for r in rows})
    org = await org_moves._move_releases(conn)
    out = []
    for r in rows:
        release = known[r.runs_on]
        upto = [p for p in org if p[0] <= release.version]
        step = missing_approvals.renamed(
            named[r.release_version], r.step, org_moves.since(upto, r.release_version)
        )
        if (rule := _rule(release.workflow, r.flow, step)) is not None:
            out.append(Found(r, release, rule, placed(r.asked, org, r.release_version)))
    return out


async def _one(conn: AsyncConnection, request: UUID | str) -> Found:
    try:
        found = await find(conn, f"a.id = :id and {ASKED}", {"id": UUID(str(request))})
    except ValueError:
        found = []
    if not found:
        raise NotFound("No such task")
    return found[0]


# --- as a task ----------------------------------------------------------------------------------


def item_label(found: Found, item: str | None) -> str | None:
    """The entry a run is of, in words: an option's label, a row's own, else its place."""
    if item is None:
        return None
    workflow = found.release.workflow
    field = tasks.for_each_field(workflow, found.rule.item["id"])
    options = (workflow.get("fields", {}).get(field) or {}).get("options") or []
    if (label := {o["id"]: o["label"] for o in options}.get(item)) is not None:
        return str(label)
    if not item.startswith(("{", "[")):
        return item
    n = next((i for i, r in enumerate(found.row.runs) if r["item"] == item), 0)
    return f"Entry {n + 1}"


def _item(found: Found, priority: int, on_hold: bool) -> tasks.TaskItem:
    r, runs = found.row, found.row.runs
    alone = runs[0]["item"] if len(runs) == 1 else None
    return tasks.TaskItem(
        id=f"{PREFIX}{r.id}",
        name=missing_approvals.title(found.release.workflow, found.rule),
        flow=r.flow,
        case_code=r.code,
        stage=found.rule.stage,
        created=r.opened_at,
        assignee=None,
        form_key=f"zm:{found.step}",
        priority=priority,
        item=item_label(found, alone),
        item_key=alone,
        kind="missing_approval",
        release_version=r.release_version,
        decision=True,
        on_hold=on_hold,
    )


async def _as_items(conn: AsyncConnection, found: list[Found]) -> list[tasks.TaskItem]:
    cases = await tasks._cases_by_code(conn, {f.row.code for f in found})
    workflows = {f.release.version: f.release.workflow for f in found}
    levels = await case_priority.levels(conn, cases.values(), workflows)
    held = await hooks.held(conn, [c.id for c in cases.values()])
    return [
        _item(
            f,
            case_priority.for_step(levels.get(f.row.case_id), 50, sets_own=False),
            f.row.case_id in held,
        )
        for f in found
    ]


STUCK = (
    "(a.log -> -1 ->> 'at')::timestamptz < now() - interval '1 hour' and exists"
    " (select from operaton.act_ru_execution e join operaton.act_ru_execution p"
    " on p.id_ = e.proc_inst_id_ where p.business_key_ = c.code and e.act_id_ like 'hold%')"
)
"""The site waits, and for an hour nobody could be asked: it can't be read."""


async def items(
    ctx: ClientContext,
    groups: Iterable[str],
    users: Iterable[str],
    flow: str | None = None,
    case: str | None = None,
) -> list[tasks.TaskItem]:
    """The requests asked of `users` or of anyone of `groups`, for an inbox."""
    groups, users = set(groups), set(users)
    async with ctx.db.connect() as conn:
        found = await find(
            conn,
            f"a.status = 'open' and {RUNS} and (cast(:flow as text) is null or a.flow = :flow)"
            " and (cast(:case as text) is null or c.code = :case)",
            {"flow": flow, "case": case},
        )
        mine = [f for f in found if f.asks(groups, users)]
        return await _as_items(conn, mine) if mine else []


def _form(form: Mapping[str, Any], step: str, several: bool) -> dict[str, Any]:
    """The approval step's form with the two answers a request takes. A refusal says why, and of
    several entries which."""
    outcome, comment = f"{step}_outcome", f"{step}_comment"
    schema = dict(form["schema"])
    props = dict(schema["properties"])
    labels = {o["id"]: o["label"] for o in props[outcome].get("x-zm-options", [])}
    props[outcome] = {
        **props[outcome],
        "enum": [APPROVE, REFUSE],
        "x-zm-options": [
            {"id": APPROVE, "label": labels.get(APPROVE, "Approve")},
            {"id": REFUSE, "label": "Refuse"},
        ],
    }
    if several:
        props[comment] = {
            **props[comment],
            "description": "If you refuse, say which entry is wrong and why",
        }
    schema["properties"] = props
    schema["if"] = {"properties": {outcome: {"enum": [REFUSE]}}, "required": [outcome]}
    schema["then"] = {
        "properties": {comment: {"minLength": 1, "pattern": r"\S"}},
        "required": [comment],
    }
    return {**form, "schema": schema}


@dataclass(frozen=True)
class Standing:
    """What one person may do about a request."""

    runs: list[dict[str, Any]]
    """The runs they can still approve."""
    why_not: str | None
    with_reason: bool = False
    """They did the work and nobody else can decide it, which the approval allows (issue 503)."""


async def standing(ctx: ClientContext, found: Found, case: tasks.Case, user: UUID) -> Standing:
    workflow = found.release.workflow
    kept, decided = await missing_approvals.kept_from(
        ctx, case, workflow, found.step, found.row.runs
    )
    left = [r for r, by in zip(found.row.runs, decided, strict=True) if user not in by]
    if user not in kept:
        return Standing(left, None if left else tasks.ALREADY_DECIDED)
    could = missing_approvals.able(await reassign.people(ctx), found.groups, found.users)
    if not could <= kept.union(*([set.intersection(*decided)] if decided else [])):
        return Standing(left, tasks.bar_reason(workflow, found.step))
    if left and found.rule.item["approval"].get("if_all_barred") == barred.ALLOW:
        return Standing(left, None, with_reason=True)
    return Standing(left, f"{barred.WHY}. {barred.ASK_ADMIN}")


def _entries(runs: list[dict[str, Any]]) -> int:
    """The entries asked about and the answers each was done with, as one number."""
    of = json.dumps(sorted([str(r["submission"]), str(r["item"])] for r in runs))
    return int(hashlib.sha256(of.encode()).hexdigest()[:12], 16)  # exact in a browser's number


def _asked_at(row: Row[Any]) -> str:
    """When it was last opened for an answer, as an engine's task has it: one of several approvers
    deciding leaves it open, and doesn't count."""
    at = str(row.opened_at.isoformat())
    was = None
    for entry in row.log:
        if entry["status"] == "open" != was:
            at = entry["at"]
        was = entry["status"]
    return at


async def _view(ctx: ClientContext, found: Found, user_id: UUID) -> tuple[tasks.TaskView, Standing]:
    """The request as the task page shows it, for someone it is asked of."""
    release, step = found.release, found.step
    async with ctx.db.connect() as conn:
        me = await tasks.person(conn, user_id)
        if not found.asks(me.groups, {str(user_id)}):
            raise NotFound("No such task")  # never 403, so ids don't leak
        case = (await tasks._cases_by_code(conn, [found.row.code]))[found.row.code]
        active = await releases.active_release(conn)
        [item] = await _as_items(conn, [found])
    may = await standing(ctx, found, case, user_id)
    editable = may.why_not is None
    newly = tasks.hidden_fields(active.workflow, me.levels) if active is not None else set()
    form = tasks.visible_form(release.forms[step], me.levels, () if editable else newly)
    form = tasks.binding(form, release.workflow.get("fields", {}), case.started_version)
    form = await tasks.documents_asked(ctx, form, case.id)
    form = _form(form, step, len(found.row.runs) > 1)
    if may.with_reason:
        form = barred.with_reason(form, step)
    task = {
        "id": item.id,
        "name": item.name,
        "taskDefinitionKey": step,
        "created": _asked_at(found.row),
        "processInstanceId": case.process_instance_id,
        "assignee": None,
        "suspended": item.on_hold,
    }
    view = tasks.TaskView(
        item,
        task,
        case,
        release,
        me,
        editable,
        step,
        form,
        frozenset(newly | tasks.hidden_fields(release.workflow, me.levels)),
        None,
        may.why_not,
        tuple(rules_for(active.workflow, case.flow)) if active is not None else (),
        own_work=may.with_reason,
        entries=_entries(found.row.runs),
    )
    return view, may


async def open_task(ctx: ClientContext, user_id: UUID, task_id: str) -> tasks.TaskView:
    """`tasks.open_task` for a request: 404 for anyone it isn't asked of, and once it is decided."""
    async with ctx.db.connect() as conn:
        found = await _one(conn, task_id.removeprefix(PREFIX))
    view, _ = await _view(ctx, found, user_id)
    if found.row.status != "open":
        raise NotFound("No such task")
    return view


# --- deciding -----------------------------------------------------------------------------------


def _refuse_ended(row: Row[Any]) -> None:
    if row.status != "open":
        raise Conflict(ENDED.get(row.status, NOT_ASKED))


async def _repeated(
    conn: AsyncConnection, user_id: UUID, task_id: str, key: str
) -> tasks.Submission | None:
    """What was answered before with `key`, whatever became of the request since."""
    prior = await tasks._submission(conn, "idempotency_key = :v", key)
    if prior is not None and (
        prior.submitted_by != user_id or not prior.operaton_task_id.startswith(f"{task_id}:")
    ):
        raise Conflict("This Idempotency-Key was used for another submission")
    if prior is not None:
        return prior
    refused = await conn.execute(
        text(
            "select a.id, a.case_id, a.step, a.release_version, x ->> 'text' as said"
            " from app.missing_approvals a cross join jsonb_array_elements(a.log) x"
            " where a.id::text = :id and x ->> 'key' = :key and x ->> 'by' = :me"
        ),
        {"id": task_id.removeprefix(PREFIX), "key": key, "me": str(user_id)},
    )
    if (r := refused.first()) is None:
        return None
    return _refusal(r, r.step, r.release_version, user_id, task_id, r.said, key)


def _refusal(
    request: Row[Any],
    step: str,
    version: int,
    user_id: UUID,
    task_id: str,
    comment: str | None,
    key: str,
) -> tasks.Submission:
    """What a refusal answers with: it is kept on the request, and is no approval of the step."""
    return tasks.Submission(
        request.id,
        request.case_id,
        task_id,
        step,
        version,
        {},
        REFUSE,
        comment,
        "committed",
        0,
        user_id,
        key,
    )


async def _still_open(conn: AsyncConnection, found: Found) -> Row[Any]:
    """The request as it is now, held to the end of the transaction; 409 once it was decided."""
    await tasks.hold_unarchived(conn, found.row.case_id)
    row = (
        await conn.execute(
            text("select * from app.missing_approvals where id = :id for update"),
            {"id": found.row.id},
        )
    ).one()
    _refuse_ended(row)
    return row


async def submit(
    ctx: ClientContext,
    user_id: UUID,
    task_id: str,
    values: Mapping[str, Any],
    *,
    outcome: str | None,
    comment: str | None,
    clash_reason: str | None,
    idempotency_key: str,
    seen: Mapping[str, int] | None,
    watched: Mapping[str, int | None] | None,
    replace_reason: str | None,
) -> tasks.Submission:
    """`tasks.submit` for a request: 404 as `open_task`, 409 once someone decided it, 403 for
    whoever may not. What fails changes nothing."""
    request = task_id.removeprefix(PREFIX)
    async with ctx.db.connect() as conn:
        if (prior := await _repeated(conn, user_id, task_id, idempotency_key)) is not None:
            return prior
        found = await _one(conn, request)
    view, _ = await _view(ctx, found, user_id)
    async with (
        reassign.moving(ctx, view.case.id, in_line=reassign.SUBMIT_IN_LINE) as held,
        uniques.reserving(held, view.case.id),
    ):
        within = handovers.on(ctx, held)
        async with within.db.connect() as conn:
            if (prior := await _repeated(conn, user_id, task_id, idempotency_key)) is not None:
                return prior  # sent twice at once: the other had the lock first
            found = await _one(conn, request)
        _refuse_ended(found.row)
        view, may = await _view(within, found, user_id)
        if view.item.on_hold:
            raise Conflict("The case is on hold")
        if may.why_not is not None:
            raise Forbidden(may.why_not)
        await tasks.refuse_if_unsaved(within, view.case.id, task_id)
        merged, outcome, comment, uploads = await tasks.check(
            within, view, user_id, values, outcome, comment, None
        )
        if outcome == REFUSE:
            async with within.db.begin() as conn:
                row = await _still_open(conn, found)
                if watched is not None:
                    await tasks.refuse_if_outdated(conn, view, watched)
                await missing_approvals._put(
                    conn, row, "refused", by=user_id, said=comment or "", key=idempotency_key
                )
            version = found.release.version
            sub = _refusal(row, found.step, version, user_id, task_id, comment, idempotency_key)
        else:
            sub = await _approve(
                within,
                found,
                view,
                may,
                user_id,
                merged,
                comment,
                uploads,
                clash_reason,
                idempotency_key,
                seen,
                watched,
                replace_reason,
            )
    await missing_approvals.after(ctx, view.case)
    return sub


async def _approve(
    ctx: ClientContext,
    found: Found,
    view: tasks.TaskView,
    may: Standing,
    user_id: UUID,
    values: dict[str, Any],
    comment: str | None,
    uploads: list[str],
    clash_reason: str | None,
    key: str,
    seen: Mapping[str, int] | None,
    watched: Mapping[str, int | None] | None,
    replace_reason: str | None,
) -> tasks.Submission:
    """Within the case's lock: what may refuse it, then the engine, then the record of it."""
    case, release, step = view.case, found.release, found.step
    await missing_details.refuse_if_owed(ctx, case, release, found.rule.item["id"], view.hidden)
    flow = tasks._flow(release.workflow, case.flow) or {}
    await tasks.field_managers(ctx, flow, values)  # 422 when someone has no manager to go to
    accepting = await tasks._clashes_to_accept(ctx, view, APPROVE, clash_reason)
    asked = view.form["schema"].get("properties", {})
    async with ctx.db.connect() as conn:
        values = await tasks.follow(conn, case, step, values, release, asked)
    names = tasks.flow_routing_names(release.routing_vars, flow)
    said = {**values, f"{step}_outcome": APPROVE, f"{step}_comment": comment}
    done = corrections._Done()
    async with uniques.said(ctx, user_id, values):
        async with ctx.db.begin() as conn:
            await _still_open(conn, found)
            replaced = await overwrite_reviews.check(conn, view, values, seen, replace_reason)
            if watched is not None:
                await tasks.refuse_if_outdated(conn, view, watched)
            await tasks._hold(conn, uploads)
            await uniques.claim(conn, case.id, values)
        sent = tasks.routing_values(
            names,
            await tasks.groups_too(ctx, release.workflow, said, (step, user_id)),
            encode=tasks.encodes_lists(release.workflow),
            counts=tasks.count_names(release.workflow),
        )
        by = (step, user_id)
        sent |= await migration.read_ahead(ctx, case.id, release.version, said, by)
        try:
            if sent:  # no transaction is open meanwhile
                await corrections._send(ctx, case.code, sent, done)
            async with ctx.db.begin() as conn:
                row = await _still_open(conn, found)
                await tasks._hold(conn, uploads)
                first = None
                for n, run in enumerate(may.runs):
                    sub = await _record(
                        conn,
                        found,
                        user_id,
                        run["item"],
                        {} if n else values,
                        comment,
                        f"{key}:{n}" if n else key,
                    )
                    first = first or sub
                assert first is not None
                await tasks._insert_values(conn, case.id, values, release.version, first.id)
                await replaced.saved(conn, first.id)
                await tasks._version_files(conn, case.id, values)
                await uniques.settle(conn, case.id)
                if accepting and clash_reason is not None:
                    await uniques.accept(conn, accepting, user_id, clash_reason, first.id)
                mine = {(r["submission"], r["item"]) for r in may.runs}
                left = [
                    {**r, "need": r["need"] - ((r["submission"], r["item"]) in mine)}
                    for r in row.runs
                ]
                left = [r for r in left if r["need"] > 0]
                status: missing_approvals.Status = "open" if left else "approved"
                await missing_approvals._put(
                    conn, row, status, by=user_id, said=comment or "", runs=left or row.runs
                )
                return first
        except BaseException:
            await corrections._undo(ctx, done)
            raise


async def _record(
    conn: AsyncConnection,
    found: Found,
    user_id: UUID,
    item: str | None,
    values: dict[str, Any],
    comment: str | None,
    key: str,
) -> tasks.Submission:
    row = (
        (
            await conn.execute(
                text(
                    "insert into app.submissions (case_id, task_def_key, operaton_task_id,"
                    " form_key, release_version, values, outcome, comment, submitted_by,"
                    " idempotency_key, item, status) values (:case, :step, :tid, :step, :v, :vals,"
                    " :o, :c, :by, :key, :item, 'committed')"
                    f" returning {tasks._SUB_COLUMNS}"
                ).bindparams(bindparam("vals", type_=JSONB)),
                {
                    "case": found.row.case_id,
                    "step": found.step,
                    # one live submission per task id, and several people may approve one request
                    "tid": f"{PREFIX}{found.row.id}:{uuid4()}",
                    "v": found.release.version,
                    "vals": values,
                    "o": APPROVE,
                    "c": comment,
                    "by": user_id,
                    "key": key,
                    "item": item,
                },
            )
        )
        .mappings()
        .one()
    )
    return tasks.Submission(**row)


# --- the client admin ---------------------------------------------------------------------------

MANY = 100
"""How many sites one answer is for, at most."""


class _Model(BaseModel):
    model_config = ConfigDict(use_attribute_docstrings=True)


class _In(BaseModel):
    model_config = ConfigDict(extra="forbid", use_attribute_docstrings=True)


Ids = Annotated[list[UUID], Field(min_length=1, max_length=MANY)]


class ApproverIn(_In):
    """One level of a department, a role, or a person."""

    department: str | None = None
    level: Annotated[int, Field(ge=1, le=20)] | None = None
    region: str | None = None
    """Only the department's people of this region."""
    role: str | None = None
    user: UUID | None = None

    @model_validator(mode="after")
    def _one(self) -> "ApproverIn":
        if (self.department is None) != (self.level is None):
            raise ValueError("name a department with one of its levels")
        if [self.department, self.role, self.user].count(None) != 2:
            raise ValueError("name a department level, a role or a person")
        if self.region is not None and self.department is None:
            raise ValueError("a region goes with a department")
        return self


class AskApprovalsIn(_In):
    ids: Ids
    to: ApproverIn | None = None
    """Null: whoever the release asks."""


class WaiveApprovalsIn(_In):
    ids: Ids
    reason: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
    """Shown on the case."""


class ApprovalAnsweredOut(_Model):
    id: UUID
    case_code: str | None
    problem: str | None
    """Why nothing changed for this site; null: it is done."""


class MissedOut(_Model):
    """One time the step was done without the approval."""

    label: str | None
    """The item it was done for; null: the step is done once."""
    need: int
    """How many approvals it still lacks."""
    by_name: str | None
    at: datetime | None
    values: dict[str, Any]
    """Its answers, read-only, by field; those the reader may see."""


class ApprovalSaidOut(_Model):
    status: str
    at: datetime
    by_name: str | None
    text: str


class MissingApprovalOut(_Model):
    id: UUID
    case_code: str
    business_code: str | None = None
    flow: str
    stage: str
    step: str
    """The approval's step id: what a release added once is one of these for every site."""
    name: str
    """The step and who approves it, e.g. "Agreement check: Legal L3 approval"."""
    why: str
    """Why the site lacks it."""
    release_version: int
    """The release that asks for it."""
    status: str
    """`to_choose`, `open`, `refused`, `paused` (the flow comes to the step again and asks) and
    `watching` (whether it is needed can't be told yet); closed: `approved`, `waived`,
    `not_needed`."""
    asked: list[str]
    """Whom it is asked of, in words; those the release names while nobody was chosen."""
    chosen: bool
    """A client admin chose them, instead of those the release names."""
    waits_before: list[str]
    """The stages the site can't start without it; it can't end without it either."""
    since: datetime
    entries: list[MissedOut]
    labels: dict[str, str]
    types: dict[str, str]
    units: dict[str, str]
    log: list[ApprovalSaidOut]
    """What was said and done about it, oldest first."""
    owed: str | None = None
    """The details of the step that are missing too, and of whom they are asked: it can be refused
    meanwhile, not approved. Null: none, or not read (a list)."""


Cause = Literal["to_choose", "refused", "nobody", "late", "stuck"]


class MissingApprovalAttention(_Model):
    request: MissingApprovalOut
    cause: Cause
    """`nobody`: no active person may decide it; `late`: open more than five working days; `stuck`:
    the case waits for it, and what it lacks can't be read."""
    working_days: int
    now: list[str]
    """The stages the case is in, by name; empty: it only waits."""


class ApproverOut(_Model):
    id: UUID
    name: str
    email: str
    why_not: str | None
    """Why they can't be asked; null: they can."""


class ApproverGroupOut(_Model):
    """A level or a role someone who may decide holds."""

    department: str | None = None
    level: int | None = None
    role: str | None = None
    label: str
    people: int
    """How many of its people may decide for every site chosen."""


class ApproverChoicesOut(_Model):
    groups: list[ApproverGroupOut]
    people: list[ApproverOut]


def _asked_words(found: Found, names: Mapping[str, str], hidden: Collection[str] = ()) -> list[str]:
    """Whom it is asked of; to someone who may not see the fields `hidden`, only the department when
    one of those names the approver. Whom a client admin chose, no field tells."""
    workflow = found.release.workflow
    flow = tasks._flow(workflow, found.row.flow) or {}
    if not found.row.chosen and holders.offer_is_secret(workflow, flow, found.step, hidden):
        home = missing_approvals._department(workflow, found.rule.stage)
        return [d["name"] for d in workflow["org"]["departments"] if d["key"] == home]
    said = [escalate.group_label(found.release.workflow, g) for g in sorted(found.groups)]
    return said + [names.get(u, tasks.UNKNOWN_PERSON) for u in sorted(found.users)]


class StageWaitsOut(_Model):
    """A stage that can't start without the approval."""

    stage: str
    name: str
    after: list[str]
    """The stages that lead to it: whoever works there is told before they send."""


def _points(found: Found) -> dict[str, list[str]]:
    """Where a case on its release waits, and for which approval steps."""
    workflow = found.release.workflow
    raw = next((f for f in workflow["flows"] if f["key"] == found.row.flow), None)
    return points(workflow, raw) if raw is not None else {}


def _stages(found: Found) -> list[dict[str, Any]]:
    flow = tasks._flow(found.release.workflow, found.row.flow)
    return list(flow["stages"]) if flow else []


def _places(found: Found) -> dict[str, tuple[str, list[str], list[dict[str, Any]]]]:
    """What a waiting point can be before, by its key: the name, the stages that lead to it, and the
    stages it opens. It is a stage, or a use of a sub-flow, which opens with its first stages."""
    stages = _stages(found)
    flow = next((f for f in found.release.workflow["flows"] if f["key"] == found.row.flow), None)

    def leads(entry: Mapping[str, Any]) -> list[str]:
        keys = after_keys(entry.get("after", []))
        return [x for k in keys for x in [s["key"] for s in stages if s["via"] == k] or [k]]

    out = {s["key"]: (s["name"], leads(s), [s]) for s in stages}
    for use in flow["stages"] if flow else []:
        inner = [s for s in stages if s["via"] == use["key"]]
        if inner:
            first = [s for s in inner if not s.get("after")]
            out[use["key"]] = (inner[0]["via_name"], leads(use), first)
    return out


def _waits_before(found: Found) -> list[StageWaitsOut]:
    """The stages that wait for it, by the release the case runs on."""
    need = {p for p, steps in _points(found).items() if found.step in steps}
    return [
        StageWaitsOut(stage=k, name=name, after=after)
        for k, (name, after, _) in _places(found).items()
        if k in need
    ]


async def _stands_at(
    conn: AsyncConnection, codes: Collection[str], node: Literal["hold", "call"] = "hold"
) -> dict[str, set[str]]:
    """Case code → the points it waits at now (a stage's key, or `END`); `call`: the stages it is
    in."""
    at = "^hold(rule)?_" if node == "hold" else "^call_"
    rows = await conn.execute(
        text(
            "select distinct p.business_key_ as code,"
            " regexp_replace(e.act_id_, :at, '') as point"
            " from operaton.act_ru_execution p"
            " join operaton.act_ru_execution e on e.proc_inst_id_ = p.id_"
            " where p.business_key_ = any(:codes) and e.act_id_ ~ :at"
        ),
        {"codes": list(codes), "at": at},
    )
    out: dict[str, set[str]] = {}
    for r in rows:
        out.setdefault(r.code, set()).add(r.point)
    return out


async def _out(
    conn: AsyncConnection,
    found: list[Found],
    hidden: Mapping[int, set[str]],
    answers: bool = True,
) -> list[MissingApprovalOut]:
    """`hidden`: by release, the fields the reader may not see. `answers`: with those given."""
    subs = {r["submission"] for f in found for r in f.row.runs if r["submission"]}
    sent = {
        str(r.id): r
        for r in await conn.execute(
            text(
                "select id, submitted_by, created_at, values from app.submissions"
                " where id = any(cast(:ids as uuid[]))"
            ),
            {"ids": sorted(subs)},
        )
    }
    shown: dict[tuple[UUID, str | None], dict[str, Any]] = {}
    ids: set[UUID] = {r.submitted_by for r in sent.values()}
    for f in found:
        defs = f.release.workflow.get("fields", {})
        shows = f.release.forms[f.step]["schema"].get("x-zm-show", [])
        if tasks.for_each_field(f.release.workflow, f.step):
            # its form leaves the entry's own answers out: it can't tell whose they are
            own = f.release.forms.get(f.rule.item["id"], {}).get("schema", {}).get("properties", {})
            shows = [*shows, *(k for k in own if not defs.get(k, {}).get("hidden"))]
        for run in f.row.runs:
            values = sent[run["submission"]].values if run["submission"] in sent else {}
            kept = {
                k: values[k]
                for k in shows
                if answers and k in values and k not in hidden.get(f.release.version, ())
            }
            shown[f.row.id, run["item"]] = kept
            ids |= tasks.person_ids(defs, kept)
        ids |= {UUID(x["by"]) for x in f.row.log if x.get("by")}
        ids |= {UUID(u) for u in f.users}
    names = await tasks.names_of(conn, ids)
    out = []
    for f in found:
        workflow, r = f.release.workflow, f.row
        defs = workflow.get("fields", {})
        entries = []
        for run in r.runs:
            sub = sent.get(run["submission"])
            entries.append(
                MissedOut(
                    label=item_label(f, run["item"]),
                    need=run["need"],
                    by_name=names.get(str(sub.submitted_by)) if sub else None,
                    at=sub.created_at if sub else None,
                    values=tasks.named(defs, shown[r.id, run["item"]], names),
                )
            )
        fields = {k for e in entries for k in e.values}
        out.append(
            MissingApprovalOut(
                id=r.id,
                case_code=r.code,
                flow=r.flow,
                stage=f.rule.stage,
                step=f.step,
                name=missing_approvals.title(workflow, f.rule),
                why=r.why,
                release_version=r.release_version,
                status=r.status,
                asked=_asked_words(f, names, hidden.get(f.release.version, ())),
                chosen=r.chosen,
                waits_before=[b.name for b in _waits_before(f)],
                since=r.opened_at,
                entries=entries,
                labels=tasks.field_labels(workflow, fields),
                types=tasks.field_types(workflow, fields),
                units=tasks.field_units(workflow, fields),
                log=[
                    ApprovalSaidOut(
                        status=x["status"],
                        at=x["at"],
                        by_name=names.get(x["by"], tasks.UNKNOWN_PERSON) if x.get("by") else None,
                        text=x.get("text") or "",
                    )
                    for x in r.log
                ],
            )
        )
    return out


async def _unseen(
    conn: AsyncConnection, found: Iterable[Found], me: tasks.Person
) -> dict[int, set[str]]:
    """By release, the fields `me` may not see: those it hides, or the active one does."""
    active = await releases.active_release(conn)
    now = tasks.hidden_fields(active.workflow, me.levels) if active is not None else set()
    used = {f.release.version: f.release.workflow for f in found}
    return {v: now | tasks.hidden_fields(w, me.levels) for v, w in used.items()}


async def view(ctx: ClientContext, user_id: UUID, request: UUID) -> MissingApprovalOut:
    """A request for whoever it is asked of, or a client admin; 404 for anyone else."""
    async with ctx.db.connect() as conn:
        found = await _one(conn, request)
        me = await tasks.person(conn, user_id)
        if not found.asks(me.groups, {str(user_id)}) and not await _is_admin(conn, user_id):
            raise NotFound("No such request")
        unseen = await _unseen(conn, [found], me)
        [out] = await _out(conn, [found], unseen)
        case = (await tasks._cases_by_code(conn, [out.case_code]))[out.case_code]
    codes = await business_codes.seen_by(ctx, user_id, {(out.case_code, out.flow)})
    hidden = unseen[found.release.version]
    owed = await missing_details.owed(ctx, case, found.release, found.rule.item["id"], hidden)
    return out.model_copy(
        update={
            "business_code": codes.get(out.case_code),
            "owed": owed if out.status in HOLDS else None,
        }
    )


class CaseApprovalOut(_Model):
    """A missing approval as the case's page and the steps before a stage that waits show it."""

    id: UUID
    name: str
    status: str
    """As `MissingApprovalOut.status`."""
    asked: list[str]
    since: datetime
    """When it was last asked, refused or waived."""
    waits_before: list[StageWaitsOut]
    waiting: list[str]
    """Where the case stands and waits for it now: a stage's name, or "Finish"."""
    by_name: str | None
    """Who refused or waived it, and why."""
    text: str


FINISH = "Finish"


async def of_case(ctx: ClientContext, user_id: UUID, code: str) -> list[CaseApprovalOut]:
    """What the case misses and what was waived, for anyone who may see it; 404 otherwise. The live
    ones first."""
    async with ctx.db.connect() as conn:
        case = (await tasks._cases_by_code(conn, [code])).get(code)
        me = await tasks.person(conn, user_id)
    if case is None or not await cases.visible(ctx, user_id, case, me.levels):
        raise NotFound("No such case")
    async with ctx.db.connect() as conn:
        told = f"a.status = 'waived' or a.status <> 'watching' and a.closed_at is null and {RUNS}"
        found = await find(conn, f"a.case_id = :c and ({told})", {"c": case.id})
        stands = (await _stands_at(conn, [code])).get(code, set()) if found else set()
        ids = {UUID(u) for f in found for u in f.users}
        ids |= {UUID(f.row.log[-1]["by"]) for f in found if f.row.log[-1].get("by")}
        names = await tasks.names_of(conn, ids)
        unseen = await _unseen(conn, found, me)
    out = []
    for f in sorted(found, key=lambda f: f.row.closed_at is not None):
        need = {p for p, steps in _points(f).items() if f.step in steps}
        places = _places(f)
        last = f.row.log[-1]
        out.append(
            CaseApprovalOut(
                id=f.row.id,
                name=missing_approvals.title(f.release.workflow, f.rule),
                status=f.row.status,
                asked=_asked_words(f, names, unseen[f.release.version]),
                since=last["at"],
                waits_before=_waits_before(f),
                waiting=[places[p][0] if p in places else FINISH for p in sorted(stands & need)]
                if f.row.status in HOLDS
                else [],
                by_name=names.get(last["by"], tasks.UNKNOWN_PERSON) if last.get("by") else None,
                text=last.get("text") or "",
            )
        )
    return out


class WaitingStepOut(_Model):
    """A step that is next for the reader and hasn't opened: its case waits for an approval."""

    case_code: str
    business_code: str | None = None
    flow: str
    stage: str
    step: str
    """The names of the stage that waits and of its first step that would be the reader's."""
    needs: list[str]
    """The approvals it waits for."""
    asked: list[str]
    """Whom they are asked of; empty: a client admin is to say."""
    since: datetime


def _first_steps(items: Iterable[Mapping[str, Any]]) -> list[str]:
    """The steps a list of items opens with: the first, or the first of each lane or branch."""
    first = next(iter(items), None)
    if first is None:
        return []
    if is_block(first):
        return [t for lane in sequences(dict(first)) for t in _first_steps(lane)]
    return [first["id"]]


async def waiting(ctx: ClientContext, user_id: UUID) -> list[WaitingStepOut]:
    """What would be in the reader's inbox if its case didn't wait for an approval it missed: shown
    locked, with whom it waits for. The longest-waiting first."""
    async with ctx.db.connect() as conn:
        found = await find(conn, f"a.status = any(:holds) and {RUNS}", {"holds": list(HOLDS)})
        stands = await _stands_at(conn, {f.row.code for f in found}) if found else {}
        found = [f for f in found if stands.get(f.row.code, set()) - {END}]
        if not found:
            return []
        me = await tasks.person(conn, user_id)
        known = await missing_approvals.records(
            conn, [f.row.case_id for f in found], found[0].release.workflow
        )
        names = await tasks.names_of(conn, {UUID(u) for f in found for u in f.users})
        unseen = await _unseen(conn, found, me)
    out: dict[tuple[str, str], WaitingStepOut] = {}
    for f in found:
        need = {p for p, steps in _points(f).items() if f.step in steps}
        mine = known[f.row.case_id]
        for key, (place, _, opens) in _places(f).items():
            if key not in need & stands[f.row.code]:
                continue
            asked = f.row.status in ("open", "paused")  # else a client admin is to say what next
            said = _asked_words(f, names, unseen[f.release.version]) if asked else []
            if card := out.get((f.row.code, key)):
                card.needs.append(missing_approvals.title(f.release.workflow, f.rule))
                card.asked.extend(x for x in said if x not in card.asked)
                continue
            first = {t: s for s in opens for t in _first_steps(tasks.stage_steps(s))}
            for step, s in first.items():
                who = missing_details.asked(
                    f.release.workflow, f.row.flow, step, mine.rec.values, mine.created_by, None
                )
                if not (who.groups & me.groups or str(user_id) in who.users):
                    continue
                out[f.row.code, key] = WaitingStepOut(
                    case_code=f.row.code,
                    flow=f.row.flow,
                    stage=place,
                    step=next(t["name"] for t in tasks_in(s["tasks"]) if t["id"] == step),
                    needs=[missing_approvals.title(f.release.workflow, f.rule)],
                    asked=said,
                    since=f.row.log[-1]["at"],
                )
                break
    codes = await business_codes.seen_by(
        ctx, user_id, {(c.case_code, c.flow) for c in out.values()}
    )
    return [c.model_copy(update={"business_code": codes.get(c.case_code)}) for c in out.values()]


async def _is_admin(conn: AsyncConnection, user_id: UUID) -> bool:
    found = await conn.execute(
        text("select is_client_admin from app.users where id = :u"), {"u": user_id}
    )
    return bool(found.scalar_one_or_none())


async def attention(
    ctx: ClientContext, now: datetime | None = None, reader: UUID | None = None
) -> list[MissingApprovalAttention]:
    """What a client admin has to do something about: whom to ask, what was refused, what nobody
    may decide, and what waits for more than five working days. The oldest first."""
    async with ctx.db.connect() as conn:
        asked = "a.status in ('to_choose', 'open', 'refused')"
        found = await find(conn, f"({asked} or a.status = 'paused' and {STUCK}) and {RUNS}", {})
        if not found:
            return []
        live = await releases.active_release(conn)
        holidays = {
            d
            for (d,) in await conn.execute(
                text("select date from app.holidays where region is null")
            )
        }
        cases = await tasks._cases_by_code(conn, {f.row.code for f in found})
        # whose answers they are is for the request's own page: none are listed
        unseen = await _unseen(conn, found, await tasks.person(conn, reader)) if reader else {}
        said = await _out(conn, found, unseen, answers=False)
        runs = await _stands_at(conn, set(cases), "call")
    past = await missing_approvals.pasts(ctx, {f.row.case_id for f in found})
    workflow = live.workflow if live is not None else found[0].release.workflow
    cal = Calendar.model_validate(workflow.get("org", {}).get("calendar") or {})
    zone = ZoneInfo(cal.timezone)
    today = (now or datetime.now(UTC)).astimezone(zone).date()
    off = {get_args(Weekday).index(d) for d in cal.weekly_off}
    everyone = await reassign.people(ctx)
    out = []
    for f, request in zip(found, said, strict=True):
        asked_at = datetime.fromisoformat(f.row.log[-1]["at"]).astimezone(zone).date()
        days = missing_details.working_days(asked_at, today, off, holidays)
        cause: Cause
        if f.row.status == "paused":
            cause = "stuck"
        elif f.row.status != "open":
            cause = f.row.status
        elif not await _someone(ctx, f, cases[f.row.code], everyone, past[f.row.case_id]):
            cause = "nobody"
        elif days > missing_details.LATE_AFTER:
            cause = "late"
        else:
            continue
        here = runs.get(f.row.code, set())
        now_in = [s["name"] for s in _stages(f) if s["key"] in here]
        out.append(
            MissingApprovalAttention(request=request, cause=cause, working_days=days, now=now_in)
        )
    return out


async def announce(ctx: ClientContext) -> Counter[str]:
    """The worker's pass: one event a day per approval and cause, on its longest-waiting case, for
    the client admins' bell and mail (`attention.announce`)."""
    from zm_api.attention import STUCK as KIND  # the other causes, told the same way

    causes: dict[tuple[str, str], list[MissingApprovalAttention]] = {}
    for a in await attention(ctx):
        causes.setdefault((a.request.step, a.cause), []).append(a)
    counts: Counter[str] = Counter()
    day = datetime.now(UTC).date().isoformat()
    async with ctx.db.connect() as conn:
        codes = {f[0].request.case_code for f in causes.values()}
        cases = await tasks._cases_by_code(conn, codes) if codes else {}
    async with ctx.db.begin() as conn:
        for (step, cause), sites in causes.items():
            first = sites[0].request
            payload = {"kind": "approval", "cause": cause, "stage": first.stage}
            payload |= {"step": first.name, "cases": len({a.request.case_code for a in sites})}
            dedupe = json.dumps([KIND, "approval", step, cause, day])
            case = cases[first.case_code]
            if await notifications.emit(conn, KIND, case.id, dedupe, payload=payload):
                counts[KIND] += 1
    return counts


async def _someone(
    ctx: ClientContext,
    found: Found,
    case: tasks.Case,
    everyone: reassign.Everyone,
    past: missing_approvals.Past,
) -> bool:
    """Whether an active person it is asked of may decide it."""
    could = missing_approvals.able(everyone, found.groups, found.users)
    if not could:
        return False
    kept, decided = await missing_approvals.kept_from(
        ctx, case, found.release.workflow, found.step, found.row.runs, past
    )
    done = set.intersection(*decided) if decided else set()
    allowed = found.rule.item["approval"].get("if_all_barred") == barred.ALLOW
    return bool(could - kept - done or allowed and could - done)


async def _each(ctx: ClientContext, ids: Collection[UUID]) -> list[tuple[Found, tasks.Case]]:
    async with ctx.db.connect() as conn:
        found = await find(conn, f"a.id = any(:ids) and {ASKED}", {"ids": list(ids)})
        cases = await tasks._cases_by_code(conn, {f.row.code for f in found})
    return [(f, cases[f.row.code]) for f in found]


async def _why_not(
    ctx: ClientContext,
    found: Found,
    case: tasks.Case,
    everyone: reassign.Everyone,
    past: missing_approvals.Past | None = None,
    *,
    named: bool = False,
) -> dict[UUID, str]:
    """Why each active person can't be asked about this site; none for who can. `named`: it is
    asked of whom the release names, so its `if_all_barred` holds; nobody picks who did the work."""
    workflow = found.release.workflow
    kept, decided = await missing_approvals.kept_from(
        ctx, case, workflow, found.step, found.row.runs, past
    )
    done = set.intersection(*decided) if decided else set()
    shows = set(found.release.forms[found.step]["schema"].get("x-zm-show", []))
    allowed = named and found.rule.item["approval"].get("if_all_barred") == barred.ALLOW
    out = {}
    for uid, (_, levels, _, _) in everyone.items():
        if uid in done:
            out[uid] = "They approved it already"
        elif uid in kept and not allowed:
            out[uid] = "They did this work, or approved another step of it"
        elif secret := shows & tasks.hidden_fields(workflow, levels):
            labels = ", ".join(tasks.field_labels(workflow, sorted(secret)).values())
            out[uid] = f"They can't see {labels}, which it is about"
    return out


async def choices(ctx: ClientContext, ids: Collection[UUID]) -> ApproverChoicesOut:
    """Whom a client admin can ask about all of `ids`: levels and roles with someone who may
    decide each, and every active person, with why one can't."""
    everyone = await reassign.people(ctx)
    found = await _each(ctx, ids)
    if not found:
        raise NotFound("No such request")
    past = await missing_approvals.pasts(ctx, {case.id for _, case in found})
    why: dict[UUID, str] = {}
    for f, case in found:
        why = await _why_not(ctx, f, case, everyone, past[case.id]) | why
    groups: dict[str, set[UUID]] = {}
    for uid, (_, levels, roles, regions) in everyone.items():
        for g in tasks.Person(uid, levels, frozenset(roles), regions).groups:
            groups.setdefault(g, set()).add(uid)
    async with ctx.db.connect() as conn:
        live = await releases.active_release(conn)
    org = (live or found[0][0].release).workflow["org"]
    out = []
    for d in org["departments"]:
        for level in d["levels"]:
            who = groups.get(group_id(d["key"], level["n"]), set()) - why.keys()
            if who:
                label = f"{d['name']} L{level['n']}"
                if level.get("name"):
                    label += f" ({level['name']})"
                out.append(
                    ApproverGroupOut(
                        department=d["key"], level=level["n"], label=label, people=len(who)
                    )
                )
    for r in org.get("roles") or []:
        if who := groups.get(role_group(r["key"]), set()) - why.keys():
            out.append(ApproverGroupOut(role=r["key"], label=r["name"], people=len(who)))
    return ApproverChoicesOut(
        groups=out,
        people=[
            ApproverOut(id=uid, name=who.name, email=who.email, why_not=why.get(uid))
            for uid, (who, *_) in everyone.items()
        ],
    )


def _problem(e: ApiError) -> str:
    return str(e.detail)


async def _for_each(
    ctx: ClientContext, ids: Collection[UUID], one: Any
) -> list[ApprovalAnsweredOut]:
    """`one(ctx, found, case)` for each request within its case's lock; what one site refuses
    doesn't stop the others."""
    found = {f.row.id: (f, case) for f, case in await _each(ctx, ids)}
    out = []
    todo = iter(dict.fromkeys(ids))
    for i in todo:
        if i not in found:
            out.append(ApprovalAnsweredOut(id=i, case_code=None, problem="No such request"))
            continue
        _, case = found[i]
        try:
            async with reassign.moving(ctx, case.id) as held:
                within = handovers.on(ctx, held)
                async with within.db.connect() as conn:
                    now = await _one(conn, i)
                await one(within, now, case)
        except ApiError as e:
            out.append(ApprovalAnsweredOut(id=i, case_code=case.code, problem=_problem(e)))
            continue
        except PoolTimeout:  # the rest would wait as long; what is done counts
            for left in (i, *todo):
                code = found[left][1].code if left in found else None
                out.append(ApprovalAnsweredOut(id=left, case_code=code, problem=BUSY))
            break
        await missing_approvals.after(ctx, case)
        out.append(ApprovalAnsweredOut(id=i, case_code=case.code, problem=None))
    return out


def _refuse_closed(found: Found, *but: str) -> None:
    if found.row.status not in HOLDS or found.row.status in but:
        raise Conflict(ENDED.get(found.row.status, NOT_ASKED))


async def ask(ctx: ClientContext, admin: UUID, body: AskApprovalsIn) -> list[ApprovalAnsweredOut]:
    """Asks for each of `ids`: of `to`, or whoever the release names."""
    everyone = await reassign.people(ctx)
    async with ctx.db.connect() as conn:
        org = await org_moves._move_releases(conn)
        live = await releases.active_release(conn)

    async def one(ctx: ClientContext, found: Found, case: tasks.Case) -> None:
        _refuse_closed(found, "paused")  # the flow comes to the step, and asks
        if not found.row.runs:
            raise Conflict(NEVER_DONE)
        if body.to is None:
            named = await missing_approvals.named_now(ctx, found.release, case, found.rule)
            entries = placed(named, org, found.release.version)
        else:
            entries = [body.to.model_dump(mode="json", exclude_none=True)]
        could = missing_approvals.able(everyone, groups_of(entries, {}), users_of(entries))
        if not could:
            raise UnprocessableContent("Nobody active can be asked there: pick someone else")
        why = await _why_not(ctx, found, case, everyone, named=body.to is None)
        if could <= why.keys():
            reasons = {why[uid] for uid in could}
            only = reasons.pop() if len(reasons) == 1 else "None of them may decide it"
            raise UnprocessableContent(f"{only}: pick someone else")
        async with ctx.db.begin() as conn:
            row = (
                await conn.execute(
                    text("select * from app.missing_approvals where id = :id for update"),
                    {"id": found.row.id},
                )
            ).one()
            put = await missing_approvals._put(
                conn,
                row,
                "open",
                by=admin,
                # as the newest release numbers its levels, whichever the case runs on
                asked=[{**e, "on": live.version} if live else e for e in entries],
                chosen=body.to is not None,
                step=found.step,
                release_version=found.release.version,
            )
            if not put:
                raise Conflict(NOT_ASKED)
            await missing_approvals._told(
                conn, found.release, row.id, case.id, found.rule, entries, {}, admin
            )

    return await _for_each(ctx, body.ids, one)


async def waive(
    ctx: ClientContext, admin: UUID, body: WaiveApprovalsIn
) -> list[ApprovalAnsweredOut]:
    """Lets each site go on without the approval, for a reason kept with it."""

    async def one(ctx: ClientContext, found: Found, case: tasks.Case) -> None:
        _refuse_closed(found)
        async with ctx.db.begin() as conn:
            await tasks.hold_unarchived(conn, case.id)
            if not await missing_approvals._put(
                conn, found.row, "waived", by=admin, said=body.reason
            ):
                raise Conflict(NOT_ASKED)

    return await _for_each(ctx, body.ids, one)


# --- routes -------------------------------------------------------------------------------------

routes = APIRouter(prefix="/app", tags=["app"], dependencies=[Depends(client_context)])
Admin = Annotated[UUID, Depends(client_admin)]


@routes.get("/cases/{code}/missing-approvals")
async def get_case_approvals(code: str, ctx: ClientCtx, uid: UserId) -> list[CaseApprovalOut]:
    """The approvals the case misses since it moved to a newer release: whom each is asked of, and
    where the case waits for it; and those waived, with why. 404 as the case."""
    return await of_case(ctx, uid, code)


@routes.get("/missing-approvals/waiting")
async def get_waiting(ctx: ClientCtx, uid: UserId) -> list[WaitingStepOut]:
    """The steps that are next for you, in cases that wait for a missing approval. They can't be
    opened yet."""
    return await waiting(ctx, uid)


@routes.get("/missing-approvals/{request}")
async def get_missing_approval(request: UUID, ctx: ClientCtx, uid: UserId) -> MissingApprovalOut:
    """A missing approval asked of you (or any, for a client admin): why, and each entry with its
    answers. 404 otherwise. It is decided as a task, by the id `missing:<request>`."""
    return await view(ctx, uid, request)


@routes.get("/admin/attention/missing-approvals", dependencies=[Depends(client_admin)])
async def get_attention(ctx: ClientCtx, uid: UserId) -> list[MissingApprovalAttention]:
    """Missing approvals a client admin has to do something about."""
    found = await attention(ctx, reader=uid)
    pairs = {(a.request.case_code, a.request.flow) for a in found}
    codes = await business_codes.seen_by(ctx, uid, pairs)
    return [
        a.model_copy(
            update={
                "request": a.request.model_copy(
                    update={"business_code": codes.get(a.request.case_code)}
                )
            }
        )
        for a in found
    ]


class ApprovalIdsIn(_In):
    ids: Ids


@routes.post("/admin/missing-approvals/choices", dependencies=[Depends(client_admin)])
async def post_choices(body: ApprovalIdsIn, ctx: ClientCtx) -> ApproverChoicesOut:
    """Whom these requests can be asked of, and why not the others."""
    return await choices(ctx, body.ids)


@routes.post("/admin/missing-approvals/ask")
async def post_ask(body: AskApprovalsIn, ctx: ClientCtx, uid: Admin) -> list[ApprovalAnsweredOut]:
    """Ask for these approvals: of whoever the release names, or of `to`. One answer per site."""
    return await ask(ctx, uid, body)


@routes.post("/admin/missing-approvals/waive")
async def post_waive(
    body: WaiveApprovalsIn, ctx: ClientCtx, uid: Admin
) -> list[ApprovalAnsweredOut]:
    """Let these sites go on without the approval, with a reason. One answer per site."""
    return await waive(ctx, uid, body)
