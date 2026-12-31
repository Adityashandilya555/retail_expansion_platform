"""Act on many running cases at once (issue 248): hold or resume the cases a client admin ticked,
and broadcast a step to them.

A filter is a flow, optionally a stage of it (the case is in it now) and values of its start form's
fields (e.g. `city = Bengaluru`). `matching` lists the open cases it selects: which are open, and in
the stage, is the engine's to say (the main process, and that stage's, runs); the flow and each
field's latest value come from `app.cases` and `app.case_values`.

A client admin's action names its cases (issue 698): the codes they were shown and ticked, at most
`MAX_CASES`, never a filter. A case that came in since is not touched, and each named one is checked
again: one of another flow, or that left the stage, is in `skipped`, with why.

Bulk hold is issue 220's single hold for each named case, `AT_ONCE` at a time: its main and
stage instances are found by its code and suspended (suspending the main instance doesn't suspend
the stages it called), listed again for a stage that started meanwhile, and put back if any call
fails; `case_on_hold` is set on the main instance and an `app.case_controls` row records the
reason and who, which the activity shows. Resume is the single resume, the same way. Each case is
done (or not) when the call answers, so the response is exact: a case already held (or not held,
for resume), ended, closing or refused by the engine is in `skipped`, with why. (One
`suspended-async` batch would answer before its jobs ran, and a job failing later, for a stage
that ended or started meanwhile, would leave a case held or reported held wrongly.)

A broadcast opens the flow's broadcast step in each case that is in one of its stages. With no
filter (the owner's, from the console) it is one `POST /message` with `all` per stage (as a signal,
it reaches every waiting instance; a message keeps one copy of the step per stage process, since an
event subprocess takes one start event, BpmnParse.parseScopeStartEvent); else a message to each
case by its code. Each case reached gets an `app.case_broadcasts` row with the actor: a client
admin, or the owner from the console.
"""

import asyncio
import logging
import math
from collections.abc import Awaitable, Callable, Mapping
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
from zm_api.operaton import OperatonError
from zm_api.people import client_admin
from zm_compiler import broadcast_message, process_key

_log = logging.getLogger("zm_api.bulk")

MAX_CASES = 500
"""Cases listed at once, and those one bulk action takes at most: more go in batches."""
AT_ONCE = 4
"""Cases a bulk hold or resume works on at the same time: below `VAULT_POOL`, since each keeps a
connection, so other requests of the client get one."""

Value = StrictStr | StrictInt | StrictFloat | StrictBool


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", use_attribute_docstrings=True)


class CaseFilter(_Model):
    flow: str
    stage: str | None = None
    """One of the flow's own stages: only cases in it now."""
    fields: dict[str, Value] = {}
    """Start-form field → the value the case recorded, e.g. `{"city": "Bengaluru"}`."""


class SelectIn(CaseFilter):
    after: str | None = None
    """The last code of the batch before: the next 500, older than it."""


class CasesIn(_Model):
    """The cases to act on, by name (issue 698)."""

    flow: str
    stage: str | None = None
    """One of the flow's own stages: a case that isn't in it any more is skipped."""
    codes: Annotated[list[str], Field(min_length=1, max_length=MAX_CASES)]


class BulkIn(CasesIn):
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


class SelectedCase(_Model):
    code: str
    title: str
    stages: list[str]
    """The names of the stages it is in now."""


class SelectedOut(_Model):
    cases: list[SelectedCase]
    """The open cases the filter selects, newest first, at most 500 (`after` lists the next)."""
    total: int
    """All of them, however many are listed."""
    more: bool
    """Older ones follow the last one listed."""


class BroadcastOut(_Model):
    broadcast: str
    cases: list[str]
    """The cases whose stage took the step."""
    skipped: list[Skipped] = []
    """The other cases named, with why."""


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


async def select(conn: AsyncConnection, f: CaseFilter, instances: list[str]) -> list[tasks.Case]:
    """The flow's cases whose main instance is one of `instances` and whose latest value of each
    filter field equals the filter's, newest first; none that is archived. Every value is a bound
    parameter: the field keys are checked against the start form."""
    where = [
        "c.flow_key = :flow",
        "c.archived_at is null",
        "c.process_instance_id = any(:instances)",
    ]
    params: dict[str, Any] = {"flow": f.flow, "instances": instances}
    for i, (key, value) in enumerate(sorted(f.fields.items())):
        where.append(
            f"(select v.value from app.case_values v where v.case_id = c.id and v.field = :f{i}"
            f" order by v.at desc, v.id desc limit 1) = :v{i}"
        )
        params[f"f{i}"], params[f"v{i}"] = key, value
    columns = ", ".join(f"c.{c.strip()}" for c in tasks._CASE_COLUMNS.split(","))
    stmt = text(
        f"select {columns} from app.cases c where {' and '.join(where)}"
        " order by c.created_at desc, c.code desc"
    ).bindparams(*(bindparam(f"v{i}", type_=JSONB) for i in range(len(f.fields))))
    rows = await conn.execute(stmt, params)
    return [tasks.Case(**r) for r in rows.mappings()]


async def _active(ctx: ClientContext) -> releases.ReleaseRow:
    async with ctx.db.connect() as conn:
        release = await releases.active_release(conn)
    if release is None:
        raise NotFound("Nothing has been published yet")
    return release


async def matching(ctx: ClientContext, f: CaseFilter) -> list[tasks.Case]:
    """Every open case the filter selects, newest first. A closing one is left out: only its
    cleanup runs, which nothing here may touch."""
    check_filter((await _active(ctx)).workflow, f)
    main = process_key(ctx.client.slug, f.flow)
    is_open = {"name": "case_status", "operator": "eq", "value": "open"}
    found = await ctx.operaton.find_instances(
        {"processDefinitionKey": main, "variables": [is_open]}
    )
    if f.stage is not None:
        there = await ctx.operaton.find_instances({"processDefinitionKey": f"{main}__{f.stage}"})
        codes = {i.get("businessKey") for i in there}
        found = [i for i in found if i.get("businessKey") in codes]
    async with ctx.db.connect() as conn:
        return await select(conn, f, [i["id"] for i in found])


async def selected(ctx: ClientContext, user_id: UUID, body: SelectIn) -> SelectedOut:
    """A batch of the matching cases as the case list shows them to the user."""
    found = await matching(ctx, body)
    rest = found
    if body.after is not None:
        async with ctx.db.connect() as conn:
            last = (await tasks._cases_by_code(conn, [body.after])).get(body.after)
        if last is None:
            raise UnprocessableContent(
                "No such case", errors=[FieldError(path="/after", message="Unknown case")]
            )
        rest = [c for c in found if (c.created_at, c.code) < (last.created_at, last.code)]
    codes = [c.code for c in rest[:MAX_CASES]]
    rows, _ = await cases.list_cases(ctx, user_id, body.flow, among=codes) if codes else ([], False)
    return SelectedOut(
        cases=[
            SelectedCase(
                code=r.code, title=r.title, stages=[s.name for s in r.stages if s.state == "open"]
            )
            for r in rows
        ],
        total=len(found),
        more=len(rest) > MAX_CASES,
    )


async def named(ctx: ClientContext, body: CasesIn) -> tuple[list[tasks.Case], list[Skipped]]:
    """The cases `body` names, each once, and those that aren't the flow's."""
    codes = list(dict.fromkeys(body.codes))
    async with ctx.db.connect() as conn:
        known = await tasks._cases_by_code(conn, codes)
    mine = [known[c] for c in codes if c in known and known[c].flow == body.flow]
    others = set(codes) - {c.code for c in mine}
    return mine, [Skipped(code=c, why="Not in this flow") for c in codes if c in others]


async def _instances(
    ctx: ClientContext, case: tasks.Case, stage: Mapping[str, Any] | None
) -> list[dict[str, Any]]:
    """The case's running instances, its main one first; 409 when it is archived, has ended or isn't
    in the stage any more."""
    tasks.refuse_archived(case)
    instances = await case_controls._running(ctx, case)
    if stage is not None and not in_stage(ctx, case, instances, stage["key"]):
        raise Conflict(f"Not in {stage['name']} any more")
    return instances


def _key_of(instance: Mapping[str, Any]) -> str:
    return str(instance.get("definitionKey") or str(instance.get("definitionId", "")).split(":")[0])


def in_stage(
    ctx: ClientContext, case: tasks.Case, instances: list[dict[str, Any]], stage: str
) -> bool:
    key = f"{process_key(ctx.client.slug, case.flow)}__{stage}"
    return any(_key_of(i) == key for i in instances)


# --- hold and resume ----------------------------------------------------------------------------


async def each(
    found: list[tasks.Case], act: Callable[[tasks.Case], Awaitable[None]]
) -> tuple[list[str], list[Skipped]]:
    """`act` on each case, a few at a time: the codes it did, and the others with why not."""
    gate = asyncio.Semaphore(AT_ONCE)

    async def one(case: tasks.Case) -> str | Skipped:
        async with gate:
            try:
                await act(case)
            except Conflict as e:  # ended, closing, left the stage, already held, not held
                return Skipped(code=case.code, why=e.detail or "Not changed")
            except ApiError:  # the engine refused: the case was put back as it was
                _log.exception("bulk action: case %s not changed", case.code)
                return Skipped(code=case.code, why="The engine refused: try again")
            except Exception:  # e.g. no database connection: the others' answers still count
                _log.exception("bulk action: case %s failed", case.code)
                return Skipped(
                    code=case.code, why="Something went wrong: check the case before trying again"
                )
            return case.code

    results = await asyncio.gather(*(one(c) for c in found))
    return [r for r in results if isinstance(r, str)], [
        r for r in results if isinstance(r, Skipped)
    ]


def _stage(flow: Mapping[str, Any], key: str | None) -> dict[str, Any] | None:
    return next((s for s in flow["stages"] if s["key"] == key), None)


async def bulk_hold(ctx: ClientContext, user_id: UUID, body: BulkIn, hold: bool) -> BulkOut:
    """Hold (or resume) every case the body names, each through issue 220's single-case hold or
    resume; see the module. `cases` are the ones that changed, and each other one is in `skipped`
    with why."""
    workflow = (await _active(ctx)).workflow
    stage = _stage(check_filter(workflow, CaseFilter(flow=body.flow, stage=body.stage)), body.stage)
    found, others = await named(ctx, body)
    change = case_controls.hold_case if hold else case_controls.resume_case

    async def act(case: tasks.Case) -> None:
        if stage is not None:
            await _instances(ctx, case, stage)
        await change(ctx, case, body.reason, user_id)

    done, skipped = await each(found, act)
    return BulkOut(action="hold" if hold else "resume", cases=done, skipped=others + skipped)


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
    to: CasesIn | CaseFilter,
) -> BroadcastOut:
    """Open broadcast `key`'s step in the cases `to` names, or those a filter selects (no stage and
    no fields: every case in its stages). 404 for a broadcast the live release doesn't have, 422
    for a stage it doesn't open in. A held case is left out (the engine correlates to active
    executions only)."""
    workflow = (await _active(ctx)).workflow
    f = to if isinstance(to, CaseFilter) else CaseFilter(flow=to.flow, stage=to.stage)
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
    skipped: list[Skipped] = []

    async def send(case: tasks.Case) -> None:
        for st in stages:
            message = broadcast_message(f.flow, key, st)
            try:
                took = await ctx.operaton.correlate_all(message, case.code, {})
            except OperatonError as e:
                if e.upstream_type is not None:
                    raise
                # not the engine's own refusal: the step may have opened, and can't be put back
                raise Conflict(
                    "No answer from the engine: check the case before sending again"
                ) from e
            if took:
                reached.setdefault(case.code, []).append(st)

    async def send_named(case: tasks.Case) -> None:
        instances = await _instances(ctx, case, _stage(flow, f.stage))
        if instances[0].get("suspended"):
            raise Conflict(case_controls.HELD)
        await send(case)
        if case.code not in reached:
            raise Conflict("Not in a stage that takes this step")

    if isinstance(to, CasesIn):
        found, others = await named(ctx, to)
        _, missed = await each(found, send_named)
        skipped = others + missed
    elif f.stage is None and not f.fields:
        for st in stages:
            took = await ctx.operaton.correlate_everywhere(broadcast_message(f.flow, key, st))
            running = await ctx.operaton.process_instances(sorted(set(took)))
            for code in {i.get("businessKey") for i in running if i.get("businessKey")}:
                reached.setdefault(str(code), []).append(st)
    else:
        _, skipped = await each(await matching(ctx, f), send)
    # one whose second stage failed did get the step in its first
    skipped = [x for x in skipped if x.code not in reached]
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
    return BroadcastOut(broadcast=key, cases=sorted(reached), skipped=skipped)


# --- routes -------------------------------------------------------------------------------------

routes = APIRouter(
    prefix="/app/admin", tags=["app"], dependencies=[Depends(client_context), Depends(client_admin)]
)
Admin = Annotated[UUID, Depends(client_admin)]


@routes.post("/bulk/select")
async def post_select(body: SelectIn, ctx: ClientCtx, uid: Admin) -> SelectedOut:
    """The open cases a filter selects by flow, stage and start fields, which the client admin
    ticks before a bulk action: 500 at a time, with how many there are. 422 at an unknown stage or
    field."""
    return await selected(ctx, uid, body)


@routes.get("/bulk/options/{flow}")
async def get_options(flow: str, ctx: ClientCtx) -> dict[str, list[str]]:
    """What the flow's start fields that pick from a data list may hold (their other options come
    with `GET /app/ui`), deactivated rows too: a case keeps what was picked. By field."""
    workflow = (await _active(ctx)).workflow
    fields = workflow.get("fields", {})
    out: dict[str, list[str]] = {}
    async with ctx.db.connect() as conn:
        for key in sorted(start_fields(workflow, _raw_flow(workflow, flow))):
            source = fields.get(key, {}).get("options_from")
            if source:
                rows = await conn.execute(
                    text(
                        'select distinct "values" ->> :c as v from app.list_rows'
                        " where list_key = :l and \"values\" ->> :c <> '' order by v"
                    ),
                    {"c": source["label"], "l": source["list"]},
                )
                out[key] = list(rows.scalars())
    return out


@routes.post("/bulk/hold")
async def post_bulk_hold(body: BulkIn, ctx: ClientCtx, uid: Admin) -> BulkOut:
    """Put the named cases on hold, with the reason each case shows (issue 248).
    Their tasks can't be submitted until resumed. Client admins only."""
    return await bulk_hold(ctx, uid, body, True)


@routes.post("/bulk/resume")
async def post_bulk_resume(body: BulkIn, ctx: ClientCtx, uid: Admin) -> BulkOut:
    """Resume the named cases, with a reason. Client admins only."""
    return await bulk_hold(ctx, uid, body, False)


@routes.get("/broadcasts")
async def get_broadcasts(ctx: ClientCtx) -> list[BroadcastDef]:
    """The live release's broadcasts."""
    return broadcasts_of((await _active(ctx)).workflow)


@routes.post("/broadcasts/{key}")
async def post_broadcast(key: str, body: CasesIn, ctx: ClientCtx, uid: Admin) -> BroadcastOut:
    """Send broadcast `key` of the flow: its step opens in each named case that is in one of its
    stages."""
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
