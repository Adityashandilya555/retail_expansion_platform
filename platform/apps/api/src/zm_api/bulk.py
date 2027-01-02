"""Act on many running cases at once (issue 248): hold or resume every case a filter selects, and
broadcast a step to them.

A filter is a flow, optionally a stage of it (the case is in it now) and values of its start form's
fields (e.g. `city = Bengaluru`). The API selects the cases from its own tables: `app.cases` by
flow, then each field's latest value in `app.case_values`; the stage is the engine's to say (a case
is in it while that stage's process instance runs).

Bulk hold is issue 220's single hold for each selected case, `AT_ONCE` at a time: its main and
stage instances are found by its code and suspended (suspending the main instance doesn't suspend
the stages it called), listed again for a stage that started meanwhile, and put back if any call
fails; `case_on_hold` is set on the main instance and an `app.case_controls` row records the
reason and who, which the activity shows. Resume is the single resume, the same way. Each case is
done (or not) when the call answers, so the response is exact: a case already held (or not held,
for resume), ended, closing or refused by the engine is in `skipped`, with why. (One
`suspended-async` batch would answer before its jobs ran, and a job failing later, for a stage
that ended or started meanwhile, would leave a case held or reported held wrongly.)

A broadcast opens the flow's broadcast step in each case that is in one of its stages. With no
filter it is one `POST /message` with `all` per stage (as a signal, it reaches every waiting
instance; a message keeps one copy of the step per stage process, since an event subprocess takes
one start event, BpmnParse.parseScopeStartEvent); with a filter, a message to each selected case
by its code. Each case reached gets an `app.case_broadcasts` row with the actor: a client admin,
or the owner from the console.
"""

import asyncio
import logging
import math
from collections.abc import Mapping
from contextlib import nullcontext
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictFloat, StrictInt, StrictStr
from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.exc import TimeoutError as PoolTimeout
from sqlalchemy.ext.asyncio import AsyncConnection

from zm_api import case_controls, reassign, releases, tasks
from zm_api.context import ClientContext, ClientCtx, client_context, owner_router
from zm_api.drafts import OwnedClient
from zm_api.errors import BUSY, ApiError, Conflict, FieldError, NotFound, UnprocessableContent
from zm_api.people import client_admin
from zm_compiler import broadcast_message, process_key

_log = logging.getLogger("zm_api.bulk")

MAX_CASES = 500
"""Cases one bulk action selects at most (shortcut, as the case list's 500)."""
AT_ONCE = 2
"""Cases a bulk hold or resume works on at the same time: below `reassign.AT_ONCE`, whose turns
they take, so someone else's submit gets one meanwhile (issue 747)."""

Value = StrictStr | StrictInt | StrictFloat | StrictBool


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", use_attribute_docstrings=True)


class CaseFilter(_Model):
    flow: str
    stage: str | None = None
    """One of the flow's own stages: only cases in it now."""
    fields: dict[str, Value] = {}
    """Start-form field → the value the case recorded, e.g. `{"city": "Bengaluru"}`."""


class BulkIn(_Model):
    filter: CaseFilter
    reason: Annotated[str, Field(min_length=1, max_length=1000)]
    """Each case's activity shows it."""


class Skipped(_Model):
    code: str
    why: str


class BulkOut(_Model):
    action: Literal["hold", "resume"]
    cases: list[str]
    """The cases held (or resumed)."""
    skipped: list[Skipped] = []


class SelectedOut(_Model):
    cases: list[str]
    """The codes the filter selects, newest first, at most 500."""


class BroadcastOut(_Model):
    broadcast: str
    cases: list[str]
    """The cases whose stage took the step."""


class BroadcastDef(_Model):
    flow: str
    key: str
    label: str
    stages: list[str]


# --- selecting cases ----------------------------------------------------------------------------


def _raw_flow(workflow: Mapping[str, Any], key: str) -> dict[str, Any]:
    flow = next((f for f in workflow.get("flows", []) if f["key"] == key), None)
    if flow is None:
        raise UnprocessableContent(
            "No such flow", errors=[FieldError(path="/filter/flow", message="Unknown flow")]
        )
    return flow


def start_fields(workflow: Mapping[str, Any], flow: Mapping[str, Any]) -> set[str]:
    form = workflow.get("forms", {}).get(flow["start"]["form"]) or {}
    return {
        cell["field"]
        for section in form.get("sections", [])
        for row in section.get("rows", [])
        for cell in row
    }


def check_filter(workflow: Mapping[str, Any], f: CaseFilter) -> dict[str, Any]:
    """The filter's flow; 422 at the stage or a field the flow doesn't have."""
    flow = _raw_flow(workflow, f.flow)
    own = {s["key"] for s in flow["stages"] if "use" not in s}
    if f.stage is not None and f.stage not in own:
        raise UnprocessableContent(
            "No such stage", errors=[FieldError(path="/filter/stage", message="Unknown stage")]
        )
    known = start_fields(workflow, flow)
    for key in f.fields:
        if key not in known:
            raise UnprocessableContent(
                "Filter by the start form's fields",
                errors=[FieldError(path=f"/filter/fields/{key}", message="Not a start field")],
            )
    types = {k: (workflow.get("fields", {}).get(k) or {}).get("type") for k in f.fields}
    f.fields = {k: typed(types[k], v, f"/filter/fields/{k}") for k, v in f.fields.items()}
    return flow


_NUMBERS = frozenset({"number", "percent", "rating"})
_YES = {"true": True, "yes": True, "false": False, "no": False}


def typed(kind: str | None, value: Value, path: str) -> Value:
    """A filter value as `app.case_values` holds it for a field of `kind`: the forms send text
    ("2", "true"), and a number or yes/no field stores a JSON number or boolean, which a string
    never equals. 422 at `path` for text that isn't one."""
    if not isinstance(value, str):
        return value
    if kind in _NUMBERS:
        try:
            number = float(value)
        except ValueError:
            number = None
        if number is None or not math.isfinite(number):  # "nan" and "inf" parse as floats
            raise UnprocessableContent(
                "Not a number", errors=[FieldError(path=path, message="Enter a number")]
            )
        return int(number) if number.is_integer() else number
    if kind == "yes_no":
        if value.strip().lower() not in _YES:
            raise UnprocessableContent(
                "Not yes or no", errors=[FieldError(path=path, message="Pick yes or no")]
            )
        return _YES[value.strip().lower()]
    return value


async def select(conn: AsyncConnection, f: CaseFilter) -> list[tasks.Case]:
    """The flow's cases whose latest value of each filter field equals the filter's, newest
    first; none that is archived. Every value is a bound parameter: the field keys are checked
    against the start form."""
    where = ["c.flow_key = :flow", "c.archived_at is null"]
    params: dict[str, Any] = {"flow": f.flow, "max": MAX_CASES}
    for i, (key, value) in enumerate(sorted(f.fields.items())):
        where.append(
            f"(select v.value from app.case_values v where v.case_id = c.id and v.field = :f{i}"
            f" order by v.at desc, v.id desc limit 1) = :v{i}"
        )
        params[f"f{i}"], params[f"v{i}"] = key, value
    columns = ", ".join(f"c.{c.strip()}" for c in tasks._CASE_COLUMNS.split(","))
    stmt = text(
        f"select {columns} from app.cases c where {' and '.join(where)}"
        " order by c.created_at desc limit :max"
    ).bindparams(*(bindparam(f"v{i}", type_=JSONB) for i in range(len(f.fields))))
    rows = await conn.execute(stmt, params)
    return [tasks.Case(**r) for r in rows.mappings()]


async def _active(ctx: ClientContext) -> releases.ReleaseRow:
    async with ctx.db.connect() as conn:
        release = await releases.active_release(conn)
    if release is None:
        raise NotFound("Nothing has been published yet")
    return release


async def selected(ctx: ClientContext, f: CaseFilter) -> list[tasks.Case]:
    """The cases a filter selects from our tables (the stage isn't applied: the engine says)."""
    check_filter((await _active(ctx)).workflow, f)
    async with ctx.db.connect() as conn:
        return await select(conn, f)


def _key_of(instance: Mapping[str, Any]) -> str:
    return str(instance.get("definitionKey") or str(instance.get("definitionId", "")).split(":")[0])


def in_stage(
    ctx: ClientContext, case: tasks.Case, instances: list[dict[str, Any]], stage: str
) -> bool:
    key = f"{process_key(ctx.client.slug, case.flow)}__{stage}"
    return any(_key_of(i) == key for i in instances)


# --- hold and resume ----------------------------------------------------------------------------


async def bulk_hold(ctx: ClientContext, user_id: UUID, body: BulkIn, hold: bool) -> BulkOut:
    """Hold (or resume) every case the filter selects, each through issue 220's single-case
    hold or resume, a few at a time; see the module. `cases` are the ones that changed, and each
    other selected case is in `skipped` with why."""
    action: Literal["hold", "resume"] = "hold" if hold else "resume"
    found = await selected(ctx, body.filter)
    gate, busy = asyncio.Semaphore(AT_ONCE), False

    async def one(case: tasks.Case) -> str | Skipped | None:
        nonlocal busy
        async with gate:
            if busy:  # it would wait as long as the one before it
                return Skipped(code=case.code, why=BUSY)
            if body.filter.stage:
                try:
                    instances = await case_controls._running(ctx, case)
                except Conflict:
                    return Skipped(code=case.code, why="The case has ended")
                if not in_stage(ctx, case, instances, body.filter.stage):
                    return None  # not in the stage: not selected
            act = case_controls.hold_case if hold else case_controls.resume_case
            try:
                # a resume takes its turn itself (`reassign.moving`)
                async with reassign.turn(ctx) if hold else nullcontext():
                    await act(ctx, case, body.reason, user_id)
            except Conflict as e:  # ended, closing, already held, not held
                return Skipped(code=case.code, why=e.detail or "Not changed")
            except PoolTimeout:  # what is done counts
                busy = True
                return Skipped(code=case.code, why=BUSY)
            except ApiError:  # the engine refused: the case was put back as it was
                _log.exception("bulk %s: case %s not changed", action, case.code)
                return Skipped(code=case.code, why="The engine refused: try again")
            return case.code

    results = await asyncio.gather(*(one(c) for c in found))
    return BulkOut(
        action=action,
        cases=[r for r in results if isinstance(r, str)],
        skipped=[r for r in results if isinstance(r, Skipped)],
    )


# --- broadcasts ---------------------------------------------------------------------------------


def broadcasts_of(workflow: Mapping[str, Any]) -> list[BroadcastDef]:
    return [
        BroadcastDef(flow=f["key"], key=b["key"], label=b["label"], stages=list(b["stages"]))
        for f in workflow.get("flows", [])
        for b in f.get("broadcasts") or []
    ]


async def broadcast(
    ctx: ClientContext,
    by: UUID | None,
    by_kind: Literal["client", "owner"],
    key: str,
    f: CaseFilter,
) -> BroadcastOut:
    """Open broadcast `key`'s step in the cases the filter selects (no stage and no fields: every
    case in its stages). 404 for a broadcast the live release doesn't have, 422 for a stage it
    doesn't open in. A held case is left out (the engine correlates to active executions only)."""
    workflow = (await _active(ctx)).workflow
    flow = check_filter(workflow, f)
    b = next((x for x in flow.get("broadcasts") or [] if x["key"] == key), None)
    if b is None:
        raise NotFound("No such broadcast in the live release")
    if f.stage is not None and f.stage not in b["stages"]:
        raise UnprocessableContent(
            "The broadcast doesn't open in that stage",
            errors=[FieldError(path="/filter/stage", message="Not one of the broadcast's stages")],
        )
    stages = [f.stage] if f.stage else list(b["stages"])
    reached: dict[str, list[str]] = {}
    if f.stage is None and not f.fields:
        for st in stages:
            took = await ctx.operaton.correlate_everywhere(broadcast_message(f.flow, key, st))
            found = await ctx.operaton.process_instances(sorted(set(took)))
            for code in {i.get("businessKey") for i in found if i.get("businessKey")}:
                reached.setdefault(str(code), []).append(st)
    else:
        async with ctx.db.connect() as conn:
            chosen = await select(conn, f)
        for case in chosen:
            for st in stages:
                message = broadcast_message(f.flow, key, st)
                if await ctx.operaton.correlate_all(message, case.code, {}):
                    reached.setdefault(case.code, []).append(st)
    async with ctx.db.begin() as conn:
        known = await tasks._cases_by_code(conn, reached)
        for code, done in sorted(reached.items()):
            case = known.get(code)
            if case is None or case.flow != f.flow:
                continue
            for st in done:
                await conn.execute(
                    text(
                        "insert into app.case_broadcasts (case_id, broadcast, label, stage,"
                        " by_user, by_kind) values (:c, :b, :l, :s, :u, :k)"
                    ),
                    {"c": case.id, "b": key, "l": b["label"], "s": st, "u": by, "k": by_kind},
                )
    return BroadcastOut(broadcast=key, cases=sorted(reached))


# --- routes -------------------------------------------------------------------------------------

routes = APIRouter(
    prefix="/app/admin", tags=["app"], dependencies=[Depends(client_context), Depends(client_admin)]
)
Admin = Annotated[UUID, Depends(client_admin)]


@routes.post("/bulk/select")
async def post_select(body: CaseFilter, ctx: ClientCtx) -> SelectedOut:
    """The cases a filter selects by flow and start fields (the stage is applied when acting):
    what the client admin checks before a bulk action. 422 at an unknown stage or field."""
    return SelectedOut(cases=[c.code for c in await selected(ctx, body)])


@routes.post("/bulk/hold")
async def post_bulk_hold(body: BulkIn, ctx: ClientCtx, uid: Admin) -> BulkOut:
    """Put every case the filter selects on hold, with the reason each case shows (issue 248).
    Their tasks can't be submitted until resumed. Client admins only."""
    return await bulk_hold(ctx, uid, body, True)


@routes.post("/bulk/resume")
async def post_bulk_resume(body: BulkIn, ctx: ClientCtx, uid: Admin) -> BulkOut:
    """Resume every held case the filter selects, with a reason. Client admins only."""
    return await bulk_hold(ctx, uid, body, False)


@routes.get("/broadcasts")
async def get_broadcasts(ctx: ClientCtx) -> list[BroadcastDef]:
    """The live release's broadcasts."""
    return broadcasts_of((await _active(ctx)).workflow)


@routes.post("/broadcasts/{key}")
async def post_broadcast(key: str, body: CaseFilter, ctx: ClientCtx, uid: Admin) -> BroadcastOut:
    """Send broadcast `key` of the filter's flow: its step opens in each selected case that is in
    one of its stages. No stage and no fields: every such case."""
    return await broadcast(ctx, uid, "client", key, body)


owner_routes = owner_router()


@owner_routes.get("/clients/{client_id}/broadcasts")
async def owner_broadcasts(client_id: UUID, ctx: OwnedClient) -> list[BroadcastDef]:
    """The client's live release's broadcasts (the console)."""
    return broadcasts_of((await _active(ctx)).workflow)


@owner_routes.post("/clients/{client_id}/broadcasts/{key}")
async def owner_broadcast(
    client_id: UUID, key: str, body: CaseFilter, ctx: OwnedClient
) -> BroadcastOut:
    """Send a broadcast from the console; each case's activity names the owner."""
    return await broadcast(ctx, None, "owner", key, body)
