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
the role's holders), each entry every field or only some (`only`, issue 476); unset, client admins
only. A platform owner always may, through the console.
"""

import json
import logging
import re
from collections.abc import Iterator, Mapping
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
from zm_schema.approvals import step_ids
from zm_schema.blocks import blocks_in, steps_in
from zm_schema.conditions import rows_vars
from zm_schema.correct import reached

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
    """Names of the stages a rule of which already went by the old value: finished ones, those it
    skipped, and an open one past such a rule."""
    warning: str | None
    """Set when `already_ran` isn't empty."""


# --- who may correct (pure) --------------------------------------------------------------------


def correctable(
    workflow: Mapping[str, Any],
    flow_key: str,
    memberships: Mapping[str, int],
    roles: frozenset[str] | set[str],
    is_client_admin: bool,
) -> set[str]:
    """The fields the user (department → level, the roles they hold, whether they administer the
    client) may correct on the flow's cases: what the entries of its `correct_by` they meet reach (a
    level entry as `repair.may_repair`; a role entry: they hold the role), every field for one
    without `only`; `correct_by` unset, client admins every field."""
    flow = tasks._flow(workflow, flow_key) or {}
    every = set(workflow.get("fields", {}))
    entries = flow.get("correct_by")
    if entries is None:
        return every if is_client_admin else set()
    out: set[str] = set()
    for e in entries:
        if e["role"] in roles if "role" in e else memberships.get(e["department"], 0) >= e["level"]:
            only = e.get("only")
            out |= every if only is None else reached(workflow, flow, only)
    return out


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
        may = (
            None
            if me is None
            else correctable(workflow, case.flow, me.levels, me.roles, bool(admin))
        )
        if may is not None and not may:
            raise Forbidden("You can't correct values of this case")
        if name not in workflow.get("fields", {}):
            raise NotFound("No such field")
        if may is not None and name not in may:
            raise Forbidden("You can't correct this field")
        if me is not None:
            start = release.forms.get(f"start:{case.flow}")
            if name in await field_history.unseen(conn, release, case.flow, start, actor, me):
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


def _rule_names(node: Any, tables: Mapping[str, Any]) -> set[str]:
    """The routing names the rules in `node` (a part of a flow) read: a field's key, or a list's
    `<field>_sum` and `<field>_count` (#214); in a text rule, every word; for a rule table (one of
    the workflow's `rules`), its inputs."""
    out, stack = rows_vars(node), [node]
    while stack:
        x = stack.pop()
        if isinstance(x, list):
            stack += x
        elif isinstance(x, dict):
            if "op" in x:
                leaf = [x, x["value"]] if isinstance(x.get("value"), dict) else [x]
                out |= {f for y in leaf if isinstance(f := y.get("field"), str)}
            if isinstance(table := x.get("rule"), str):
                out |= set(tables.get(table, {}).get("inputs", ()))
            for text_rule in (x.get("when"), x.get("skip_if"), x.get("legacy")):
                if isinstance(text_rule, str):
                    out |= set(IDENT.findall(text_rule))
            stack += x.values()
    return out


def _reads(
    flow: Mapping[str, Any], names: set[str], tables: Mapping[str, Any]
) -> list[Mapping[str, Any]]:
    """The stages of `flow` that run by, or hold a step that goes by, a rule on one of `names`."""
    return [s for s in flow["stages"] if names & _rule_names([s.get("run_if"), s["tasks"]], tables)]


def _decided_at(stage: Mapping[str, Any]) -> Iterator[tuple[str, Any]]:
    """Each engine node of the stage that goes by a rule, by the id the compiler gives it, with the
    rule. Not a for-each's `until`: the engine reads it between items, at no node of its own."""
    for b in blocks_in(stage["tasks"]):
        whens = [{"when": x.get("when")} for x in b.get("branches", [])]
        if b.get("mode") == "all":  # a gateway for each branch
            yield from ((f"{b['key']}__b{i}", w) for i, w in enumerate(whens))
        elif whens:
            yield b["key"], whens
    for t in steps_in(stage["tasks"]):
        if "rule" in t:
            yield t["id"], t
        yield f"{t['id']}_skip", {"skip_if": t.get("skip_if")}
        yield f"{t['id']}_gw", t.get("route")
        chain = (t.get("approval") or {}).get("chain", [])
        for aid, link in zip(step_ids(t["id"], chain), chain, strict=True):
            yield f"{aid}_when", {"when": link.get("when")}


# --- the preview -------------------------------------------------------------------------------


async def _states(
    ctx: ClientContext, case: tasks.Case, flow: Mapping[str, Any]
) -> tuple[dict[str, cases.StageState], dict[str, str]]:
    """Each stage's state, and the engine's instance of the last run of each that ran."""
    async with ctx.db.connect() as conn:
        ids = await cases.instances(conn, case)
    activities = [a for i in ids for a in await ctx.operaton.history_activities(i)]
    holders = [case.process_instance_id]
    if uses := cases.uses_of(flow):  # a sub-flow's stages run inside its own instance
        holders += [
            str(run)
            for a in activities
            if str(a.get("activityId", "")).removeprefix("call_") in uses
            and (run := a.get("calledProcessInstanceId"))
        ]
        activities = await cases.with_inner_activities(ctx, activities, uses)
    marks = ["case_status", *(f"m_{s['key']}" for s in flow["stages"])]
    marked = cases._by_instance(await ctx.operaton.history_variables(holders, marks))
    # a sub-flow keeps its stages' marks to itself until it returns; what the case says counts most
    variables = {k: v for i in reversed(holders) for k, v in marked.get(i, {}).items()}
    states = cases.stage_states(flow["stages"], variables, activities)
    runs = {
        str(a.get("activityId", "")).removeprefix("call_"): str(run)
        for a in activities
        if (run := a.get("calledProcessInstanceId"))
    }
    return {s.key: s.state for s in states}, runs


async def _done_stages(ctx: ClientContext, case: tasks.Case, flow: Mapping[str, Any]) -> set[str]:
    """The stages whose rules are all behind the case: finished, or skipped."""
    states, _ = await _states(ctx, case, flow)
    return {k for k, state in states.items() if state in ("done", "skipped")}


async def _went_by(
    ctx: ClientContext,
    case: tasks.Case,
    flow: Mapping[str, Any],
    names: set[str],
    tables: Mapping[str, Any],
) -> list[str]:
    """The names of the stages a rule of which already read one of `names`."""
    states, runs = await _states(ctx, case, flow)
    out = []
    for s in _reads(flow, names, tables):
        state = states[s["key"]]
        if state == "open" and not names & _rule_names(s.get("run_if"), tables):
            passed = {
                a["activityId"]
                for kind in ("exclusiveGateway", "businessRuleTask")
                if (run := runs.get(s["key"]))
                for a in await ctx.operaton.history_activities(run, kind)
                if a.get("endTime")
            }
            read = any(
                node in passed and names & _rule_names(rule, tables)
                for node, rule in _decided_at(s)
            )
        elif state == "skipped":  # only what decides whether it runs was read
            read = bool(names & _rule_names(s.get("run_if"), tables))
        else:
            read = state in ("done", "open", "rejected")
        if read:
            out.append(s["name"])
    return out


async def preview(
    ctx: ClientContext, actor: UUID, kind: Kind, code: str, name: str, value: Any
) -> CorrectionPreviewOut:
    """What correcting the field to `value` touches in the engine, and the stages that already went
    by the old value. Changes nothing; 404/403/422 as `correct`, for the value too."""
    found = await _load(ctx, actor, kind, code, name)
    value = await _validated(ctx, found, name, value)
    changed = {name: value, **_recomputed(found, name, value)}
    counts = tasks.count_names(found.workflow)
    with_people = await tasks.groups_too(ctx, found.workflow, changed)
    names = set(tasks.routing_values(_routing_names(found), with_people, counts=counts))
    flow = tasks._flow(found.workflow, found.case.flow)
    if not names or flow is None:
        return CorrectionPreviewOut(routing=False, already_ran=[], warning=None)
    ran = await _went_by(ctx, found.case, flow, names, found.workflow.get("rules") or {})
    warning = (
        f"Rules in {', '.join(ran)} already went by the old value. Use Repair to move the case."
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
    async with (
        reassign.moving(ctx, shown.case.id) as held,
        uniques.reserving(held, shown.case.id),
    ):
        out, workflow = await _correct(handovers.on(ctx, held), actor, kind, shown, name, body)
    await _move_waits(ctx, workflow, name, code)
    from zm_api import missing_approvals  # it reads this module

    await missing_approvals.after(ctx, shown.case)  # issue 844: a rule may ask for it, or not, now
    return out


async def _correct(
    ctx: ClientContext, actor: UUID, kind: Kind, shown: _Load, name: str, body: CorrectionIn
) -> tuple[CorrectionOut, Mapping[str, Any]]:
    """`correct` within `reassign.moving`, on its connection (`handovers.on`): with the case as it
    is now, and the release's workflow. Checked and reserved, then the engine, then written; no
    transaction is open while the engine is called."""
    from zm_api import migration  # it reads this module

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
            # not `for update`: that waits for whoever writes a row about the case, as a move does
            # that waits for this correction (`migration.refresh`)
            text("select archived_at from app.cases where id = :c for no key update"),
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
        _routing_names(found),
        await tasks.groups_too(ctx, found.workflow, written),
        counts=tasks.count_names(found.workflow),
    )
    sent |= await migration.read_ahead(ctx, found.case.id, found.case.release_version, written)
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
        raise
    return CorrectionOut(id=row, field=name, old=old, new=value), found.workflow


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
