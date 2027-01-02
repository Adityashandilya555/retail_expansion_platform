"""Open cases of a flow the draft drops (issue 526).

Publish refuses a release without a flow that still has open cases: they would have no flow, case
page or KPIs. The Publish dialog lists them here, and the owner closes them (`endings.end_case`),
moves them to a stage of another flow (`change_flow`), or, while the client rehearses, deletes
them (`endings.delete_case`). The dialog sends a few at a time and each answers for itself, so one
that fails doesn't stop the rest.

The list is the engine's, as Publish counts them. A process instance no case points at (a start, a
move or a delete that failed half-way) is in it as a leftover, and any of the actions removes it.
A case whose delete stopped once its process was gone is added from the database: it can only be
deleted again.
"""

import logging
from collections.abc import Mapping
from contextlib import AsyncExitStack
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Literal, Self
from uuid import UUID

from fastapi import Path
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import text

from zm_api import (
    case_controls,
    cases,
    endings,
    handovers,
    imports,
    limits,
    releases,
    tasks,
    uniques,
)
from zm_api.context import ClientContext, OwnerCtx, owner_router
from zm_api.drafts import OwnedClient
from zm_api.errors import ApiError, Conflict, NotFound, UnprocessableContent
from zm_api.operaton import Json, time_of
from zm_api.releases import ReleaseRow
from zm_compiler import process_key
from zm_schema.coverage import reaches_nobody
from zm_schema.versioning import upgrade

_log = logging.getLogger(__name__)

AT_ONCE = 20
"""Cases one request acts on."""
STARTING = timedelta(minutes=10)
"""An instance without a case this young may be a case that is just starting."""


class DroppedCaseOut(BaseModel):
    model_config = ConfigDict(use_attribute_docstrings=True)

    instance_id: str
    code: str
    release_version: int | None
    """Null for a leftover."""
    leftover: bool
    """A process of the engine that no case points at."""
    closing: bool
    """Closed already: its clean-up steps still run. Closing it without them ends it now."""
    half_deleted: bool
    """Its process is gone and its data isn't, as when a delete stopped half-way: deleting it again
    removes the rest, and nothing else can be done with it."""


class TargetStageOut(BaseModel):
    key: str
    name: str


class TargetFlowOut(BaseModel):
    flow: str
    name: str
    stages: list[TargetStageOut]


class DroppedFlowOut(BaseModel):
    flow: str
    name: str
    cases: list[DroppedCaseOut]


class DroppedFlowsOut(BaseModel):
    model_config = ConfigDict(use_attribute_docstrings=True)

    flows: list[DroppedFlowOut]
    """The flows the draft drops that still have open cases: Publish waits for them."""
    targets: list[TargetFlowOut]
    """Where their cases can move: the live release's flows the draft keeps."""
    can_delete: bool
    """Only while the client rehearses."""


class DroppedCasesIn(BaseModel):
    model_config = ConfigDict(use_attribute_docstrings=True)

    action: Literal["close", "move", "delete"]
    instances: Annotated[list[str], Field(min_length=1, max_length=AT_ONCE)]
    """The `instance_id`s to act on."""
    reason: case_controls.Reason | None = None
    """Required to close or move; shown in each case's activity."""
    skip_cleanup: bool = False
    """close: without the finished stages' clean-up steps."""
    to_flow: str | None = None
    to_stage: str | None = None

    @model_validator(mode="after")
    def _complete(self) -> Self:
        if self.action != "delete" and not self.reason:
            raise ValueError("Say why")
        if self.action == "move" and not (self.to_flow and self.to_stage):
            raise ValueError("Pick the flow and the stage the cases move to")
        return self


class DroppedFailure(BaseModel):
    code: str
    reason: str


class DroppedDoneOut(BaseModel):
    done: list[str]
    failed: list[DroppedFailure]


# --- the list ------------------------------------------------------------------------------------


async def _dropped(ctx: ClientContext) -> tuple[ReleaseRow | None, list[dict[str, Any]], set[str]]:
    """The live release, its flows the draft lacks, and the draft's flow keys."""
    async with ctx.db.connect() as conn:
        live = await releases.active_release(conn)
        draft = await releases.get_draft(conn)
    kept = {f.get("key") for f in (draft or {}).get("flows") or [] if isinstance(f, dict)}
    if live is None or draft is None:
        return live, [], kept
    return live, [f for f in live.workflow["flows"] if f["key"] not in kept], kept


async def _open(ctx: ClientContext, flow: str) -> list[DroppedCaseOut]:
    """The flow's running processes, and in rehearsal the cases a delete left without one."""
    known: list[str] = []
    if ctx.client.stage == "rehearsal":  # read before the engine: a case that starts now has one
        async with ctx.db.connect() as conn:
            of_flow = "select process_instance_id from app.cases where flow_key = :f"
            known = list((await conn.execute(text(of_flow), {"f": flow})).scalars())
    found = await ctx.operaton.find_instances(
        {"processDefinitionKey": process_key(ctx.client.slug, flow)}
    )
    running = {i["id"] for i in found}
    ids = [*running, *(i for i in known if i and i not in running)]
    if not ids:
        return []
    async with ctx.db.connect() as conn:  # read again: a case that moved on points elsewhere
        rows = await conn.execute(
            text(
                "select process_instance_id as id, code, release_version from app.cases"
                " where process_instance_id = any(:ids)"
            ),
            {"ids": ids},
        )
        mine = {r.id: r for r in rows}
    status = cases._by_instance(await cases.history_variables(ctx, ids, ["case_status"]))
    out = [
        DroppedCaseOut(
            instance_id=i["id"],
            code=mine[i["id"]].code if i["id"] in mine else str(i.get("businessKey") or i["id"]),
            release_version=mine[i["id"]].release_version if i["id"] in mine else None,
            leftover=i["id"] not in mine,
            closing=cases.case_status(status.get(i["id"], {})) in ("closing", "closed"),
            half_deleted=False,
        )
        for i in found
    ] + [
        DroppedCaseOut(
            instance_id=i,
            code=r.code,
            release_version=r.release_version,
            leftover=False,
            closing=False,
            half_deleted=True,
        )
        for i, r in mine.items()
        # an ended case keeps how it ended in the engine's history
        if i not in running and cases.case_status(status.get(i, {})) == "open"
    ]
    return sorted(out, key=lambda c: (c.code, c.instance_id))


async def listed(ctx: ClientContext) -> DroppedFlowsOut:
    live, gone, kept = await _dropped(ctx)
    flows = [
        DroppedFlowOut(flow=f["key"], name=f["name"], cases=found)
        for f in gone
        if (found := await _open(ctx, f["key"]))
    ]
    targets = [
        TargetFlowOut(
            flow=f["key"],
            name=f["name"],
            stages=[
                TargetStageOut(key=s["key"], name=s["name"])
                for s in imports.flow_stages(live.workflow, f["key"])
            ],
        )
        for f in (live.workflow["flows"] if live and flows else [])
        if f["key"] in kept
    ]
    can_delete = ctx.client.stage == "rehearsal"
    return DroppedFlowsOut(flows=flows, targets=targets, can_delete=can_delete)


# --- the actions ---------------------------------------------------------------------------------


async def act(ctx: ClientContext, flow: str, body: DroppedCasesIn, by: UUID) -> DroppedDoneOut:
    """The action on each of the cases, one after the other."""
    if body.action == "delete" and ctx.client.stage != "rehearsal":
        raise Conflict(endings.ONLY_REHEARSAL)
    live, gone, kept = await _dropped(ctx)
    if live is None or flow not in {f["key"] for f in gone}:
        raise NotFound("The draft doesn't drop this flow")
    if body.action == "move" and body.to_flow not in kept:
        raise UnprocessableContent("The draft drops that flow too")
    open_now = {c.instance_id: c for c in await _open(ctx, flow)}
    done: list[str] = []
    failed: list[DroppedFailure] = []
    for instance in dict.fromkeys(body.instances):
        c = open_now.get(instance)
        if c is None:
            continue  # ended meanwhile: nothing left to do
        try:
            await _one(ctx, c, live, body, by)
            done.append(c.code)
            # a deleted case takes its own records with it, so who did it is kept in the log
            _log.info(
                "dropped flow: %s",
                "leftover removed" if c.leftover else body.action,
                extra={
                    "client": ctx.client.slug,
                    "owner": str(by),
                    "case": c.code,
                    "instance": c.instance_id,
                },
            )
        except ApiError as e:
            failed.append(DroppedFailure(code=c.code, reason=e.detail))
    return DroppedDoneOut(done=done, failed=failed)


async def _one(
    ctx: ClientContext, c: DroppedCaseOut, live: ReleaseRow, body: DroppedCasesIn, by: UUID
) -> None:
    if c.leftover:
        await _remove_leftover(ctx, c)
    elif body.action == "delete":
        await endings.delete_case(ctx, c.code)
    elif c.half_deleted:
        raise Conflict("Its delete stopped half-way: delete it to remove the rest")
    elif body.action == "close":
        await endings.end_case(
            ctx,
            c.code,
            body.reason or "",
            by=by,
            by_kind="owner",
            skip_cleanup=body.skip_cleanup,
            archived=True,
        )
    else:
        await change_flow(
            ctx, c.code, live, body.to_flow or "", body.to_stage or "", body.reason or "", by
        )


async def _remove_leftover(ctx: ClientContext, c: DroppedCaseOut) -> None:
    async with ctx.db.begin() as conn:
        try:
            case = await endings.locked(conn, c.code)
        except NotFound:
            case = None
        if case is not None and case.process_instance_id == c.instance_id:
            raise Conflict("This case has just started: look again")
        if case is None:  # a start writes its case just after its instance
            found = await ctx.operaton.history_instance(c.instance_id)
            if datetime.now(UTC) - time_of(found["startTime"]) < STARTING:
                raise Conflict("It may be a case that is just starting: try again in 10 minutes")
        try:
            await ctx.operaton.delete_process_instance(c.instance_id)
        except NotFound:
            pass


# --- to another flow -----------------------------------------------------------------------------


async def change_flow(
    ctx: ClientContext,
    code: str,
    release: ReleaseRow,
    flow_key: str,
    stage: str,
    reason: str,
    by: UUID,
) -> None:
    """Move the open case to `stage` of another flow of `release`, keeping its code, values, files
    and comments: a new main instance starts there, as an imported case's does, with the stages
    before it done, and the old one goes. The case points at the new one in the same transaction
    that starts it. If only the old one's removal fails it is a leftover, removed on the next try.
    The old one is paused meanwhile, so no step is done there whose values the new one never gets.
    """
    flow = tasks._flow(release.workflow, flow_key)
    if flow is None or flow_key not in release.process_keys:
        raise NotFound("No such flow")
    own = imports.flow_stages(release.workflow, flow_key)
    names = {s["key"]: s["name"] for s in own}
    if stage not in names:
        raise UnprocessableContent("No such stage in that flow")
    before, finished = imports.stage_tokens(own, [stage])
    engine, started = ctx.operaton, ""
    try:
        async with (
            AsyncExitStack() as until_saved,
            uniques.said(ctx, None, (), "/to_stage"),
            ctx.db.begin() as conn,
        ):
            case = await endings.locked(conn, code)
            old = case.process_instance_id
            if case.flow == flow_key:
                raise Conflict("The case is in that flow already")
            if await cases.status_of(ctx, case) != "open":
                raise Conflict("Only an open case can move to another flow")
            held = bool(await engine.variable(old, case_controls.ON_HOLD))
            await until_saved.enter_async_context(endings.paused(ctx, case))
            saving = await conn.execute(
                text(
                    "select 1 from app.submissions where case_id = :c"
                    " and status in ('pending', 'completed') limit 1"
                ),
                {"c": case.id},
            )
            if saving.first() is not None:
                raise Conflict("A step of it is still being saved: try again")
            was = (await tasks._workflows(conn, [case.release_version]))[case.release_version]
            await uniques.live(conn, case.id)  # its lock before the case's row, as every write does
            await conn.execute(
                text(
                    "update app.cases set flow_key = :f, release_version = :v, status_key = null,"
                    " status_label = null, status_at = null where id = :c"
                ),
                {"f": flow_key, "v": release.version, "c": case.id},
            )
            await conn.execute(  # the old flow's (issue 465)
                text("delete from app.case_statuses where case_id = :c"), {"c": case.id}
            )
            # its values count under the new flow's unique rules (#481), or the move is refused
            await conn.execute(
                text("delete from app.unique_values where case_id = :c"), {"c": case.id}
            )
            await uniques.recheck(conn, case.id)
            await uniques.settle(conn, case.id)
            values = await tasks.latest_values(
                conn, case.id, list(release.workflow.get("fields", {}))
            )
            _refuse_nobody(release.workflow, flow, names[stage], finished, values)
            await _stages_done(conn, case.id, finished)
            label = next((f["name"] for f in was["flows"] if f["key"] == case.flow), case.flow)
            said = f"{label} to {flow['name']}, {names[stage]}: {reason}"
            await endings.record_control(conn, case.id, "change_flow", said, by, "owner")
            definition = await engine.definition_in(
                release.deployment_id, release.process_keys[flow_key]
            )
            new = await engine.start(
                definition["id"],
                business_key=code,
                values={
                    **await _start_values(handovers.reading(ctx, conn), release, flow, values, old),
                    **imports.done_marks(release.workflow, flow_key, finished),
                    **imports.passes(release.workflow, flow_key, definition["id"]),
                    "case_status": "open",
                    "stage": names[stage],
                },
                before=before,
            )
            started = new["id"]
            if held:  # it stays on hold
                await case_controls.suspend_case(engine, code, started, [new])
            await conn.execute(
                text("update app.cases set process_instance_id = :i where id = :c"),
                {"i": started, "c": case.id},
            )
    except BaseException:
        if started:  # the case still points at the old one
            try:
                await engine.delete_process_instance(started)
            except ApiError:
                _log.exception("couldn't remove the unused instance of %s", code)
        raise
    try:
        await engine.delete_process_instance(old)
    except NotFound:
        pass


def _refuse_nobody(
    workflow: Mapping[str, Any],
    flow: Mapping[str, Any],
    stage: str,
    finished: list[str],
    values: Mapping[str, Any],
) -> None:
    """422 when a step would reach nobody: the case lacks the field that says who gets it, as the
    forms that ask for it belong to stages it skips."""
    held = {k for k, v in values.items() if v not in (None, "", [])}
    labels = tasks.field_labels(workflow, workflow.get("fields", {}))
    if found := reaches_nobody(upgrade(dict(workflow)), flow["key"], finished, held):
        raise UnprocessableContent(
            "; ".join(
                f"It has no {labels.get(f, f)}, which says who gets '{step}'" for step, f in found
            )
            + f", and no step from {stage} on asks for it first"
        )


async def _start_values(
    ctx: ClientContext,
    release: ReleaseRow,
    flow: Mapping[str, Any],
    values: Mapping[str, Any],
    old: str,
) -> Json:
    """What a case of the flow starts with (`tasks.start_case`), from the values the case has;
    whoever started it stays its initiator, and its approvers above them are the new flow's."""
    initiator = await ctx.operaton.variable(old, "initiator")
    groups = await ctx.operaton.variable(old, "initiator_groups")
    names = tasks.flow_routing_names(release.routing_vars, flow)
    counts = tasks.count_names(release.workflow)
    return {
        **dict.fromkeys(names),
        **{n: tasks.rows_value(n, None) for n in names & counts},
        **tasks.routing_values(
            names,
            await tasks.groups_too(ctx, release.workflow, values),
            encode=tasks.encodes_lists(release.workflow),
            counts=counts,
        ),
        **tasks.initiator_up(
            release.workflow, flow, [g for g in str(groups or "").split(",") if g]
        ),
        **await tasks.managers(ctx, flow, "initiator", initiator),
        **await tasks.field_managers(ctx, flow, values),
        "initiator": initiator,
        "initiator_groups": groups,
        **await limits.at_start(ctx, release.workflow),
    }


async def _stages_done(conn: Any, case_id: UUID, finished: list[str]) -> None:
    """The new flow's stages before the case's read as done without a run, like an imported
    case's; the old flow's runs, whose stage names may repeat, no longer count."""
    for table in ("case_stage_imports", "case_instances"):
        await conn.execute(text(f"delete from app.{table} where case_id = :c"), {"c": case_id})
    for k in finished:
        await conn.execute(
            text("insert into app.case_stage_imports (case_id, stage) values (:c, :s)"),
            {"c": case_id, "s": k},
        )


# --- API -----------------------------------------------------------------------------------------

routes = owner_router()
DROPPED = "/clients/{client_id}/draft/dropped-flows"


@routes.get(DROPPED)
async def get_dropped_flows(client_id: UUID, ctx: OwnedClient) -> DroppedFlowsOut:
    """The flows the draft drops that still have open cases, each case listed, and what may be
    done with them before Publish."""
    return await listed(ctx)


@routes.post(DROPPED + "/{flow}/cases")
async def post_dropped_cases(
    client_id: UUID,
    flow: Annotated[str, Path()],
    body: DroppedCasesIn,
    ctx: OwnedClient,
    owner: OwnerCtx,
) -> DroppedDoneOut:
    """Close, move or (in rehearsal only) delete up to 20 open cases of a flow the draft drops.
    Each answers for itself: `failed` says why it didn't go."""
    return await act(ctx, flow, body, owner.owner_id)
