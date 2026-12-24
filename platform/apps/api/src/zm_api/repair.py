"""Repair a case (#243): move it to a stage, skip a stage, or reopen a closed (or rejected) one.

All three act on the case's main process instance, as the service account, through Operaton's
process instance modification (`POST /process-instance/{id}/modification`) and restart
(`POST /process-definition/{id}/restart`), on the release the case runs. Neither skips listeners
or IO mappings. The stages are `call_<stage>` call activities of the main process:

- **move** cancels the running stages (`branches`, or by default every one before or after the
  target) and starts the target stage. A stage apart from the target (beside it, waiting for a
  step, #409, or one a start rule may start early, #394) keeps running by default: nothing would
  start it again, and the case's end would wait for it for ever. Cancelled by name, it starts
  again at its entry (#410). Only for
  #367's "Reopen the stage" (`restart_running`), to a stage running now it modifies that stage's
  own process instead: back to its start, its open steps cancelled, in one request (a lone cancel
  would end the stage and the case goes on), and its call activity never restarted (that would
  leave two of its process); the other stages keep running;
- **skip** cancels a running stage and continues after it;
- **reopen** restarts a closed case's main process (a new instance with the same business key
  and last variables) at the stage, with the parallel branches the close cancelled.

A move or skip is one modification: refused, it changes nothing. A reopen starts a new instance,
so the old one is kept in `app.case_instances` and `app.cases.process_instance_id` follows. The
engine is called first and the repair is recorded (`app.case_repairs`, vault migration 0020)
only after it succeeded. One repair at a time per case: a transaction holding
`pg_advisory_xact_lock` on the case spans the plan, the engine call and the record, so a retry or
a double submit plans from the state the first one left (a reopen's new instance is relinked at
once, before any later step can fail).

Who may repair is the flow's `repair_by` (a level entry: any member at or above it; a role entry:
the role's holders, #511); unset, nobody in the client. No department name is special. A platform
owner always may, through the console.
"""

import logging
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, StringConstraints
from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import JSONB

from zm_api import cases, step_gates, tasks, uniques
from zm_api.context import ClientContext
from zm_api.errors import Conflict, FieldError, Forbidden, NotFound, UnprocessableContent
from zm_api.operaton import Json, OperatonError, variables
from zm_compiler import process_key
from zm_compiler.compile import subflow_process_key
from zm_schema.blocks import waiting_steps
from zm_schema.models import after_keys, after_step, after_triggers, gated

_log = logging.getLogger(__name__)

Action = Literal["move", "skip", "reopen"]
Kind = Literal["client", "owner"]


class RepairIn(BaseModel):
    action: Action
    stage: str
    """The stage to move to, skip or reopen at."""
    branches: list[str] | None = None
    """move: cancel only these running stages; none: every running one before or after the
    target (one beside it keeps running)."""
    reason: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
    """Shown in the case's activity."""


class RepairOut(BaseModel):
    id: int
    case_code: str
    process_instance_id: str
    """The case's main process instance now: a reopen's is a new one."""


class CancelOut(BaseModel):
    task_id: str
    name: str
    stage: str


class RepairPreviewOut(BaseModel):
    model_config = ConfigDict(use_attribute_docstrings=True)

    cancels: list[CancelOut]
    """The open tasks the repair would cancel."""
    starts: list[str]
    """The stages that would start."""
    notes: list[str] = []
    """What the repair means for the stages' cleanup (issue 247), and the stages that waited for
    a step of the stage moved back to and have started, which it doesn't stop (issue 410)."""


class RepairStageOut(BaseModel):
    key: str
    name: str


# --- who may repair (pure) ---------------------------------------------------------------------


def may_repair(
    workflow: Mapping[str, Any],
    flow_key: str,
    memberships: Mapping[str, int],
    roles: Iterable[str] = (),
) -> bool:
    """True if a user with `memberships` (department → level) and `roles` may repair cases of the
    flow: some entry of its `repair_by` is met (a level entry: same department, level at least the
    entry's, as `reassign.may_reassign`; a role entry: they hold the role). Unset, nobody: only
    platform owners, through the console (#511: no department name is special)."""
    entries = (tasks._flow(workflow, flow_key) or {}).get("repair_by") or []
    held = set(roles)
    return any(
        e["role"] in held if "role" in e else memberships.get(e["department"], 0) >= e["level"]
        for e in entries
    )


def require(
    workflow: Mapping[str, Any],
    flow_key: str,
    memberships: Mapping[str, int],
    roles: Iterable[str] = (),
) -> None:
    """403 unless `may_repair`."""
    if not may_repair(workflow, flow_key, memberships, roles):
        raise Forbidden("You can't repair this case")


# --- the plan ----------------------------------------------------------------------------------


@dataclass(frozen=True)
class Plan:
    action: Action
    stage: str
    instance_id: str
    """The main process instance the repair acts on."""
    definition_id: str | None
    """reopen: the definition to restart."""
    instructions: list[Json]
    cancelled: list[dict[str, Any]]
    """`{activity_instance_id, stage, task_ids}` per stage run cancelled (recorded)."""
    cancels: list[CancelOut]
    starts: list[str]
    notes: list[str] = field(default_factory=list)
    """What the repair means for the stages' cleanup (issue 247)."""


def _stage_key(activity_id: str) -> str:
    return activity_id.removeprefix("call_")


def _running(node: Mapping[str, Any]) -> list[tuple[str, str]]:
    """(instance id, stage) of the running stage call activities in an activity tree, and of the
    stages waiting to start (#261: a transition instance before `call_<k>`, stuck or not)."""
    out: list[tuple[str, str]] = []
    for child in node.get("childTransitionInstances", []):
        if str(child.get("activityId", "")).startswith("call_"):
            out.append((child["id"], _stage_key(child["activityId"])))
    for child in node.get("childActivityInstances", []):
        if str(child.get("activityId", "")).startswith("call_"):
            out.append((child["id"], _stage_key(child["activityId"])))
        out += _running(child)
    return out


def _waiting(node: Mapping[str, Any]) -> set[str]:
    """The ids of the tree's transition instances: they're cancelled by `transitionInstanceId`."""
    out = {str(t.get("id")) for t in node.get("childTransitionInstances", [])}
    for child in node.get("childActivityInstances", []):
        out |= _waiting(child)
    return out


def _cancel(instance_id: str, waiting: set[str]) -> Json:
    kind = "transitionInstanceId" if instance_id in waiting else "activityInstanceId"
    return {"type": "cancel", kind: instance_id}


def _before(stages: list[Mapping[str, Any]], key: str) -> set[str]:
    """Every stage that runs before `key`."""
    return {s["key"] for s in stages if key in cases._after(stages, s["key"])}


def _start(stage: str) -> Json:
    return {"type": "startBeforeActivity", "activityId": f"call_{stage}"}


def _joins(
    stages: list[Mapping[str, Any]], starts: set[str], standing: set[str], done: set[str]
) -> list[Json]:
    """The tokens a parallel join needs. `join_<k>` fires once it holds a token per incoming
    branch; a branch that is done and neither restarted (`starts`) nor still running (`standing`)
    won't send another, so each such branch gets one `startBeforeActivity join_<k>` (one token per
    instruction), for every join a started stage feeds."""
    out: list[Json] = []
    for s in stages:
        if gated(s):
            continue  # #409: it waits at a state-based gate of its own, with no join
        before = after_keys(s.get("after", []))
        if len(before) < 2 or s["key"] in starts or not starts & set(before):
            continue
        out += [
            {"type": "startBeforeActivity", "activityId": f"join_{s['key']}"}
            for p in before
            if p in done and p not in starts and p not in standing
        ]
    return out


def _entry(stages: list[Mapping[str, Any]], early: set[str], key: str) -> str:
    """Where a stage's branch starts: a gated stage (#409, #546) or one a start rule may start
    early (#394) waits at a gate of its own from the case's start; any other at its call."""
    if key in early:
        return f"early_{key}"
    return f"after_{key}" if gated(next(s for s in stages if s["key"] == key)) else f"call_{key}"


def _apart(stages: list[Mapping[str, Any]], early: set[str], stage: str) -> set[str]:
    """The stages the case won't reach again once it runs from `stage`: neither before it nor
    after it as compiled. A gated stage (#409, #546) or one a start rule may start early (#394)
    starts from the case's start, so no stage leads to it."""
    preds = {
        s["key"]: (set() if s["key"] in early or gated(s) else set(after_keys(s.get("after", []))))
        for s in stages
    }

    def reach(k: str, step: Any) -> set[str]:
        found: set[str] = set()
        todo = [k]
        while todo:
            for n in step(todo.pop()):
                if n not in found:
                    found.add(n)
                    todo.append(n)
        return found

    before = reach(stage, lambda k: preds.get(k, ()))
    after = reach(stage, lambda k: [j for j, p in preds.items() if k in p])
    return set(preds) - before - after - {stage}


def _milestone_notes(stages: list[Mapping[str, Any]], stage: str, started: set[str]) -> list[str]:
    """#410: a milestone's mark (#409) is never unset, so moving back to its stage, or before it,
    doesn't stop a stage that waited for it and has started (`started`: running on, or done)."""
    names = {s["key"]: s.get("name", s["key"]) for s in stages}
    return [
        f"{s['name']} has already started; moving {names[ms]} back won't stop it"
        for s in stages
        if s["key"] in started
        for ms in dict.fromkeys(a["stage"] for a in _step_refs(s))
        if stage == ms or stage in _before(stages, ms)
    ]


def _step_refs(stage: Mapping[str, Any]) -> list[Any]:
    """The steps of other stages that `stage`, or a step of it (issue 548), waits for."""
    waits = [stage, *waiting_steps(stage)]
    refs = [a for w in waits for a in after_triggers(w.get("after", [])) if after_step(a)]
    return [a for a in refs if a["stage"] != stage["key"]]


async def _done(ctx: ClientContext, case: tasks.Case) -> set[str]:
    """The stages whose last run, over all the case's main instances, finished (not cancelled)."""
    async with ctx.db.connect() as conn:
        ids = await cases.instances(conn, case)
    last: dict[str, Json] = {}
    for i in ids:
        for a in await ctx.operaton.history_activities(i):  # sorted by start
            # a stage skipped by its run_if (#216) passed `skip_<k>`, not `call_<k>`: done too
            last[_stage_key(str(a.get("activityId", "")).removeprefix("skip_"))] = a
    return {k for k, a in last.items() if a.get("endTime") and not a.get("canceled")}


async def plan(
    ctx: ClientContext,
    case: tasks.Case,
    action: Action,
    stage: str,
    branches: list[str] | None = None,
    *,
    restart_running: bool = False,
) -> Plan:
    """What the repair would do, from the engine's state now; changes nothing. 422 for a stage the
    flow doesn't have, 409 when the case or the stage isn't in a state the action needs.
    `restart_running`: a move to a running stage restarts it alone (#367's caller only)."""
    async with ctx.db.connect() as conn:
        workflow = (await tasks._workflows(conn, [case.release_version]))[case.release_version]
        earlier = await _repaired_ids(conn, case.id)
    flow = tasks._flow(workflow, case.flow)
    if flow is None:
        raise NotFound("No such case")
    inside = {s["key"]: s["via"] for s in flow["stages"] if s.get("via")}
    if stage in inside:  # the engine runs a sub-flow as one call activity of the main process
        use = inside[stage]
        raise Conflict(f"Stage '{stage}' is inside sub-flow '{use}': move or skip '{use}' instead")
    stages = _entries(workflow, case.flow)
    if stage not in {s["key"] for s in stages}:
        raise UnprocessableContent(
            "No such stage", errors=[FieldError(path="/stage", message="Not a stage of this flow")]
        )
    status = await cases.status_of(ctx, case)
    if action == "reopen":
        return await _plan_reopen(ctx, case, stages, stage, status, earlier)
    if status != "open":
        raise Conflict("Only an open case can be moved or have a stage skipped")
    tree = await ctx.operaton.activity_instances(case.process_instance_id)
    running, waiting = _running(tree), _waiting(tree)
    on = {k for _, k in running}
    open_tasks = await ctx.operaton.all_tasks({"processInstanceBusinessKey": case.code})
    if action == "move" and stage in on and restart_running:
        return await _plan_restart(ctx, case, stage, branches, on, open_tasks, workflow)
    if action == "skip":
        if stage not in on:
            raise Conflict("That stage isn't running, so it can't be skipped")
        cut = [r for r in running if r[1] == stage]
        starts = [s["key"] for s in stages if stage in after_keys(s.get("after", []))]
        # start first (#261): a stage start is async, and starting it after the last running stage
        # was cancelled makes the engine reuse the bare process instance, which has no parent (NPE)
        instructions: list[Json] = [
            {
                "type": "startAfterActivity",
                "activityId": f"call_{stage}",
                # a run_if may read the result; a stage started early (#394) waits on the mark
                "variables": variables({f"{stage}_result": "skipped", f"m_{stage}": "skipped"}),
            },
            *[_cancel(i, waiting) for i, _ in cut],
        ]
    else:
        if not running:
            raise Conflict("No stage is running")
        if branches is not None and (unknown := set(branches) - on):
            raise UnprocessableContent(
                "Some of those stages aren't running",
                errors=[
                    FieldError(path="/branches", message=f"{k} isn't running")
                    for k in sorted(unknown)
                ],
            )
        if on == {stage}:
            raise Conflict("That stage is the only one running: nothing would change")
        # a stage apart from the target would be cut for good, stranding the end join: by
        # default it keeps running, and cancelled by name it starts again at its entry (#410)
        early = {
            r["opens"]["stage"]
            for r in flow.get("start_rules", [])
            if "stage" in r.get("opens", {})
        }
        apart = _apart(stages, early, stage)
        cut = [r for r in running if (r[1] not in apart if branches is None else r[1] in branches)]
        if stage in on and stage not in {k for _, k in cut}:
            raise Conflict("That stage is running and isn't among the ones to cancel")
        again = [k for k in dict.fromkeys(k for _, k in cut) if k in apart]
        starts = [stage, *again]
        instructions = [  # start first: above
            _start(stage),
            *[
                {"type": "startBeforeActivity", "activityId": _entry(stages, early, k)}
                for k in again
            ],
            *[_cancel(i, waiting) for i, _ in cut],
            # its gate would start it a second time once its triggers are met (#409, #546)
            *[
                _cancel(str(a["id"]), waiting)
                for a in tree.get("childActivityInstances", [])
                if a.get("activityId") in (f"after_{stage}", f"early_{stage}")
            ],
        ]
    cut_stages = {k for _, k in cut}
    notes: list[str] = []
    if action == "move":  # a skip continues through the join itself, as the stage finishing does
        done = await _done(ctx, case)
        instructions += _joins(stages, set(starts), on - cut_stages, done)
        # issue 247: each finished run of a stage leaves its own compensation subscription
        again = next((s for s in stages if s["key"] == stage and s.get("cleanup")), None)
        if again is not None and stage in done:
            notes.append(
                f"{again['name']} finished before: its cleanup will run twice if the case closes"
            )
        notes += _milestone_notes(stages, stage, (on - cut_stages) | done)
        names = {s["key"]: s.get("name", s["key"]) for s in stages}
        notes += [f"{names[k]} starts again from its beginning" for k in starts[1:]]
    by_stage: dict[str, list[Json]] = {}
    for t in open_tasks:
        found_in = tasks.stage_of(workflow, t["taskDefinitionKey"]) or {}
        k = found_in.get("via") or found_in.get("key")  # a step in a sub-flow: its use is cut
        if k in cut_stages:
            by_stage.setdefault(k, []).append(t)
    return Plan(
        action,
        stage,
        case.process_instance_id,
        None,
        instructions,
        [
            {
                "activity_instance_id": i,
                "stage": k,
                "task_ids": [t["id"] for t in by_stage.get(k, [])],
            }
            for i, k in cut
        ],
        [
            CancelOut(task_id=t["id"], name=t["name"], stage=k)
            for k, ts in by_stage.items()
            for t in ts
        ],
        starts,
        notes,
    )


async def _plan_restart(
    ctx: ClientContext,
    case: tasks.Case,
    stage: str,
    branches: list[str] | None,
    on: set[str],
    open_tasks: list[Json],
    workflow: Mapping[str, Any],
) -> Plan:
    """#367: a move to a stage that runs is one modification of the stage's own process: start
    before its start event, cancel what runs in it. The case's other stages keep running."""
    if branches is not None and set(branches) - {stage}:
        raise Conflict("That stage is running: it starts again on its own; move the others apart")
    entry = next((s for s in _entries(workflow, case.flow) if s["key"] == stage), {})
    # the whole key: a sub-flow named like a stage (`legal` used as `kyc`) ends the same way
    key = (
        subflow_process_key(ctx.client.slug, entry["use"])
        if "use" in entry
        else f"{process_key(ctx.client.slug, case.flow)}__{stage}"
    )
    children = await ctx.operaton.find_instances({"superProcessInstance": case.process_instance_id})
    child = next((c for c in children if c.get("definitionKey") == key), None)
    if child is None:
        raise Conflict("That stage's process isn't running; look again")
    tree = await ctx.operaton.activity_instances(child["id"])
    waiting = _waiting({"childTransitionInstances": tree.get("childTransitionInstances", [])})
    now = [*tree.get("childActivityInstances", []), *tree.get("childTransitionInstances", [])]
    mine = []
    for t in open_tasks:
        found_in = tasks.stage_of(workflow, t["taskDefinitionKey"]) or {}
        if (found_in.get("via") or found_in.get("key")) == stage:  # as `plan` reads them
            mine.append(t)
    notes = ["The other running stages keep running"] if on - {stage} else []
    # issue 410: as a move back to a milestone's stage says it
    stages = _entries(workflow, case.flow)
    if any(map(_step_refs, stages)):
        notes += _milestone_notes(stages, stage, (on - {stage}) | await _done(ctx, case))
    return Plan(
        "move",
        stage,
        child["id"],
        None,
        [
            {"type": "startBeforeActivity", "activityId": "start"},  # first: it keeps it alive
            *[_cancel(str(a["id"]), waiting) for a in now],
        ],
        [],
        [CancelOut(task_id=t["id"], name=t["name"], stage=stage) for t in mine],
        [stage],
        notes,
    )


def _entries(workflow: Mapping[str, Any], flow_key: str) -> list[dict[str, Any]]:
    """The flow's stages as its main process runs them: each sub-flow use is one stage, named
    for its sub-flow (a repair can't reach inside it)."""
    flow = next(f for f in workflow["flows"] if f["key"] == flow_key)
    subflows = workflow.get("subflows", {})
    return [
        {**e, "name": subflows.get(e["use"], {}).get("name", e["key"])} if "use" in e else e
        for e in flow["stages"]
    ]


async def _plan_reopen(
    ctx: ClientContext,
    case: tasks.Case,
    stages: list[Mapping[str, Any]],
    stage: str,
    status: cases.CaseStatus,
    earlier: set[str],
) -> Plan:
    if status not in ("closed", "rejected"):
        raise Conflict("Only a closed or rejected case can be reopened")
    found = await ctx.operaton.history_activities(case.process_instance_id)
    if not found:
        raise Conflict("The case has no history to reopen from")
    last: dict[str, Json] = {}
    for a in found:  # sorted by start: the last run of a stage wins
        last[_stage_key(str(a.get("activityId", "")))] = a
    # the runs the close cut short (not those an earlier repair cancelled)
    closed = {k: a for k, a in last.items() if a.get("canceled") and a["id"] not in earlier}
    # parallel branches resume with it: neither before the stage nor after it
    apart = set(closed) - {stage} - _before(stages, stage) - cases._after(stages, stage)
    others = [s["key"] for s in stages if s["key"] in apart]
    joins = _joins(stages, {stage, *others}, set(), await _done(ctx, case))
    if await ctx.operaton.find_instances(
        {"businessKey": case.code, "processDefinitionId": found[0]["processDefinitionId"]}
    ):
        raise Conflict("The case is already running again")
    return Plan(
        "reopen",
        stage,
        case.process_instance_id,
        found[0]["processDefinitionId"],
        [_start(stage), *[_start(k) for k in others], *joins],
        [{"activity_instance_id": a["id"], "stage": k, "task_ids": []} for k, a in closed.items()],
        [],
        [stage, *others],
        [  # issue 247: the close undid these stages' work, and the reopen doesn't redo it
            f"{name}'s cleanup ran when the case closed: its work stays undone"
            for name in _cleaned(found, stages)
        ],
    )


def _cleaned(found: list[Json], stages: list[Mapping[str, Any]]) -> list[str]:
    """The names of the stages whose cleanup (`cleanup-<stage>`) ran in the history `found`."""
    ran = {str(a.get("activityId", "")).removeprefix("cleanup-") for a in found}
    return [s["name"] for s in stages if s["key"] in ran]


async def _repaired_ids(conn: Any, case_id: UUID) -> set[str]:
    rows = await conn.execute(
        text("select cancelled from app.case_repairs where case_id = :c"), {"c": case_id}
    )
    return {c["activity_instance_id"] for r in rows for c in r.cancelled}


# --- the repair --------------------------------------------------------------------------------


async def _case_for(ctx: ClientContext, actor: UUID, kind: Kind, code: str) -> tasks.Case:
    """The case, for someone who may repair it: another client's or an out-of-scope case is 404
    before any 403. A platform owner (kind `owner`) is always allowed."""
    async with ctx.db.connect() as conn:
        case = (await tasks._cases_by_code(conn, [code])).get(code)
        if case is None:
            raise NotFound("No such case")
        if kind == "owner":
            return case
        me = await tasks.person(conn, actor)
        workflow = (await tasks._workflows(conn, [case.release_version]))[case.release_version]
    if not await cases.visible(ctx, actor, case, me.levels):
        raise NotFound("No such case")
    require(workflow, case.flow, me.levels, me.roles)
    return case


async def stages(ctx: ClientContext, code: str) -> list[RepairStageOut]:
    """The stages of the case's own release (not the draft's or the active one's), for an owner
    picking one to repair at. 404 for another client's case."""
    async with ctx.db.connect() as conn:
        case = (await tasks._cases_by_code(conn, [code])).get(code)
        if case is None:
            raise NotFound("No such case")
        workflow = (await tasks._workflows(conn, [case.release_version]))[case.release_version]
    flow = tasks._flow(workflow, case.flow)
    if flow is None:
        raise NotFound("No such case")
    return [RepairStageOut(key=s["key"], name=s["name"]) for s in _entries(workflow, case.flow)]


async def preview(
    ctx: ClientContext,
    actor: UUID,
    kind: Kind,
    code: str,
    action: Action,
    stage: str,
    branches: list[str] | None = None,
) -> RepairPreviewOut:
    """The confirmation screen: what would be cancelled and started. Changes nothing."""
    case = await _case_for(ctx, actor, kind, code)
    tasks.refuse_archived(case)
    found = await plan(ctx, case, action, stage, branches)
    return RepairPreviewOut(cancels=found.cancels, starts=found.starts, notes=found.notes)


async def repair(
    ctx: ClientContext,
    actor: UUID,
    kind: Kind,
    code: str,
    body: RepairIn,
    *,
    restart_running: bool = False,
) -> RepairOut:
    """Do the repair: 404/403/409/422 as `plan` and `_case_for`; the engine refusing it is 422
    with its message and nothing recorded. One at a time per case: the case is read again once
    the lock is held, so a second submit sees what the first did."""
    case = await _case_for(ctx, actor, kind, code)
    who = actor if kind == "client" else None
    async with uniques.said(ctx, who, (), "/stage"), ctx.db.begin() as conn:
        await conn.execute(
            text("select pg_advisory_xact_lock(hashtext('zm_repair:' || cast(:c as text)))"),
            {"c": str(case.id)},  # asyncpg binds `cast(.. as text)` as str
        )
        case = (await tasks._cases_by_code(conn, [code])).get(code)
        if case is None:
            raise NotFound("No such case")
        tasks.refuse_archived(case)
        found = await plan(
            ctx, case, body.action, body.stage, body.branches, restart_running=restart_running
        )
        if found.action == "reopen":  # #481: another case may have taken its values meanwhile
            await uniques.recheck(conn, case.id)
        annotation = f"Repaired by {kind} {actor}: {body.reason}"[:500]
        now = case.process_instance_id
        try:
            if found.action == "reopen":
                now = await _reopen(ctx, case, found)
                await uniques.settle(conn, case.id, locked=True)
            else:
                await ctx.operaton.modify(found.instance_id, found.instructions, annotation)
        except OperatonError as e:
            raise UnprocessableContent(
                f"The process engine refused the repair: {e.upstream_message or e.upstream_type}"
            ) from e
        row = await _record(conn, case, found, body, actor, kind)
    await _wake(ctx, case, now)
    # #231: notify
    return RepairOut(id=row, case_code=case.code, process_instance_id=now)


async def _wake(ctx: ClientContext, case: tasks.Case, main: str) -> None:
    """Issue 548: a stage skipped marks it on the case's main process, which a step waiting in
    another stage's process doesn't see by itself."""
    async with ctx.db.connect() as conn:
        workflow = (await tasks._workflows(conn, [case.release_version]))[case.release_version]
    key = process_key(ctx.client.slug, case.flow)
    try:
        await step_gates.wake(ctx.operaton, workflow, case.flow, key, main)
    except (OperatonError, NotFound):  # the repair is done and recorded: the next mark wakes them
        _log.exception("%s: its waiting steps weren't woken after a repair", case.code)


async def _reopen(ctx: ClientContext, case: tasks.Case, found: Plan) -> str:
    """Restart the closed instance, and return the new one (`case_status` open again). The case
    is relinked to it as soon as it is found, in its own transaction: a failure after that can't
    leave a running instance the case doesn't point at."""
    assert found.definition_id is not None
    await ctx.operaton.restart(found.definition_id, [found.instance_id], found.instructions)
    # restart answers nothing: the new instance is the case's main process instance now running
    running = await ctx.operaton.find_instances(
        {"businessKey": case.code, "processDefinitionId": found.definition_id}
    )
    new = next((i["id"] for i in running if i["id"] != found.instance_id), None)
    if new is None:
        raise UnprocessableContent("The process engine didn't start the case again")
    async with ctx.db.begin() as conn:
        await conn.execute(
            text("insert into app.case_instances (case_id, instance_id) values (:c, :i)"),
            {"c": case.id, "i": found.instance_id},
        )
        await conn.execute(
            text("update app.cases set process_instance_id = :i where id = :c"),
            {"c": case.id, "i": new},
        )
    await ctx.operaton.set_variables(new, {"case_status": "open"})
    await _seed(ctx, case, new)
    return new


async def _seed(ctx: ClientContext, case: tasks.Case, root: str) -> None:
    """Give the reopened case the empty seeds a started one gets (`tasks.flow_routing_names`), on
    its main instance and the stage instances already running, each only for the variables it
    lacks: a route on a field no form filled would fail to resolve, and a restarted instance
    carries what the history kept, which may not include nulls."""
    async with ctx.db.connect() as conn:
        workflow = (await tasks._workflows(conn, [case.release_version]))[case.release_version]
        routing = (
            await conn.execute(
                text("select routing_vars from app.releases where version = :v"),
                {"v": case.release_version},
            )
        ).scalar_one()
    flow = tasks._flow(workflow, case.flow)
    if flow is None:
        return
    seeds = tasks.flow_routing_names(routing, flow)
    async with ctx.db.connect() as conn:  # issue 218: a for-each's count, from its field
        counts = (await tasks.case_counts(conn, [case.id], workflow))[case.id]
    running = await ctx.operaton.find_instances({"businessKey": case.code})
    for instance in {root, *(i["id"] for i in running)}:
        missing = (seeds | set(counts)) - await ctx.operaton.variable_names(instance)
        if missing:
            seeded = dict.fromkeys(missing) | {k: v for k, v in counts.items() if k in missing}
            await ctx.operaton.set_variables(instance, seeded)


async def _record(
    conn: Any, case: tasks.Case, found: Plan, body: RepairIn, actor: UUID, kind: Kind
) -> int:
    """The repair's row, once the engine took it (a reopen's relink is already done)."""
    return (
        await conn.execute(
            text(
                "insert into app.case_repairs (case_id, action, stage, reason, by_user,"
                " by_kind, cancelled) values (:c, :a, :s, :r, :u, :k, :x) returning id"
            ).bindparams(bindparam("x", type_=JSONB)),
            {
                "c": case.id,
                "a": found.action,
                "s": found.stage,
                "r": body.reason,
                "u": actor,
                "k": kind,
                "x": found.cancelled,
            },
        )
    ).scalar_one()


def repaired_states(
    rows: list[Any],
) -> dict[str, Literal["skipped", "queued"]]:
    """Cancelled stage run (activity instance id) → the state it reads: a skipped stage
    `skipped`, one a move or reopen cancelled `queued` (`cases.stage_states`)."""
    return {
        c["activity_instance_id"]: "skipped" if r.action == "skip" else "queued"
        for r in rows
        for c in r.cancelled
    }
