"""Missing details (#424): what a release requires of a moved site that no step ahead of it asks.

A move (`migration`) puts a case at its current position on the new release and never replays what
came before it. A field the new release requires of running sites too (#66: no
`required_from_version` above the case's start, `tasks.binding`) that the case has no value for is
asked on its next form only when a step placing it is still ahead. When every step placing it is
one the case will never meet (the start form, a step the move skipped, one it submitted, one in a
stage it finished), recording the move (`migration.refresh`) opens one request per (case, placing
step) with those fields, all at once and beside the case's normal work (`app.missing_details`).

A request is not an Operaton task: no SLA, approval or claim. It is asked, whenever it is shown, of
the *live* release's performer of its step (its level's groups, its role, the person a field
holds, the initiator for the start form), so org moves never touch it; or of `assignee` alone once
the client admin gave it to someone. Filling it validates the step's live form cut down to those
fields, all required; sets the routing ones on every running instance of the case first, as a
correction does (`corrections._send`); then writes `app.case_values` with `missing_details_id`.

While a request holds a field that a rule of a stage the case hasn't finished reads, the case's
other submits answer 409 (`refuse_if_missing`) until it is filled or the client admin waives it.
The client admin sees the requests nobody can fill, and those open more than `LATE_AFTER` working
days, on Needs attention (`attention`).
"""

from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Annotated, Any, Literal, get_args
from uuid import UUID
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, Response
from pydantic import BaseModel, ConfigDict, Field, JsonValue
from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.engine import Row
from sqlalchemy.ext.asyncio import AsyncConnection

from zm_api import (
    business_codes,
    case_priority,
    corrections,
    escalate,
    handovers,
    holders,
    lookups,
    notifications,
    reassign,
    recheck,
    releases,
    tasks,
    uniques,
    unreachable,
)
from zm_api.context import ClientContext, ClientCtx, UserId, client_context
from zm_api.errors import Conflict, FieldError, NotFound, UnprocessableContent
from zm_api.people import client_admin
from zm_api.releases import ReleaseRow
from zm_schema.blocks import stage_steps, tasks_in
from zm_schema.forms import hidden_fields
from zm_schema.groups import level_groups, role_group
from zm_schema.models import Calendar, Weekday
from zm_schema.uniques import rules_for

START = "start"
"""The step of a start-form field: always behind a running case."""
OPENED, DONE = "missing_details_opened", "missing_details_done"
LATE_AFTER = 5
"""Working days a request may stay open before the client admin sees it."""

Step = tuple[str, str | None]
"""(step, its stage key; None for the start form)."""


def _empty(v: Any) -> bool:
    return v is None or v == "" or v == [] or v == {}


def _form(forms: Mapping[str, Any], flow: str, step: str) -> dict[str, Any] | None:
    return forms.get(f"start:{flow}" if step == START else step)


def places(
    workflow: Mapping[str, Any],
    forms: Mapping[str, Any],
    flow_key: str,
    started: int | None,
    values: Mapping[str, Any],
) -> dict[str, list[Step]]:
    """Field → the steps whose form requires it of a case started on `started` (its form's rules
    over `values` not hiding it), in flow order, for each field the case has no value for."""
    flow = tasks._flow(workflow, flow_key)
    if flow is None:
        return {}
    steps: list[Step] = [(START, None)]
    steps += [(t["id"], s["key"]) for s in flow["stages"] for t in tasks_in(stage_steps(s))]
    fields = workflow.get("fields", {})
    out: dict[str, list[Step]] = {}
    for step, stage in steps:
        form = _form(forms, flow_key, step)
        if form is None:
            continue
        schema = tasks.binding(form, fields, started)["schema"]
        hidden = hidden_fields(schema, values)
        for k in schema.get("required", []):
            if (
                k in fields  # not the step's button (`<step>_outcome`): nothing to fill in
                and k not in hidden
                and not (fields.get(k) or {}).get("hidden")
                and _empty(values.get(k))
            ):
                out.setdefault(k, []).append((step, stage))
    return out


def to_read(at: Mapping[str, list[Step]], behind: set[str]) -> set[str]:
    """The stages whose `m_<stage>` mark tells whether a step placing a field is behind."""
    return {st for steps in at.values() for s, st in steps if st and s != START and s not in behind}


def wanted(
    at: Mapping[str, list[Step]], behind: set[str], finished: set[str]
) -> dict[str, list[str]]:
    """Step → the fields to ask of it: those every placing step of is the start form, in `behind`
    (skipped by the move, or submitted) or in a `finished` stage; asked of the first of them."""
    out: dict[str, list[str]] = {}
    for field, steps in at.items():
        if all(s == START or s in behind or st in finished for s, st in steps):
            out.setdefault(steps[0][0], []).append(field)
    return out


# --- who is asked ------------------------------------------------------------------------------


@dataclass(frozen=True)
class Asked:
    groups: frozenset[str] = frozenset()
    users: frozenset[str] = frozenset()


def _ids(value: Any) -> set[str]:
    if isinstance(value, str):
        return {value} if value else set()
    return {v for v in value if isinstance(v, str)} if isinstance(value, list) else set()


def asked(
    workflow: Mapping[str, Any],
    flow_key: str,
    step: str,
    values: Mapping[str, Any],
    initiator: UUID | None,
    assignee: UUID | None,
) -> Asked:
    """Whom the live release (`workflow`) asks: `assignee` alone when set; the initiator for the
    start form; else the step's performer. Nobody when the step is gone."""
    if assignee is not None:
        return Asked(users=frozenset({str(assignee)}))
    me = frozenset({str(initiator)} if initiator else set())
    if step == START:
        return Asked(users=me)
    flow = tasks._flow(workflow, flow_key)
    task = next((t for t in tasks._flow_tasks(flow) if t["id"] == step), None) if flow else None
    if task is None:
        return Asked()
    p = task.get("performer") or {}
    people = _ids(values.get(p.get("from_field") or p.get("people_from_field")))
    if not people:  # issue 488: an empty field's step went to its fallback
        p = p.get("fallback") or p
    if "department" in p:
        levels = tasks._org_levels(workflow)
        groups = level_groups(levels, p["department"], p["level"], p.get("or_above", False))
        return Asked(groups=frozenset(groups))
    if "role" in p:
        return Asked(groups=frozenset({role_group(p["role"])}))
    if p.get("initiator"):
        return Asked(users=me)
    return Asked(users=frozenset(people))


async def _names(conn: AsyncConnection, ids: Iterable[str]) -> dict[str, str]:
    rows = await conn.execute(
        text("select id::text, name from app.users where id::text = any(:ids)"), {"ids": list(ids)}
    )
    return {i: n for i, n in rows}


def _label(workflow: Mapping[str, Any], who: Asked, names: Mapping[str, str]) -> str | None:
    """ "Legal · L1", "Store manager", or the people by name; None: nobody."""
    if who.groups:
        return escalate.group_label(workflow, min(who.groups))
    found = [names[u] for u in sorted(who.users) if u in names]
    return ", ".join(found) or None


# --- opening, when a move is recorded ----------------------------------------------------------


@dataclass(frozen=True)
class Moved:
    id: UUID
    code: str
    flow: str
    started_version: int | None
    process_instance_id: str


@dataclass(frozen=True)
class _New:
    case: Moved
    step: str
    fields: list[str]


async def to_open(
    ctx: ClientContext,
    release: ReleaseRow,
    cases: Sequence[Moved],
    skipped: Mapping[str, list[Mapping[str, Any]]],
) -> list[_New]:
    """The requests the moved `cases` need on `release`. Reads the engine only for the stages
    whose steps place a field the case has no value for."""
    if not cases:
        return []
    async with ctx.db.connect() as conn:
        recs = await recheck.records(conn, [c.id for c in cases])
    out: list[_New] = []
    for c in cases:
        rec = recs[c.id]
        at = places(release.workflow, release.forms, c.flow, c.started_version, rec.values)
        if not at:
            continue
        behind = {s["task"] for s in skipped.get(c.code, [])} | set(rec.done)
        finished = {
            st
            for st in sorted(to_read(at, behind))
            if await ctx.operaton.variable(c.process_instance_id, f"m_{st}") == "done"
        }
        out += [_New(c, s, f) for s, f in wanted(at, behind, finished).items()]
    return out


async def open_requests(conn: AsyncConnection, release: ReleaseRow, found: Sequence[_New]) -> int:
    """Records `found` in the transaction that records the move, each with a
    `missing_details_opened` event for the people asked. A case's open request for a step stays as
    it is, and isn't locked: whoever fills it in holds the case, which the move waits for. One that
    asks for the step's button alone (`ASKS`) becomes the new one, under a new id. Returns how many
    it opened."""
    if not found:
        return 0
    labels = release.workflow.get("fields", {})
    recs = await recheck.records(conn, list({n.case.id for n in found}))
    initiators = dict(
        (
            await conn.execute(
                text("select id, created_by from app.cases where id = any(:ids)"),
                {"ids": list({n.case.id for n in found})},
            )
        ).all()
    )
    opened = 0
    for n in found:
        row = (
            await conn.execute(
                text(
                    "insert into app.missing_details (case_id, flow, step, fields, release_version)"
                    " select :c, :f, :s, :fields, :v where not exists (select"
                    " from app.missing_details d where d.case_id = :c and d.step = :s"
                    " and d.status = 'open' and d.fields <> array[:s || '_outcome'])"
                    " on conflict (case_id, step) where status = 'open' do update"
                    " set id = excluded.id, fields = excluded.fields, assignee = null,"
                    " release_version = excluded.release_version, created_at = excluded.created_at"
                    " where missing_details.fields = array[missing_details.step || '_outcome']"
                    " returning id"
                ),
                {
                    "c": n.case.id,
                    "f": n.case.flow,
                    "s": n.step,
                    "fields": n.fields,
                    "v": release.version,
                },
            )
        ).scalar_one_or_none()
        if row is None:
            continue
        opened += 1
        who = asked(
            release.workflow,
            n.case.flow,
            n.step,
            recs[n.case.id].values,
            initiators.get(n.case.id),
            None,
        )
        payload = {
            "id": str(row),
            "fields": [labels.get(f, {}).get("label", f) for f in n.fields],
            "groups": sorted(who.groups),
            "users": sorted(who.users),
        }
        await notifications.emit(conn, OPENED, n.case.id, f"{OPENED}:{row}", payload=payload)
    return opened


# --- reading -----------------------------------------------------------------------------------

_OPEN = (
    "select d.id, d.case_id, d.flow, d.step,"
    " array_remove(d.fields, d.step || '_outcome') as fields, d.release_version, d.status,"
    " d.assignee, d.reason, d.created_at, d.done_by, c.code, c.created_by, c.archived_at"
    " from app.missing_details d"
    " join app.cases c on c.id = d.case_id"
)


ASKS = "d.status = 'open' and d.fields <> array[d.step || '_outcome']"
"""Open, and asking for a field: one opened before `places` left out the step's button may ask for
that alone."""
LISTED = (
    f"{ASKS} and c.archived_at is null and exists"
    " (select from operaton.act_ru_execution e where e.id_ = c.process_instance_id)"
)
"""Those people are asked for: a site that ended (its process no longer runs) needs none, and one
reopened has them again (issue 718)."""


async def _rows(conn: AsyncConnection, where: str, params: Mapping[str, Any]) -> list[Row[Any]]:
    return list(
        (
            await conn.execute(text(f"{_OPEN} where {where} order by d.created_at, d.id"), params)
        ).all()
    )


def _item(workflow: Mapping[str, Any], r: Row[Any], rated: int) -> tasks.TaskItem:
    labels = workflow.get("fields", {})
    stage = tasks.stage_of(workflow, r.step) if r.step != START else None
    return tasks.TaskItem(
        id=str(r.id),
        name=", ".join(labels.get(f, {}).get("label", f) for f in r.fields),  # `kind` says what
        flow=r.flow,
        case_code=r.code,
        stage=stage["key"] if stage else None,
        created=r.created_at,
        assignee=None,  # not a task anyone holds: nothing to put aside or hand on
        form_key=None,
        priority=rated,
        kind="missing_details",
        release_version=r.release_version,
    )


async def items(
    ctx: ClientContext,
    groups: Iterable[str],
    users: Iterable[str],
    flow: str | None = None,
    case: str | None = None,
    *,
    archived: bool = False,
) -> list[tasks.TaskItem]:
    """The open requests asked of `users` or of anyone of `groups`, for an inbox; `archived`: those
    of archived and ended cases too, which make the case theirs to see (`tasks.list_tasks`)."""
    where, only = ASKS if archived else LISTED, {}
    if flow:
        where, only["flow"] = f"{where} and d.flow = :flow", flow
    if case:
        where, only["case"] = f"{where} and c.code = :case", case
    async with ctx.db.connect() as conn:
        rows = await _rows(conn, where, only)
        if not rows:
            return []
        live = await releases.active_release(conn)
        recs = await recheck.records(conn, list({r.case_id for r in rows}))
        # issue 558: its case's level, by the case's own release as everywhere else
        found = (await tasks._cases_by_code(conn, {r.code for r in rows})).values()
        workflows = await tasks._workflows(conn, {c.release_version for c in found})
        levels = await case_priority.levels(conn, found, workflows)
    if live is None:
        return []
    groups, users = set(groups), set(users)
    out = []
    for r in rows:
        who = asked(live.workflow, r.flow, r.step, recs[r.case_id].values, r.created_by, r.assignee)
        if who.groups & groups or who.users & users:
            rated = case_priority.for_step(levels.get(r.case_id), 50, sets_own=False)
            out.append(_item(live.workflow, r, rated))
    return out


class MissingForm(BaseModel):
    form_schema: dict[str, Any] = Field(alias="schema")
    """JSON Schema 2020-12 of the fields asked, every one required."""
    layout: list[dict[str, Any]]


class MissingField(BaseModel):
    key: str
    label: str


class MissingDetailsOut(BaseModel):
    model_config = ConfigDict(use_attribute_docstrings=True)

    id: UUID
    case_code: str
    business_code: str | None = None
    """The case's business code (issue 482), if you may see that field."""
    flow: str
    step: str
    step_name: str
    """The step that places the fields, or "Start" for the start form."""
    release_version: int
    """The release that asked for them."""
    status: Literal["open", "done", "waived"]
    fields: list[MissingField]
    asked: str | None
    """Whom it is asked of, e.g. "Legal · L1"; null: nobody can fill it in now."""
    form: MissingForm
    """The step's live form with only these fields, every one required; one that is locked to an
    earlier field's value is `readOnly` (issue 475)."""
    prefill: dict[str, Any] = {}
    """Starting values for the form: the earlier field's value, for each field that starts from
    one (issue 475), as on the step's own form. Empty in the client admin's list."""
    given: dict[str, Any] = {}
    """The case's values of the fields the form's limits read (issue 480) that it doesn't have, as
    a task's `given`; none the person may not see. Empty in the client admin's list."""
    reason: str | None
    """Why it was waived."""
    since: datetime


def restricted(form: Mapping[str, Any], fields: Iterable[str]) -> dict[str, Any]:
    """The form with only `fields` (those it has), every one required, and no visibility rules:
    the fields it would read are behind the case."""
    props = form["schema"].get("properties", {})
    keep = [k for k in fields if k in props]
    layout = []
    for s in form["layout"]:
        rows = [r for row in s["rows"] if (r := [c for c in row if c["field"] in keep])]
        if rows:
            layout.append({k: v for k, v in s.items() if k != "visible_if"} | {"rows": rows})
    schema = {
        "$schema": form["schema"].get("$schema", "https://json-schema.org/draft/2020-12/schema"),
        "type": "object",
        "additionalProperties": False,
        "properties": {
            k: {x: y for x, y in props[k].items() if x != "x-zm-visible-if"} for k in keep
        },
        "required": keep,
        "x-zm-layout": layout,
    }
    return {"schema": schema, "layout": layout}


@dataclass(frozen=True)
class _Found:
    row: Row[Any]
    live: ReleaseRow
    values: dict[str, Any]
    form: dict[str, Any]
    who: Asked
    unsure: frozenset[str] = frozenset()
    """The fields no starting value is read from (`tasks.starting`)."""

    def starting(self) -> tuple[dict[str, Any], dict[str, Any]]:
        """What the fields asked start with, `(editable, locked)`, as on the step's own form."""
        return tasks.starting(self.form, self.values, self.unsure)


async def _load(
    ctx: ClientContext, user_id: UUID, md_id: UUID, *, admin_only: bool = False
) -> _Found:
    """The request for someone it is asked of, or a client admin; 404 for anyone else."""
    async with ctx.db.connect() as conn:
        rows = await _rows(conn, "d.id = :id", {"id": md_id})
        is_admin = bool(
            (
                await conn.execute(
                    text("select is_client_admin from app.users where id = :u"), {"u": user_id}
                )
            ).scalar_one_or_none()
        )
        live = await releases.active_release(conn)
        if not rows or live is None:
            raise NotFound("No such request")
        r = rows[0]
        me = await tasks.person(conn, user_id)
        values = (await recheck.records(conn, [r.case_id]))[r.case_id].values
        form = _form(live.forms, r.flow, r.step)
        if form is None:  # the step is gone from the live release: the form that asked
            asked_by = await conn.execute(
                text("select forms from app.releases where version = :v"), {"v": r.release_version}
            )
            form = _form(asked_by.scalar_one(), r.flow, r.step) or {"schema": {}, "layout": []}
        unsure = tasks.hidden_fields(live.workflow, me.levels)
        # the request is the whole case's: any for-each's latest value may be another item's
        unsure |= tasks._items_fields(live.workflow)
    who = asked(live.workflow, r.flow, r.step, values, r.created_by, r.assignee)
    mine = bool(who.groups & me.groups or str(user_id) in who.users)
    if not is_admin and (admin_only or not mine):
        raise NotFound("No such request")
    return _Found(r, live, values, restricted(form, r.fields), who, frozenset(unsure))


def _step_name(workflow: Mapping[str, Any], flow: str, step: str) -> str:
    if step == START:
        return "Start"
    found = tasks._flow(workflow, flow)
    task = next((t for t in tasks._flow_tasks(found) if t["id"] == step), None) if found else None
    return task.get("name", step) if task else step


async def view(ctx: ClientContext, user_id: UUID, md_id: UUID) -> MissingDetailsOut:
    found = await _load(ctx, user_id, md_id)
    async with ctx.db.connect() as conn:
        names = await _names(conn, found.who.users)
    opens, locked = found.starting()
    form = tasks.with_locked(found.form, locked)
    reads = tasks.read_elsewhere(found.form) - found.unsure
    return _out(
        found.live.workflow,
        found.row,
        uniques.marked(form, rules_for(found.live.workflow, found.row.flow)),
        _label(found.live.workflow, found.who, names),
        opens | locked,
        {k: found.values[k] for k in sorted(reads & found.values.keys())},
    )


def _out(
    workflow: Mapping[str, Any],
    r: Row[Any],
    form: Mapping[str, Any],
    label: str | None,
    prefill: Mapping[str, Any] | None = None,
    given: Mapping[str, Any] | None = None,
) -> MissingDetailsOut:
    fields = workflow.get("fields", {})
    return MissingDetailsOut(
        id=r.id,
        case_code=r.code,
        flow=r.flow,
        step=r.step,
        step_name=_step_name(workflow, r.flow, r.step),
        release_version=r.release_version,
        status=r.status,
        fields=[MissingField(key=f, label=fields.get(f, {}).get("label", f)) for f in r.fields],
        asked=label,
        form=MissingForm.model_validate(form),
        prefill=dict(prefill or {}),
        given=dict(given or {}),
        reason=r.reason,
        since=r.created_at,
    )


# --- filling in, waiving, giving ---------------------------------------------------------------


def _not_open(status: str) -> Conflict:
    return Conflict("These details were waived" if status == "waived" else "Already filled in")


async def submit(ctx: ClientContext, user_id: UUID, md_id: UUID, values: Mapping[str, Any]) -> None:
    """Fill the request in: 404 as `_load`, 409 once it isn't open, 422 for what its form refuses.
    An engine or write failure changes nothing (the variables are put back)."""
    from zm_api import migration, missing_approvals  # they read this module

    found = await _load(ctx, user_id, md_id)
    r, form, workflow = found.row, found.form, found.live.workflow
    if r.status != "open":
        raise _not_open(r.status)
    async with ctx.db.connect() as conn:
        case = (await tasks._cases_by_code(conn, [r.code]))[r.code]
        tasks.refuse_archived(case)
    flow = tasks._flow(workflow, r.flow)
    merged = tasks.without_computed(form, dict(values))
    merged |= found.starting()[1]  # issue 475: whatever was sent for a locked field, as `check`
    merged = await lookups.apply(ctx, workflow, form["schema"]["properties"], merged, case.id)
    uploads = tasks._document_keys(form, merged)
    documents = await tasks._documents(
        ctx,
        uploads,
        "case_id = :c and task_def_key = :t and (version is not null or uploaded_by = :u)",
        {"c": case.id, "t": r.step, "u": user_id},
    )
    given = {}
    if reads := tasks.read_elsewhere(form) - tasks._items_fields(workflow):  # issue 480
        async with ctx.db.connect() as conn:
            given = await tasks.latest_values(conn, case.id, sorted(reads))
    tasks._validate(
        form,
        merged,
        tasks.assignee_fields(flow) if flow else (),
        documents=documents,
        people=await tasks.people_for(ctx, flow, form, merged, case.id) if flow else None,
        given=given,
    )
    # one change of the case at a time (issue 477): a step under way is saved first
    async with reassign.moving(ctx, case.id) as held, uniques.reserving(held, case.id):
        ctx = handovers.on(ctx, held)
        async with ctx.db.connect() as conn:  # now: a move may have been recorded meanwhile
            case = (await tasks._cases_by_code(conn, [r.code]))[r.code]
            mine = (
                await conn.execute(
                    text(
                        "select workflow, routing_vars, forms from app.releases where version = :v"
                    ),
                    {"v": case.release_version},
                )
            ).one()
        # the case runs its own release's definitions: its routing names, not the live release's
        case_flow = tasks._flow(mine.workflow, r.flow)
        names = tasks.flow_routing_names(mine.routing_vars, case_flow) if case_flow else set()
        async with uniques.said(ctx, user_id, merged):
            async with ctx.db.begin() as conn:  # what may refuse it, before the engine is touched
                await _still_open(conn, case.id, md_id)
                merged = await tasks.follow(conn, case, r.step, merged, mine)  # issue 475
                await tasks.refuse_if_on_the_way(conn, case.id, merged)
                await tasks._hold(conn, uploads)
                await uniques.claim(conn, case.id, merged)
            sent = tasks.routing_values(
                names,
                await tasks.groups_too(ctx, mine.workflow, merged),
                counts=tasks.count_names(mine.workflow),
            )
            sent |= await migration.read_ahead(ctx, case.id, case.release_version, merged)
            done = corrections._Done()
            try:
                if sent:  # no transaction is open meanwhile
                    await corrections._send(ctx, r.code, sent, done)
                async with ctx.db.begin() as conn:
                    await _still_open(conn, case.id, md_id)
                    await tasks._hold(conn, uploads)
                    await _save(conn, case, md_id, user_id, merged)
            except BaseException:
                await corrections._undo(ctx, done)
                raise
        await missing_approvals.after(ctx, case, held)  # issue 844: its rule can be read now


async def _still_open(conn: AsyncConnection, case_id: UUID, md_id: UUID) -> None:
    await tasks.hold_unarchived(conn, case_id)
    status = (
        await conn.execute(
            text("select status from app.missing_details where id = :id for update"), {"id": md_id}
        )
    ).scalar_one()
    if status != "open":
        raise _not_open(status)


async def _save(
    conn: AsyncConnection, case: tasks.Case, md_id: UUID, user_id: UUID, values: Mapping[str, Any]
) -> None:
    for field, value in values.items():
        await conn.execute(
            text(
                "insert into app.case_values (case_id, field, value, release_version,"
                " missing_details_id, at) values (:c, :f, :v, :r, :m, clock_timestamp())"
            ).bindparams(bindparam("v", type_=JSONB)),
            {"c": case.id, "f": field, "v": value, "r": case.release_version, "m": md_id},
        )
    await uniques.settle(conn, case.id)
    await tasks._version_files(conn, case.id, values)
    await conn.execute(
        text(
            "update app.missing_details set status = 'done', done_at = now(), done_by = :u"
            " where id = :id"
        ),
        {"id": md_id, "u": user_id},
    )
    await notifications.emit(
        conn, DONE, case.id, f"{DONE}:{md_id}", actor=user_id, payload={"id": str(md_id)}
    )


async def people(
    ctx: ClientContext, user_id: UUID, md_id: UUID, field: str, typed: Mapping[str, str]
) -> tasks.Pickable:
    """Who may be picked for a `user` field of the request's form; 404 as `_load`."""
    found = await _load(ctx, user_id, md_id)
    flow = tasks._flow(found.live.workflow, found.row.flow)
    if found.row.status != "open" or flow is None:
        raise NotFound("No such field")
    return await tasks._people_on(
        ctx, found.live.workflow, flow, found.form, field, typed, found.row.case_id
    )


async def waive(ctx: ClientContext, user_id: UUID, md_id: UUID, reason: str) -> None:
    """The client admin waives it for this site, with a reason: it no longer blocks anything."""
    found = await _load(ctx, user_id, md_id, admin_only=True)
    async with ctx.db.begin() as conn:
        await tasks.hold_unarchived(conn, found.row.case_id)
        status = (
            await conn.execute(
                text(
                    "update app.missing_details set status = 'waived', reason = :r,"
                    " done_at = now(), done_by = :u where id = :id and status = 'open'"
                    " returning status"
                ),
                {"id": md_id, "u": user_id, "r": reason},
            )
        ).scalar_one_or_none()
        if status is None:
            raise _not_open(found.row.status)
        case = (await tasks._cases_by_code(conn, [found.row.code]))[found.row.code]
    from zm_api import missing_approvals  # it reads this module

    await missing_approvals.after(ctx, case)  # issue 844, as `submit`


async def give(ctx: ClientContext, user_id: UUID, md_id: UUID, to: UUID) -> None:
    """The client admin asks one active person instead of the step's performer."""
    found = await _load(ctx, user_id, md_id, admin_only=True)
    async with ctx.db.begin() as conn:
        await tasks.hold_unarchived(conn, found.row.case_id)
        active = (
            await conn.execute(
                text("select status = 'active' and not is_system from app.users where id = :u"),
                {"u": to},
            )
        ).scalar_one_or_none()
        if not active:
            raise UnprocessableContent(
                "Pick an active person",
                errors=[FieldError(path="/user_id", message="Pick an active person")],
            )
        changed = (
            await conn.execute(
                text(
                    "update app.missing_details set assignee = :to where id = :id"
                    " and status = 'open' returning case_id"
                ),
                {"id": md_id, "to": to},
            )
        ).scalar_one_or_none()
        if changed is None:
            raise _not_open(found.row.status)
        labels = found.live.workflow.get("fields", {})
        payload = {
            "id": str(md_id),
            "fields": [labels.get(f, {}).get("label", f) for f in found.row.fields],
            "users": [str(to)],
        }
        await notifications.emit(
            conn, OPENED, changed, f"{OPENED}:{md_id}:{to}", actor=user_id, payload=payload
        )


# --- blocking ----------------------------------------------------------------------------------


def _read_by(field: str, names: set[str]) -> bool:
    """A rule reads the field, or a list's `<field>_sum` / `<field>_count` (#214)."""
    return bool({field, f"{field}_sum", f"{field}_count"} & names)


async def refuse_if_missing(
    ctx: ClientContext,
    case: tasks.Case,
    workflow: Mapping[str, Any],
    hidden: Collection[str] = (),
) -> None:
    """409 while an open request of the case holds a field a rule of a stage it hasn't finished
    reads: that rule would take its default branch. A stage it is in counts as ahead. `hidden`: the
    fields the reader may not see."""
    async with ctx.db.connect() as conn:
        rows = await _rows(conn, f"d.case_id = :c and {ASKS}", {"c": case.id})
    flow = tasks._flow(workflow, case.flow)
    if not rows or flow is None:
        return
    reads = {
        s["key"]: corrections._rule_names(
            [s.get("run_if"), s["tasks"]], workflow.get("rules") or {}
        )
        for s in flow["stages"]
    }
    every = set().union(*reads.values())
    if not any(_read_by(f, every) for r in rows for f in r.fields):
        return
    finished = await corrections._done_stages(ctx, case, flow)
    ahead = set().union(*(names for k, names in reads.items() if k not in finished))
    hit = [(r, f) for r in rows for f in r.fields if _read_by(f, ahead)]
    if hit:
        raise Conflict(await _fill_first(ctx, case, workflow, hit, hidden))


async def refuse_if_owed(
    ctx: ClientContext, case: tasks.Case, release: ReleaseRow, step: str, hidden: Collection[str]
) -> None:
    """409 while an open request asks for a detail of `step`: nobody approves that step without it
    (issue 844)."""
    if said := await owed(ctx, case, release, step, hidden):
        raise Conflict(said)


async def owed(
    ctx: ClientContext, case: tasks.Case, release: ReleaseRow, step: str, hidden: Collection[str]
) -> str | None:
    """The details of `step` an open request still asks for, and of whom, in a sentence for someone
    who may not see the fields `hidden`."""
    async with ctx.db.connect() as conn:
        rows = await _rows(conn, f"d.case_id = :c and {ASKS}", {"c": case.id})
        values = (await recheck.records(conn, [case.id]))[case.id].values if rows else {}
    form = _form(release.forms, case.flow, step)
    mine = fields_of(release.workflow, step)
    mine -= hidden_fields(form["schema"], values) if form else set()  # not asked of this case
    hit = [(r, f) for r in rows for f in r.fields if r.step == step or f in mine]
    return await _fill_first(ctx, case, release.workflow, hit, hidden) if hit else None


async def owed_beside(
    ctx: ClientContext,
    case: tasks.Case,
    workflow: Mapping[str, Any],
    step: str,
    hidden: Collection[str],
) -> str | None:
    """As `owed`, of every step but `step`, which the case is to go on without (issue 775)."""
    async with ctx.db.connect() as conn:
        rows = await _rows(conn, f"d.case_id = :c and {ASKS}", {"c": case.id})
    hit = [(r, f) for r in rows for f in r.fields if r.step != step]
    return await _fill_first(ctx, case, workflow, hit, hidden) if hit else None


def fields_of(workflow: Mapping[str, Any], step: str) -> set[str]:
    """The fields of the step's form. A detail several steps ask for is kept under the first of them
    (`wanted`), so whose it is too is told by the field."""
    for flow in tasks.flat_flows(workflow):
        for t in tasks._flow_tasks(flow):
            if t["id"] == step:
                form = workflow.get("forms", {}).get(t.get("form"), {})
                rows = [row for s in form.get("sections", []) for row in s["rows"]]
                return {cell["field"] for row in rows for cell in row}
    return set()


def _home(workflow: Mapping[str, Any], flow: Mapping[str, Any], step: str) -> str | None:
    """The department of the step's stage, by name."""
    at = (s for s in flow["stages"] if any(t["id"] == step for t in tasks_in(stage_steps(s))))
    key = next(at, {}).get("department")
    return next((d["name"] for d in workflow["org"]["departments"] if d["key"] == key), None)


async def _fill_first(
    ctx: ClientContext,
    case: tasks.Case,
    workflow: Mapping[str, Any],
    hit: Sequence[tuple[Row[Any], str]],
    hidden: Collection[str],
) -> str:
    async with ctx.db.connect() as conn:
        live = await releases.active_release(conn)
        values = (await recheck.records(conn, [case.id]))[case.id].values
        now = live.workflow if live else workflow
        labels = workflow.get("fields", {})
        owing: dict[str | None, list[str]] = {}
        for r, f in hit:
            who = asked(now, r.flow, r.step, values, r.created_by, r.assignee)
            of = _label(now, who, await _names(conn, who.users))
            flow = tasks._flow(now, r.flow)
            if flow and r.step != START and r.assignee is None:  # a field may name them
                if holders.offer_is_secret(now, flow, r.step, hidden):
                    of = _home(now, flow, r.step)
            owing.setdefault(of, []).append(labels.get(f, {}).get("label", f))
    return "Fill in the missing details first: " + "; ".join(
        f"{', '.join(dict.fromkeys(fields))} ({f'asked of {of}' if of else 'ask your admin'})"
        for of, fields in owing.items()
    )


# --- the client admin's list -------------------------------------------------------------------


def working_days(since: date, today: date, off: set[int], holidays: set[date]) -> int:
    """The working days after `since` up to and including `today`."""
    days = (since + timedelta(days=n) for n in range(1, (today - since).days + 1))
    return sum(1 for d in days if d.weekday() not in off and d not in holidays)


class MissingDetailsAttention(BaseModel):
    model_config = ConfigDict(use_attribute_docstrings=True)

    request: MissingDetailsOut
    why: Literal["nobody", "late"]
    """`nobody`: no active person can fill it in; `late`: open more than five working days."""
    working_days: int


async def attention(
    ctx: ClientContext, now: datetime | None = None
) -> list[MissingDetailsAttention]:
    """Open requests nobody active can fill in, then those open more than `LATE_AFTER` working
    days (the client's calendar and company-wide holidays), the oldest first."""
    async with ctx.db.connect() as conn:
        rows = await _rows(conn, LISTED, {})
        live = await releases.active_release(conn)
        if not rows or live is None:
            return []
        recs = await recheck.records(conn, list({r.case_id for r in rows}))
        held, active, _ = await unreachable.held(conn)
        holidays = {
            d
            for (d,) in await conn.execute(
                text("select date from app.holidays where region is null")
            )
        }
        names = await _names(conn, active)
        forms = live.forms
    cal = Calendar.model_validate(live.workflow.get("org", {}).get("calendar") or {})
    tz = ZoneInfo(cal.timezone)
    today = (now or datetime.now(UTC)).astimezone(tz).date()
    off = {get_args(Weekday).index(d) for d in cal.weekly_off}
    out = []
    for r in rows:
        who = asked(live.workflow, r.flow, r.step, recs[r.case_id].values, r.created_by, r.assignee)
        reach = Asked(who.groups & held, who.users & active)
        days = working_days(r.created_at.astimezone(tz).date(), today, off, holidays)
        if reach.groups or reach.users:
            if days <= LATE_AFTER:
                continue
            why: Literal["nobody", "late"] = "late"
        else:
            why = "nobody"
        form = restricted(_form(forms, r.flow, r.step) or {"schema": {}, "layout": []}, r.fields)
        label = _label(live.workflow, reach, names)
        out.append(
            MissingDetailsAttention(
                request=_out(live.workflow, r, form, label), why=why, working_days=days
            )
        )
    return sorted(out, key=lambda a: (a.why != "nobody", a.request.since))


# --- routes ------------------------------------------------------------------------------------

routes = APIRouter(prefix="/app", tags=["app"], dependencies=[Depends(client_context)])


class MissingDetailsIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    values: dict[str, JsonValue]


class WaiveIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: Annotated[str, Field(min_length=1, max_length=500)]
    """Shown on the case."""


class GiveDetailsIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    user_id: UUID


@routes.get("/missing-details/{md_id}")
async def get_missing_details(md_id: UUID, ctx: ClientCtx, uid: UserId) -> MissingDetailsOut:
    """A request asked of you (or any, for a client admin); 404 otherwise."""
    [found] = await _coded(ctx, uid, [await view(ctx, uid, md_id)])
    return found


@routes.post("/missing-details/{md_id}", status_code=204)
async def post_missing_details(
    md_id: UUID, body: MissingDetailsIn, ctx: ClientCtx, uid: UserId
) -> Response:
    """Fill the request in: every field of its form. 409 once it is filled or waived."""
    await submit(ctx, uid, md_id, body.values)
    return Response(status_code=204)


@routes.post("/missing-details/{md_id}/waive", status_code=204)
async def post_waive(
    md_id: UUID, body: WaiveIn, ctx: ClientCtx, uid: Annotated[UUID, Depends(client_admin)]
) -> Response:
    """Waive it for this site, with a reason (client admins)."""
    await waive(ctx, uid, md_id, body.reason)
    return Response(status_code=204)


@routes.post("/missing-details/{md_id}/give", status_code=204)
async def post_give_details(
    md_id: UUID, body: GiveDetailsIn, ctx: ClientCtx, uid: Annotated[UUID, Depends(client_admin)]
) -> Response:
    """Ask one active person instead of the step's people (client admins)."""
    await give(ctx, uid, md_id, body.user_id)
    return Response(status_code=204)


@routes.get("/admin/attention/missing-details", dependencies=[Depends(client_admin)])
async def get_missing_attention(ctx: ClientCtx, uid: UserId) -> list[MissingDetailsAttention]:
    """Missing details nobody can fill in, and those open more than five working days."""
    found = await attention(ctx)
    coded = await _coded(ctx, uid, [a.request for a in found])
    return [a.model_copy(update={"request": r}) for a, r in zip(found, coded, strict=True)]


async def _coded(
    ctx: ClientContext, user_id: UUID, found: list[MissingDetailsOut]
) -> list[MissingDetailsOut]:
    """`found`, each with its case's business code as far as the user may see it."""
    codes = await business_codes.seen_by(ctx, user_id, {(r.case_code, r.flow) for r in found})
    return [r.model_copy(update={"business_code": codes.get(r.case_code)}) for r in found]
