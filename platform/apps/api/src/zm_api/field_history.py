"""Value change history (#251, S3-53): who changed a field, from what, when.

The primary source is `app.case_values` (append-only): each row of a field is one change, and the
old value is the previous row's. A row's author and step come from its submission, or from the
`task_reassignments` row written with it (a reassign), else it is a correction (its
`value_corrections` row, joined by `correction_id`, says who and why, #260). Operaton's
`history/detail` adds the routing variables the engine set itself, unless a `case_values` row
records the same value within `DEDUPE`.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from zm_api import cases, releases, tasks
from zm_api.context import ClientContext
from zm_api.errors import Forbidden, NotFound
from zm_api.operaton import Json, time_of

MAX_ENTRIES = 500
DEDUPE = timedelta(seconds=5)
REASSIGN_WINDOW = timedelta(seconds=1)
Source = Literal["start", "submission", "reassign", "correction", "engine"]


@dataclass(frozen=True)
class ValueRow:
    field: str
    value: Any
    at: datetime
    submission_id: UUID | None
    correction_id: int | None = None


@dataclass(frozen=True)
class CorrectionRow:
    """Who corrected a value, and why (`app.value_corrections`, #260)."""

    by: UUID
    by_name: str | None
    reason: str


@dataclass(frozen=True)
class Submission:
    by: UUID | None
    task_def_key: str


@dataclass(frozen=True)
class Reassignment:
    task_def_key: str
    field: str
    at: datetime
    by_user: UUID


@dataclass(frozen=True)
class Start:
    """When the case was created and by whom: its start-form values are recorded then."""

    at: datetime
    by: UUID | None


@dataclass
class FieldChange:
    field: str
    label: str
    at: datetime
    old: Any
    new: Any
    by: UUID | None
    by_name: str | None
    step: str | None
    step_name: str | None
    source: Source
    reason: str | None = None
    """A correction's reason."""


def merge(
    values_rows: Sequence[ValueRow],
    submissions: Mapping[UUID, Submission],
    reassignments: Sequence[Reassignment],
    engine_details: Sequence[Json],
    field_labels: Mapping[str, str],
    step_names: Mapping[str, str],
    started: Start | None = None,
    corrections: Mapping[int, CorrectionRow] | None = None,
    starts: Mapping[str, str] | None = None,
    only: str | None = None,
) -> list[FieldChange]:
    """Every change of the fields in `values_rows` and `engine_details`, newest first (at most
    `MAX_ENTRIES`); `old` is the previous change's value of the same field, null for the first.
    `starts`: the fields that start from another's value (`default_from`, issue 475): the first
    value of one is a change from that value as it was then, when it isn't the same. `only`: the
    one field whose changes are wanted; the others are read for that alone."""

    def entry(
        field: str, at: datetime, new: Any, by: UUID | None, step: str | None, source: Source
    ) -> FieldChange:
        name = "Start" if source == "start" else step_names.get(step, step) if step else None
        return FieldChange(
            field, field_labels.get(field, field), at, None, new, by, None, step, name, source
        )

    found: list[FieldChange] = []
    for r in values_rows:
        sub = submissions.get(r.submission_id) if r.submission_id else None
        if sub is not None:
            found.append(entry(r.field, r.at, r.value, sub.by, sub.task_def_key, "submission"))
            continue
        if r.correction_id is not None:  # never a reassign, whatever its time
            c = (corrections or {}).get(r.correction_id)
            change = entry(r.field, r.at, r.value, c.by if c else None, None, "correction")
            if c is not None:
                change.by_name, change.reason = c.by_name, c.reason
            found.append(change)
            continue
        move = next(
            (
                m
                for m in reassignments
                if m.field == r.field and abs(m.at - r.at) <= REASSIGN_WINDOW
            ),
            None,
        )
        if move is not None:
            found.append(entry(r.field, r.at, r.value, move.by_user, move.task_def_key, "reassign"))
        elif started is not None and abs(started.at - r.at) <= REASSIGN_WINDOW:
            found.append(entry(r.field, r.at, r.value, started.by, "start", "start"))
        else:
            found.append(entry(r.field, r.at, r.value, None, None, "correction"))
    for d in engine_details:
        field, at, value = d["variableName"], time_of(d["time"]), d.get("value")
        if any(
            r.field == field
            and r.value == value
            and (abs(r.at - at) <= DEDUPE or (r.at >= at and r.submission_id in submissions))
            for r in values_rows
        ):  # the same value, recorded with a submission (committed later than the engine wrote it)
            continue
        step = d.get("activityInstanceId")  # `<activityId>:<id>`
        found.append(entry(field, at, value, None, step.split(":")[0] if step else None, "engine"))

    found.sort(key=lambda e: e.at)
    last: dict[str, Any] = {}
    kept: list[FieldChange] = []
    for e in found:
        if last.get(e.field) == e.new:
            continue  # same as before (unset is None), or a call activity's copy: no change
        start = last.get((starts or {}).get(e.field, ""))
        e.old = last[e.field] if e.field in last else start if start != e.new else None
        last[e.field] = e.new
        if only in (None, e.field):
            kept.append(e)
    return kept[::-1][:MAX_ENTRIES]


async def _instances(conn: AsyncConnection, case: tasks.Case) -> list[str]:
    """The process instances whose variable history belongs to the case: its main one now; #243
    adds the old ones here."""
    return [case.process_instance_id]


async def hidden_for(
    conn: AsyncConnection,
    flow_key: str,
    start_form: Mapping[str, Any] | None,
    workflow: Mapping[str, Any],
    levels: Mapping[str, int],
) -> set[str]:
    """The fields hidden from a viewer, as `cases.get_case` hides values: those the start form
    (the one `get_case` uses) hides, and those every form of the case's release or the active
    one hides from them (`tasks.hidden_now`)."""
    active = await releases.active_release(conn)
    return cases.unseen_fields(flow_key, start_form, workflow, active, levels)


async def unseen(
    conn: AsyncConnection,
    release: Any,
    flow_key: str,
    start_form: Mapping[str, Any] | None,
    uid: UUID,
    me: tasks.Person,
) -> set[str]:
    """`hidden_for`, and the fields on no form that `cases.get_case` keeps from the user: all of
    them, but for a client admin, where the case page names Other details, and those a page names
    itself. `release`: the case's own, with its `workflow` and `forms`."""
    own = release.forms.get(f"start:{flow_key}")
    hidden = await hidden_for(conn, flow_key, own, release.workflow, me.levels)
    loose = cases.formless(release.workflow, release.forms, start_form) - hidden
    if not loose:
        return hidden
    admin = await conn.execute(
        text("select is_client_admin from app.users where id = :u"), {"u": uid}
    )
    if admin.scalar_one_or_none():
        return hidden
    active = await releases.active_release(conn)
    if active is not None:
        if cases.names_other(active.ui, flow_key, me.levels, me.roles):
            return hidden
        loose -= set(cases.page_fields(active.ui, active.workflow, flow_key))
    return hidden | loose


async def history(ctx: ClientContext, uid: UUID, code: str, field: str | None) -> list[FieldChange]:
    """`field`'s changes, or every field's the viewer can see. Out of scope: 404, as `get_case`;
    a `field` hidden from the viewer: 403 (dropped silently without `field`)."""
    mine = await tasks.list_tasks(ctx, uid, "mine", case=code, archived=True)
    async with ctx.db.connect() as conn:
        me = await tasks.person(conn, uid)
        case = (await tasks._cases_by_code(conn, [code])).get(code)
        if case is None:
            raise NotFound("No such case")
    if not (await cases.viewer(ctx, uid, me.levels, mine, case)).admits(case.code):
        raise NotFound("No such case")
    async with ctx.db.connect() as conn:
        release = (
            await conn.execute(
                text("select workflow, forms from app.releases where version = :v"),
                {"v": case.release_version},
            )
        ).one()
        newer = (
            await conn.execute(
                text("select workflow, forms from app.releases where active and version > :v"),
                {"v": case.release_version},
            )
        ).one_or_none()
        workflow = release.workflow
        defs = workflow.get("fields", {})
        if field is not None and field not in defs:
            raise NotFound("No such field")
        key = f"start:{case.flow}"
        now = newer if newer is not None and key in newer.forms else release
        hidden = await unseen(conn, release, case.flow, now.forms.get(key), uid, me)
        if field is not None and field in hidden:
            raise Forbidden("You can't see this field")
        starts = {k: d["default_from"]["field"] for k, d in defs.items() if d.get("default_from")}
        where = " and field = any(:f)" if field is not None else ""
        params: dict[str, Any] = {"c": case.id}
        if field is not None:  # with the field it starts from, whose own changes aren't listed
            params["f"] = [field, starts.get(field, field)]
        values = [
            # #424: filled-in missing details count as a submission of the step that asked
            ValueRow(
                r.field, r.value, r.at, r.submission_id or r.missing_details_id, r.correction_id
            )
            for r in await conn.execute(
                text(
                    "select field, value, at, submission_id, correction_id, missing_details_id"
                    f" from app.case_values where case_id = :c{where} order by at, id"
                ),
                params,
            )
            if r.field not in hidden
        ]
        subs = {
            r.id: Submission(r.submitted_by, r.task_def_key)
            for r in await conn.execute(
                text(
                    "select id, submitted_by, task_def_key from app.submissions where case_id = :c"
                ),
                {"c": case.id},
            )
        } | {
            r.id: Submission(r.done_by, r.step)
            for r in await conn.execute(
                text(
                    "select id, done_by, step from app.missing_details"
                    " where case_id = :c and status = 'done'"
                ),
                {"c": case.id},
            )
        }
        moves = [
            Reassignment(r.task_def_key, r.field, r.at, r.by_user)
            for r in await conn.execute(
                text(
                    "select task_def_key, field, at, by_user from app.task_reassignments"
                    " where case_id = :c"
                ),
                {"c": case.id},
            )
        ]
        fixes = {
            r.id: CorrectionRow(
                r.by_user, r.name or ("Owner" if r.by_kind == "owner" else None), r.reason
            )
            for r in await conn.execute(
                text(
                    "select c.id, c.by_user, c.by_kind, c.reason, u.name from"
                    " app.value_corrections c left join app.users u on u.id = c.by_user"
                    " where c.case_id = :c"
                ),
                {"c": case.id},
            )
        }
        instances = await _instances(conn, case)
        created = (
            await conn.execute(
                text("select created_at, created_by from app.cases where id = :c"), {"c": case.id}
            )
        ).one()
    ids = list(instances)
    for instance in instances:  # each stage runs as its own instance, a call activity's
        for a in await ctx.operaton.history_activities(instance):
            if a.get("calledProcessInstanceId"):
                ids.append(a["calledProcessInstanceId"])
    details: list[Json] = []
    for instance in ids:
        for d in await ctx.operaton.history_detail(instance, field):
            name = d.get("variableName")
            if name not in hidden and (name == field if field is not None else name in defs):
                details.append(d)
    flow_def = tasks._flow(workflow, case.flow)
    steps: dict[str, str] = {}
    for t in tasks._flow_tasks(flow_def) if flow_def else ():
        steps |= {t["id"]: t["name"]} | cases.approver_forms(workflow, t)
    labels = tasks.field_labels(workflow, {*defs, *(v.field for v in values)})
    found = merge(
        values,
        subs,
        moves,
        details,
        labels,
        steps,
        Start(created.created_at, created.created_by),
        fixes,
        starts,
        field,
    )
    async with ctx.db.connect() as conn:
        names = await tasks.names_of(conn, {e.by for e in found if e.by})
    for e in found:
        if e.by:  # a correction by a platform owner has no user row: its name stands
            e.by_name = names.get(str(e.by), e.by_name)
    return found
