"""Correct a submitted value (#260): replace a field's value on a case, with a reason, keeping the
old one.

A correction is a new `app.case_values` row for the field (and one per computed field that reads
it, recomputed), with `correction_id` set, and one `app.value_corrections` row saying who, which
field, from what to what and why (migration 0023). The old rows stay: the field's history
(`field_history`) reads both. The value is parsed and validated with the case's own release's form
definitions, through the path a submit uses (`tasks._validate`).

Like `reassign`, and within the case's same lock (`reassign.moving`): read, then the engine, then
one short write; no transaction is held across an engine call. A routing variable (the field, or a
recomputed one, in `tasks.flow_routing_names`) is set on every running instance of the case before
the write, and put back if anything fails. A branch that already ran is not re-taken: the preview
says which did (Repair moves a case, #243).

Who may correct is the flow's `correct_by` (a level entry as `repair.may_repair`, a role entry
the role's holders); unset, client admins only. A platform owner always may, through the console.
"""

import json
import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from typing import Annotated, Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, JsonValue, StringConstraints
from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import JSONB

from zm_api import cases, field_history, handovers, lookups, reassign, tasks, uniques
from zm_api.context import ClientContext
from zm_api.errors import (
    ApiError,
    Conflict,
    FieldError,
    Forbidden,
    FormInvalid,
    NotFound,
    UnprocessableContent,
)
from zm_api.repair import Kind
from zm_schema.conditions import rows_vars

_log = logging.getLogger(__name__)

IDENT = re.compile(r"\b[a-z][a-z0-9_]*\b")


class CorrectionIn(BaseModel):
    value: JsonValue
    """The new value, in the field's own type."""
    reason: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
    """Shown in the case's activity and the field's history."""


class CorrectionOut(BaseModel):
    id: int
    field: str
    old: JsonValue
    new: JsonValue


class CorrectionPreviewOut(BaseModel):
    model_config = ConfigDict(use_attribute_docstrings=True)

    routing: bool
    """The new value reaches the engine: the field (or a computed one reading it) is read by a
    route or a skip rule."""
    already_ran: list[str]
    """Names of the finished stages whose routing read the field."""
    warning: str | None
    """Set when `already_ran` isn't empty."""


# --- who may correct (pure) --------------------------------------------------------------------


def may_correct(
    workflow: Mapping[str, Any],
    flow_key: str,
    memberships: Mapping[str, int],
    roles: frozenset[str] | set[str],
    is_client_admin: bool,
) -> bool:
    """True if the user (department → level, the roles they hold, whether they administer the
    client) may correct values of the flow's cases: some entry of its `correct_by` is met (a level
    entry as `repair.may_repair`; a role entry: they hold the role); unset, client admins only."""
    entries = (tasks._flow(workflow, flow_key) or {}).get("correct_by")
    if entries is None:
        return is_client_admin
    return any(
        e["role"] in roles if "role" in e else memberships.get(e["department"], 0) >= e["level"]
        for e in entries
    )


# --- the case and the value --------------------------------------------------------------------


@dataclass
class _Load:
    case: tasks.Case
    workflow: dict[str, Any]
    forms: dict[str, Any]
    routing: dict[str, list[str]]
    current: dict[str, Any]
    """The case's latest value of each field."""


async def _load(ctx: ClientContext, actor: UUID, kind: Kind, code: str, name: str) -> _Load:
    """The case and its release for someone who may correct `name`: 404 for an out-of-scope case
    (before any 403), 403 for a user the flow's policy doesn't admit and for a field hidden from
    them, 404 for a field the release doesn't have, 422 for a document or a computed field. A
    platform owner is always allowed."""
    async with ctx.db.connect() as conn:
        case = (await tasks._cases_by_code(conn, [code])).get(code)
        if case is None:
            raise NotFound("No such case")
        me = admin = None
        if kind == "client":
            me = await tasks.person(conn, actor)
            admin = (
                await conn.execute(
                    text("select is_client_admin from app.users where id = :u"), {"u": actor}
                )
            ).scalar_one()
    if me is not None and not await cases.visible(ctx, actor, case, me.levels):
        raise NotFound("No such case")
    async with ctx.db.connect() as conn:
        release = (
            await conn.execute(
                text("select workflow, forms, routing_vars from app.releases where version = :v"),
                {"v": case.release_version},
            )
        ).one()
        workflow = release.workflow
        if me is not None and not may_correct(
            workflow, case.flow, me.levels, me.roles, bool(admin)
        ):
            raise Forbidden("You can't correct values of this case")
        if name not in workflow.get("fields", {}):
            raise NotFound("No such field")
        if me is not None:
            start = release.forms.get(f"start:{case.flow}")
            if name in await field_history.hidden_for(conn, workflow, start, me.levels):
                raise Forbidden("You can't see this field")
        rows = await conn.execute(
            text(
                "select distinct on (field) field, value from app.case_values"
                " where case_id = :c order by field, at desc, id desc"
            ),
            {"c": case.id},
        )
        current = {r.field: r.value for r in rows}
    found = _Load(case, workflow, release.forms, release.routing_vars, current)
    kind_of = workflow["fields"][name].get("type")
    if kind_of == "document":
        raise UnprocessableContent("Documents are replaced through their slot")
    if kind_of == "computed" or _props(found).get(name, {}).get("x-zm-type") == "computed":
        raise UnprocessableContent("A computed field follows the fields it reads")
    return found


def _props(found: _Load) -> dict[str, Any]:
    """Every field's schema property across the release's forms."""
    out: dict[str, Any] = {}
    for form in found.forms.values():
        out |= form["schema"].get("properties", {})
    return out


def _schema_of(found: _Load, name: str) -> dict[str, Any]:
    """The form schema alone with `name`: the first form of the release that has it (a start form
    first), narrowed to that one property."""
    key = f"start:{found.case.flow}"
    order = sorted(found.forms, key=lambda k: k != key)
    for k in order:
        schema = found.forms[k]["schema"]
        if name in schema.get("properties", {}):
            return {
                **schema,
                "properties": {name: schema["properties"][name]},
                "required": [r for r in schema.get("required", []) if r == name],
            }
    raise NotFound("No such field")


async def _validated(ctx: ClientContext, found: _Load, name: str, value: Any) -> Any:
    """The submit path's validation on a one-field value map (a `user` field is checked against
    the people it may pick, as a submit does); a failure is 422 at `value`. A lookup's pick, or a
    list-backed select's value, is checked against its source as at submit (S3-56 review): the
    value returned is the one to store, a pick's label set by the server. A correction changes
    one field, so it copies no fills. A limit another field gives (issue 480) is read from the case
    as the correction leaves it, with the computed fields that follow the value."""
    form = {"schema": _schema_of(found, name)}
    flow = tasks._flow(found.workflow, found.case.flow) or {}
    try:
        value = (
            await lookups.apply(ctx, found.workflow, {name: {}}, {name: value}, found.case.id)
        )[name]
        after = {**found.current, name: value, **_recomputed(found, name, value)}
        # the latest value of a field a for-each fills may be another item's (issue 218)
        each = tasks._items_fields(found.workflow)
        tasks._validate(
            form,
            tasks.without_computed(form, {name: value}),
            tasks.assignee_fields(flow),
            people=await tasks.people_for(ctx, flow, form, found.current),
            given={k: v for k, v in after.items() if k not in each},
        )
    except FormInvalid as e:
        raise UnprocessableContent(
            "The value is not valid",
            errors=[FieldError(path="/value", message=x.message) for x in e.errors],
        ) from e
    return value


async def people(ctx: ClientContext, actor: UUID, code: str, name: str) -> tasks.Pickable:
    """Who a correction may name for the `user` field `name`; 404/403/422 as `correct`."""
    found = await _load(ctx, actor, "client", code, name)
    flow = tasks._flow(found.workflow, found.case.flow) or {"stages": []}
    form = {"schema": _schema_of(found, name)}
    return await tasks._people_on(ctx, found.workflow, flow, form, name, {}, found.case.id)


def _recomputed(found: _Load, name: str, value: Any) -> dict[str, Any]:
    """The computed fields whose value changes with `name`'s: field → its new value. Every form
    of the release counts, as one (a formula may read a field of another form)."""
    both = tasks.as_one_form(found.forms.values())
    before = tasks.with_computed(both, found.current)
    after = tasks.with_computed(both, {**found.current, name: value})
    return {k: v for k, v in after.items() if k != name and k in before and v != before[k]} | {
        k: v for k, v in after.items() if k != name and k not in before and v is not None
    }


def _routing_names(found: _Load) -> set[str]:
    flow = tasks._flow(found.workflow, found.case.flow)
    return tasks.flow_routing_names(found.routing, flow) if flow else set()


def _rule_names(node: Any) -> set[str]:
    """The routing names the rules in `node` (a part of a flow) read: a field's key, or a list's
    `<field>_sum` and `<field>_count` (#214); in a text rule, every word."""
    out, stack = rows_vars(node), [node]
    while stack:
        x = stack.pop()
        if isinstance(x, list):
            stack += x
        elif isinstance(x, dict):
            if "op" in x:
                leaf = [x, x["value"]] if isinstance(x.get("value"), dict) else [x]
                out |= {f for y in leaf if isinstance(f := y.get("field"), str)}
            for text_rule in (x.get("when"), x.get("skip_if"), x.get("legacy")):
                if isinstance(text_rule, str):
                    out |= set(IDENT.findall(text_rule))
            stack += x.values()
    return out


def _reads(flow: Mapping[str, Any], names: set[str]) -> list[Mapping[str, Any]]:
    """The stages of `flow` that run by, or hold a step that goes by, a rule on one of `names`."""
    return [s for s in flow["stages"] if names & _rule_names([s.get("run_if"), s["tasks"]])]


# --- the preview -------------------------------------------------------------------------------


async def _done_stages(ctx: ClientContext, case: tasks.Case, flow: Mapping[str, Any]) -> set[str]:
    async with ctx.db.connect() as conn:
        ids = await cases.instances(conn, case)
    activities = [a for i in ids for a in await ctx.operaton.history_activities(i)]
    variables = cases._by_instance(
        await ctx.operaton.history_variables([case.process_instance_id], ["case_status"])
    ).get(case.process_instance_id, {})
    states = cases.stage_states(flow["stages"], variables, activities)
    return {s.key for s in states if s.state == "done"}


async def preview(
    ctx: ClientContext, actor: UUID, kind: Kind, code: str, name: str, value: Any
) -> CorrectionPreviewOut:
    """What correcting the field to `value` touches in the engine, and the finished stages that
    already went by the old value. Changes nothing; 404/403/422 as `correct`, for the value too."""
    found = await _load(ctx, actor, kind, code, name)
    value = await _validated(ctx, found, name, value)
    changed = {name: value, **_recomputed(found, name, value)}
    counts = tasks.count_names(found.workflow)
    names = set(tasks.routing_values(_routing_names(found), changed, counts=counts))
    flow = tasks._flow(found.workflow, found.case.flow)
    if not names or flow is None:
        return CorrectionPreviewOut(routing=False, already_ran=[], warning=None)
    done = await _done_stages(ctx, found.case, flow)
    ran = [s["name"] for s in _reads(flow, names) if s["key"] in done]
    warning = (
        f"The case already went to {', '.join(ran)} based on the old value. Use Repair to move it."
        if ran
        else None
    )
    return CorrectionPreviewOut(routing=True, already_ran=ran, warning=warning)


# --- the correction ----------------------------------------------------------------------------


@dataclass
class _Done:
    """What the engine took so far, put back if a later call or the write fails."""

    changed: list[tuple[str, str, Any]] = dataclass_field(default_factory=list)
    """(instance, variable, its value before)."""


async def _undo(ctx: ClientContext, done: _Done) -> None:
    for instance_id, name, before in reversed(done.changed):
        try:
            await ctx.operaton.set_variables(instance_id, {name: before})
        except Exception:
            _log.exception("correct: couldn't restore %s on %s", name, instance_id)


async def _send(ctx: ClientContext, code: str, sent: Mapping[str, Any], done: _Done) -> None:
    """Every running instance of the case (suspended ones too: one left out would bring the old
    value back) takes the changed values in one call, so a watch sees them all at once. A watch
    may end the case on what it reads (#392): an instance gone by its turn is skipped, not an
    error."""
    for instance in await ctx.operaton.find_instances({"businessKey": code}):
        iid = instance["id"]
        before = {var: await ctx.operaton.variable(iid, var) for var in sent}
        try:
            await ctx.operaton.set_variables(iid, sent)
        except Exception:
            if any(
                i["id"] == iid for i in await ctx.operaton.find_instances({"businessKey": code})
            ):
                raise
            continue  # ended meanwhile: an exit an earlier write fired
        done.changed += [(iid, var, before[var]) for var in sent]


async def correct(
    ctx: ClientContext, actor: UUID, kind: Kind, code: str, name: str, body: CorrectionIn
) -> CorrectionOut:
    """Correct `name` on the case: 404/403 as `_load`, 422 for a value its field refuses (the
    error at `value`) and for one equal to the current, 409 while a step writing the field is
    still being saved. An engine or write failure changes nothing (the variables are put back)."""
    shown = await _load(ctx, actor, kind, code, name)
    # one change of the case at a time (issue 477): a submission under way is saved first, and one
    # that comes meanwhile reads what this writes
    async with reassign.moving(ctx, shown.case.id) as held:
        out, workflow = await _correct(handovers.on(ctx, held), actor, kind, shown, name, body)
    await _move_waits(ctx, workflow, name, code)
    return out


async def _correct(
    ctx: ClientContext, actor: UUID, kind: Kind, shown: _Load, name: str, body: CorrectionIn
) -> tuple[CorrectionOut, Mapping[str, Any]]:
    """`correct` within `reassign.moving`, on its connection (`handovers.on`): with the case as it
    is now, and the release's workflow. Checked and reserved, then the engine, then written; no
    transaction is open while the engine is called."""
    code = shown.case.code
    found = await _load(ctx, actor, kind, code, name)
    old = found.current.get(name)
    if old != shown.current.get(name):
        raise Conflict("The value changed meanwhile; reload")
    value = await _validated(ctx, found, name, body.value)
    if name in found.current and old == value:
        raise UnprocessableContent(
            "No change", errors=[FieldError(path="/value", message="No change")]
        )
    who = actor if kind == "client" else None
    async with uniques.said(ctx, who, {name}, "/value"), ctx.db.begin() as conn:
        # all that may refuse it, before the engine is touched: once a write fires an exit watch
        # (#392) the case has ended and can't be put back, so after that the correction is recorded
        archived = await conn.execute(
            text("select archived_at from app.cases where id = :c for update"),
            {"c": found.case.id},
        )
        if archived.scalar_one() is not None:
            raise Conflict(tasks.ARCHIVED)
        # the formulas read the case as it is now: an event or a connector, which don't wait for
        # the case's lock, may have saved meanwhile
        found.current = await uniques._current(conn, found.case.id)
        if found.current.get(name) != old:
            raise Conflict("The value changed meanwhile; reload")
        written = {name: value, **_recomputed(found, name, value)}
        await tasks.refuse_if_on_the_way(conn, found.case.id, written)
        await uniques.claim(conn, found.case.id, written)
    sent = tasks.routing_values(
        _routing_names(found), written, counts=tasks.count_names(found.workflow)
    )
    done = _Done()
    try:
        if sent:
            await _send(ctx, code, sent, done)
        async with ctx.db.begin() as conn:
            row = (
                await conn.execute(
                    text(
                        "insert into app.value_corrections (case_id, field, old, new, reason,"
                        " by_user, by_kind) values (:c, :f, :o, :n, :r, :u, :k) returning id"
                    ).bindparams(bindparam("o", type_=JSONB), bindparam("n", type_=JSONB)),
                    {
                        "c": found.case.id,
                        "f": name,
                        "o": old,
                        "n": value,
                        "r": body.reason,
                        "u": actor,
                        "k": kind,
                    },
                )
            ).scalar_one()
            for var, new in written.items():
                await conn.execute(
                    text(
                        "insert into app.case_values (case_id, field, value, release_version,"
                        " correction_id, at) values (:c, :f, :v, :r, :x, clock_timestamp())"
                    ).bindparams(bindparam("v", type_=JSONB)),
                    {
                        "c": found.case.id,
                        "f": var,
                        "v": new,
                        "r": found.case.release_version,
                        "x": row,
                    },
                )
            await uniques.settle(conn, found.case.id)
    except BaseException:
        await _undo(ctx, done)
        await unreserve(ctx, found.case.id)
        raise
    return CorrectionOut(id=row, field=name, old=old, new=value), found.workflow


async def unreserve(ctx: ClientContext, case_id: UUID) -> None:
    """After a write that failed: the values reserved for it (`uniques.claim`) are free again."""
    try:
        async with ctx.db.begin() as conn:
            await uniques.settle(conn, case_id)
    except Exception:
        _log.exception("correct: couldn't free the values reserved")


def waits_on(node: Any, name: str) -> set[str]:
    """The ids of the wait steps (issue 220) waiting until the date field `name`."""
    if isinstance(node, list):
        return set().union(*(waits_on(v, name) for v in node))
    if not isinstance(node, dict):
        return set()
    wait = node.get("wait")  # a start_case step's `wait` is a bool
    mine = {node["id"]} if isinstance(wait, dict) and wait.get("until") == name else set()
    return mine.union(*(waits_on(v, name) for v in node.values()))


async def _move_waits(
    ctx: ClientContext, workflow: Mapping[str, Any], name: str, code: str
) -> None:
    """A wait the case already reached read the old date when its timer was made: due again from
    the new one. After the commit, so a failure here doesn't undo the correction; it's logged."""
    waits = waits_on(workflow.get("flows", []), name) | waits_on(workflow.get("subflows", []), name)
    if not waits:
        return
    try:
        for instance in await ctx.operaton.find_instances({"businessKey": code}):
            for wait in sorted(waits):
                query = {"processInstanceId": instance["id"], "activityId": wait, "timers": "true"}
                for job in await ctx.operaton.jobs(query):
                    await ctx.operaton.recalculate_due(job["id"])
    except ApiError:
        # shortcut: logged, not retried; correct the date again to move the timer
        # no request values in the log line (log injection): the trace names the job
        _log.exception("correction: couldn't move a wait's timer")


def parse_value(raw: str) -> Any:
    """A `?value=` query: JSON text; anything else is 422 at `value`."""
    try:
        return json.loads(raw)
    except ValueError as e:
        raise UnprocessableContent(
            "The value is not JSON", errors=[FieldError(path="/value", message="Not valid JSON")]
        ) from e
