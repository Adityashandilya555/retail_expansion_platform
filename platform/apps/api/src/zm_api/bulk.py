"""Act on many running cases at once (issue 248): hold or resume every case a filter selects, and
broadcast a step to them.

A filter is a flow, optionally a stage of it (the case is in it now) and values of its start form's
fields (e.g. `city = Bengaluru`). The API selects the cases from its own tables: `app.cases` by
flow, then each field's latest value in `app.case_values`; the stage is the engine's to say (a case
is in it while that stage's process instance runs).

Bulk hold builds on issue 220's single hold: each case's main and stage instances are found by its
code (`case_controls._running`; suspending the main instance doesn't suspend the stages it
called), `case_on_hold` is set on each main instance, and one `POST
/process-instance/suspended-async` batch suspends them all; resume activates them the same way.
The batch runs on the job executor, so the cases change seconds later. Each case gets an
`app.case_controls` row with the reason and who did it, which its activity shows like a single
hold. A case already held (or not held, for resume), ended or closing is skipped and said why.

A broadcast opens the flow's broadcast step in each case that is in one of its stages. With no
filter it is one `POST /message` with `all` per stage (as a signal, it reaches every waiting
instance; a message keeps one copy of the step per stage process, since an event subprocess takes
one start event, BpmnParse.parseScopeStartEvent); with a filter, a message to each selected case
by its code. Each case reached gets an `app.case_broadcasts` row with the actor: a client admin,
or the owner from the console.
"""

from collections.abc import Mapping
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictFloat, StrictInt, StrictStr
from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncConnection

from zm_api import case_controls, cases, releases, tasks
from zm_api.context import ClientContext, ClientCtx, client_context, owner_router
from zm_api.drafts import OwnedClient
from zm_api.errors import ApiError, Conflict, FieldError, NotFound, UnprocessableContent
from zm_api.people import client_admin
from zm_compiler import broadcast_message, process_key

MAX_CASES = 500
"""Cases one bulk action selects at most (shortcut, as the case list's 500)."""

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
    batch_id: str | None = None
    """The engine's batch: the cases change once its jobs ran."""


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
    return flow


async def select(conn: AsyncConnection, f: CaseFilter) -> list[tasks.Case]:
    """The flow's cases whose latest value of each filter field equals the filter's, newest
    first. Every value is a bound parameter: the field keys are checked against the start form."""
    where, params = ["c.flow_key = :flow"], {"flow": f.flow, "max": MAX_CASES}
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
    """Hold (or resume) every case the filter selects, in one engine batch; see the module."""
    action: Literal["hold", "resume"] = "hold" if hold else "resume"
    found = await selected(ctx, body.filter)
    targets: list[tuple[tasks.Case, list[dict[str, Any]]]] = []
    skipped: list[Skipped] = []
    for case in found:
        try:
            instances = await case_controls._running(ctx, case)
        except Conflict:
            skipped.append(Skipped(code=case.code, why="The case has ended"))
            continue
        if body.filter.stage and not in_stage(ctx, case, instances, body.filter.stage):
            continue  # not in the stage: not selected
        if bool(instances[0].get("suspended")) == hold:
            why = "Already on hold" if hold else "Not on hold"
            skipped.append(Skipped(code=case.code, why=why))
            continue
        if hold and await cases.status_of(ctx, case) == "closing":  # as `_not_closing`
            skipped.append(Skipped(code=case.code, why="The case is closing"))
            continue
        targets.append((case, instances))
    if not targets:
        return BulkOut(action=action, cases=[], skipped=skipped)
    flagged: list[tasks.Case] = []
    try:
        for case, _ in targets:
            await ctx.operaton.set_variables(
                case.process_instance_id, {case_controls.ON_HOLD: hold}
            )
            flagged.append(case)
        ids = [i["id"] for _, instances in targets for i in instances]
        batch = await ctx.operaton.suspend_async(ids, hold)
    except BaseException:
        for case in flagged:  # the flag back, as a single hold puts it back
            try:
                await ctx.operaton.set_variables(
                    case.process_instance_id, {case_controls.ON_HOLD: not hold}
                )
            except ApiError:
                pass
        raise
    async with ctx.db.begin() as conn:
        for case, _ in targets:
            await conn.execute(
                text(
                    "insert into app.case_controls (case_id, action, reason, by_user)"
                    " values (:c, :a, :r, :u)"
                ),
                {"c": case.id, "a": action, "r": body.reason, "u": user_id},
            )
    batch_id = batch.get("id") if isinstance(batch, dict) else None
    return BulkOut(
        action=action,
        cases=[c.code for c, _ in targets],
        skipped=skipped,
        batch_id=str(batch_id) if batch_id else None,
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
