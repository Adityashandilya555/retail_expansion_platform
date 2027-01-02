"""Repair a case (#243): move it to a stage, skip a stage, or reopen a closed (or rejected) one;
or reopen one step of a running stage (issue 550).

The first three act on the case's main process instance, as the service account, through Operaton's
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
- **step** reopens one step inside its stage's own process, and leaves its neighbours as they are
  (`rework.plan_step`);
- **reopen** restarts a closed case's main process (a new instance with the same business key
  and last variables) at the stage, with the parallel branches the close cancelled.

What a moved stage or a reopened step had started elsewhere follows its trigger's `if_reopened`
(`rework.redo`): the marks it waited on are taken back first, wherever the case holds them, and put
back if the engine refuses the repair.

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
from dataclasses import dataclass, field, replace
from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, StringConstraints
from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.exc import TimeoutError as PoolTimeout

from zm_api import (
    cases,
    handovers,
    holders,
    hooks,
    notifications,
    rework,
    step_gates,
    tasks,
    uniques,
)
from zm_api.context import ClientContext
from zm_api.errors import Conflict, FieldError, Forbidden, NotFound, UnprocessableContent
from zm_api.operaton import Json, OperatonError, variables
from zm_compiler import process_key
from zm_compiler.compile import (
    UNDOABLE,
    cleanup_marks,
    hold_node,
    hold_rule_node,
    kept_flag,
    side_flag,
    side_node,
    step_gate,
    step_go_flag,
    subflow_process_key,
    unruled_node,
    went_on_flag,
)
from zm_schema import flat_stages
from zm_schema.approvals import END, needed_by
from zm_schema.blocks import tasks_in, waiting_steps
from zm_schema.models import after_keys, gated

_log = logging.getLogger(__name__)

Action = Literal["move", "skip", "reopen", "step"]
Kind = Literal["client", "owner"]


class RepairIn(BaseModel):
    action: Action
    stage: str
    """The stage to move to, skip or reopen at; step: the stage the step is in."""
    step: str | None = None
    """step: the task to reopen."""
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
    """What else the repair means: for the stages' cleanup (issue 247), and for each stage that
    relied on what comes again (issue 550): it keeps going, is paused, starts again or waits."""
    told: list[str] = []
    """Who is told of it (issue 550), one line per open step."""


class RepairStageOut(BaseModel):
    key: str
    name: str


class RepairStepOut(BaseModel):
    model_config = ConfigDict(use_attribute_docstrings=True)

    step: str
    name: str
    stage: str
    """The stage it is in, by key: `stage` of the repair."""
    stage_name: str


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
    return admits(
        (tasks._flow(workflow, flow_key) or {}).get("repair_by") or [], memberships, roles
    )


def admits(
    entries: Iterable[Mapping[str, Any]], memberships: Mapping[str, int], roles: Iterable[str]
) -> bool:
    """Whether some entry of a policy names them: a department's level or one above it, or a role
    they hold."""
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
    """What the repair means for the stages' cleanup (issue 247) and the work that started on what
    comes again (issue 550)."""
    step: str | None = None
    redo: rework.Redo = field(default_factory=lambda: rework.Redo([], []))
    restarts: list[Json] = field(default_factory=list)
    """Instructions on the main instance, when `instance_id` is a stage's own process."""
    tell: list[tuple[Json, rework.Effect]] = field(default_factory=list)
    """The open tasks of the stages it affects."""
    sides: list[str] = field(default_factory=list)
    """reopen: the side steps (issue 507) the close cut short, which open again."""
    effects: dict[str, Any] = field(default_factory=dict)
    """What is recorded (`app.case_repairs.effects`)."""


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


def _held(tree: Mapping[str, Any]) -> list[tuple[str, str]]:
    """(instance id, stage) of the points the case waits at for an approval it missed (issue 844):
    directly before a stage, or before its end (`END`)."""
    nodes = ("holdrule_", "hold_")
    return [
        (str(a["id"]), str(a["activityId"]).removeprefix(n))
        for a in tree.get("childActivityInstances", [])
        for n in nodes
        if str(a.get("activityId")).startswith(n)
    ]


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


def _call(stages: list[Mapping[str, Any]], stage: str) -> str:
    """The activity a stage starts at: its call, or the point before it where a case waits for an
    approval the stage needs (issue 844), which lets it pass at once when it lacks none."""
    return hold_node(stage) if stage in needed_by(stages) else f"call_{stage}"


def _start(stages: list[Mapping[str, Any]], stage: str) -> Json:
    return {"type": "startBeforeActivity", "activityId": _call(stages, stage)}


def _undoables(stages: list[Mapping[str, Any]]) -> list[Json]:
    """Issue 525: a case that doesn't come in by its start registers these clean-ups itself. Last:
    each ends at once, and with nothing else running the case would end with it."""
    return [
        {"type": "startBeforeActivity", "activityId": f"{UNDOABLE}{s['key']}"}
        for s in stages
        if cleanup_marks(s)
    ]


def _preds(stages: list[Mapping[str, Any]], early: set[str]) -> dict[str, set[str]]:
    """The stages whose end leads to each, as compiled: a gated stage (#409, #546) or one a start
    rule may start early (#394) waits from the case's start, so none leads to it."""
    return {
        s["key"]: (set() if s["key"] in early or gated(s) else set(after_keys(s.get("after", []))))
        for s in stages
    }


def _onward(stages: list[Mapping[str, Any]], early: set[str], keys: set[str]) -> set[str]:
    """`keys` and every stage the case goes on to from them."""
    preds, found = _preds(stages, early), set(keys)
    while more := {k for k, p in preds.items() if p & found} - found:
        found |= more
    return found


def _gate_nodes(stage: str) -> set[str]:
    """Where a stage that hasn't started can wait: at its gate, or past it for its `run_if`, or for
    an approval it needs (issue 844)."""
    waits = {hold_node(stage), hold_rule_node(stage)}
    return {f"after_{stage}", f"early_{stage}", unruled_node(stage)} | waits


def _joins(
    stages: list[Mapping[str, Any]],
    early: set[str],
    starts: set[str],
    standing: set[str],
    done: set[str],
    tree: Mapping[str, Any],
) -> list[Json]:
    """The tokens a parallel join needs. `join_<k>` fires once it holds a token per incoming
    branch. A branch that runs on (`standing`), starts (`starts`) or comes after one of those sends
    its own: one it left there before (`tree`) would count twice, so it is taken away. A branch that
    is done and won't run again sends none, so it gets one `startBeforeActivity join_<k>` (one token
    per instruction) unless its token is there still. At the end (`join_end`) an old token would
    keep the case open for ever (issue 550)."""
    preds = _preds(stages, early)
    there: dict[str, list[str]] = {}
    for a in tree.get("childActivityInstances", []):
        there.setdefault(str(a.get("activityId")), []).append(str(a["id"]))
    at_gate = {k for k in preds if _gate_nodes(k) & there.keys()}
    coming = _onward(stages, early, starts | standing | at_gate)
    moved = _onward(stages, early, starts)
    last = {k for k in preds if not any(k in p for p in preds.values())}
    out: list[Json] = []
    for k, before in [*preds.items(), ("end", last)]:
        if len(before) < 2 or k in starts or not moved & before:
            continue
        have, stay = there.get(f"join_{k}", []), before - coming
        out += [_cancel(i, set()) for i in have[: max(0, len(have) - len(stay))]]
        missing = len(stay & done) - len(have)
        out += [{"type": "startBeforeActivity", "activityId": f"join_{k}"}] * missing
    return out


def _entry(stages: list[Mapping[str, Any]], early: set[str], key: str) -> str:
    """Where a stage's branch starts: a gated stage (#409, #546) or one a start rule may start
    early (#394) waits at a gate of its own from the case's start; any other at its call."""
    if key in early:
        return f"early_{key}"
    gate = gated(next(s for s in stages if s["key"] == key))
    return f"after_{key}" if gate else _call(stages, key)


def _apart(stages: list[Mapping[str, Any]], early: set[str], stage: str) -> set[str]:
    """The stages the case won't reach again once it runs from `stage`: neither before it nor
    after it as compiled. A gated stage (#409, #546) or one a start rule may start early (#394)
    starts from the case's start, so no stage leads to it."""
    preds = _preds(stages, early)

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


def _early(flow: Mapping[str, Any]) -> set[str]:
    """The stages a start rule may start early (#394)."""
    opens = (r.get("opens", {}) for r in flow.get("start_rules", []))
    return {o["stage"] for o in opens if "stage" in o}


async def _redo(
    ctx: ClientContext,
    case: tasks.Case,
    workflow: Mapping[str, Any],
    steps: Mapping[str, set[str]],
    whole: set[str],
    running: set[str],
    done: set[str],
) -> rework.Redo:
    """`rework.redo` by the marks the case has now. `whole` runs again from its start, so an
    approval an earlier repair let stand is asked for again there."""
    stages = _entries(workflow, case.flow)
    found = rework.Redo([], [])
    if any(gated(s) or waiting_steps(s) for s in stages):
        held = await ctx.operaton.values(case.process_instance_id)
        version = workflow.get("schema_version")
        found = rework.redo(stages, version, held, steps, whole, running, done)
        found = await _redo_steps(ctx, case, workflow, found, held, steps, whole, running, done)
    again = whole | {e.stage for e in found.effects if e.how == "restart"}
    flags = [step_go_flag(t["id"]) for s in stages if s["key"] in again for t in waiting_steps(s)]
    flags += [
        kept_flag(t["id"])
        for s in flat_stages(workflow, _raw(workflow, case.flow))
        if (s["via"] or s["key"]) in again
        for t in tasks_in(s["tasks"])
        if (t.get("approval") or {}).get("if_reopened") == "keep"
    ]
    return rework.Redo(found.effects, [*found.marks, *flags])


async def _redo_steps(
    ctx: ClientContext,
    case: tasks.Case,
    workflow: Mapping[str, Any],
    found: rework.Redo,
    held: Mapping[str, Any],
    steps: Mapping[str, set[str]],
    whole: set[str],
    running: set[str],
    done: set[str],
) -> rework.Redo:
    """`found` with what becomes of the steps whose own trigger (issue 548) is no longer met: one
    still at its gate waits again, one past it keeps going."""
    again = whole | {e.stage for e in found.effects if e.how == "restart"}
    effects = list(found.effects)
    for s in _entries(workflow, case.flow):
        k = s["key"]
        if k in again or k not in running | done | steps.keys():
            continue
        lost = rework.lost_steps(s, workflow, case.flow, held, found.marks, steps.get(k, set()))
        if not lost:
            continue
        passed, live = {t["id"] for t, _ in lost}, set[str]()
        mine = await _processes(ctx, case, workflow, s)
        if not mine and k not in done:  # it is about to start
            passed = set()
        for i in mine:
            events = await ctx.operaton.history_activities(i, "intermediateConditional")
            last = {a["activityId"]: a for a in events}
            passed = {t for t in passed if _finished(last.get(step_gate(t), {}))}
            found_tasks = await ctx.operaton.all_tasks({"processInstanceId": i})
            live |= {tasks.step_id(t["taskDefinitionKey"]) for t in found_tasks}
        for t, e in lost:
            how = "waits" if t["id"] not in passed else "keep_going" if live & e.tasks else "done"
            effects.append(replace(e, how=how))
    return replace(found, effects=effects)


def _again(
    redo: rework.Redo,
    stages: list[Mapping[str, Any]],
    early: set[str],
    running: list[tuple[str, str]],
    tree: Mapping[str, Any],
) -> tuple[list[tuple[str, str]], list[Json]]:
    """The stage runs `redo` starts again (their triggers say `restart`), and how: each back at its
    own gate, where it waits until they are met again. One past its gate, whose `run_if` it waits
    for (issue 483), goes back there too."""
    keys = {e.stage for e in redo.effects if e.how == "restart"}
    cut = [r for r in running if r[1] in keys]
    waiting = _waiting(tree)
    nodes = {
        node(e.stage): e.stage
        for e in redo.effects
        if e.how == "waits" and not e.tasks
        for node in (unruled_node, hold_node, hold_rule_node)
    }
    past = [
        (str(a["id"]), nodes[a["activityId"]])
        for a in tree.get("childActivityInstances", [])
        if a.get("activityId") in nodes
    ]
    return cut, [
        *[
            {"type": "startBeforeActivity", "activityId": _entry(stages, early, k)}
            for k in dict.fromkeys(k for _, k in [*cut, *past])
        ],
        *[_cancel(i, waiting) for i, _ in [*cut, *past]],
    ]


def _side_steps(stage: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The steps the stage doesn't wait for (issue 507), or the case may go on without (issue 775):
    they run in the case's main process."""
    steps = tasks_in(tasks.stage_steps(stage)) if "tasks" in stage else []
    return [t for t in steps if t.get("holds_stage") is False or t.get("go_on_without")]


def _closes(step: Mapping[str, Any]) -> bool:
    """Whether a side step goes as its stage is cut short. One the case may go on without does
    (issue 775), also once it did: it opens again with the stage."""
    return step.get("at_stage_end") == "close" or bool(step.get("go_on_without"))


def _with_sides(
    stages: list[Mapping[str, Any]], cut: Iterable[tuple[str, str]], tree: Mapping[str, Any]
) -> list[Json]:
    """Cancels the open side steps that close with the stages `cut` (issue 507): a modification
    runs a stage's end listener, but the event it raises for them isn't seen."""
    keys = {k for _, k in cut}
    closing = {
        side_node(t["id"]) for s in stages if s["key"] in keys for t in _side_steps(s) if _closes(t)
    }
    return [
        _cancel(str(a["id"]), set())
        for a in tree.get("childActivityInstances", [])
        if a.get("activityId") in closing
    ]


def _by_stage(workflow: Mapping[str, Any], open_tasks: list[Json]) -> dict[str, list[Json]]:
    """The open tasks by the main process's stage; a step in a sub-flow by its use. Without the
    side steps a stage's end leaves open (issue 507)."""
    out: dict[str, list[Json]] = {}
    for t in open_tasks:
        found = tasks.stage_of(workflow, t["taskDefinitionKey"]) or {}
        own = t["taskDefinitionKey"].split("__appr_", 1)[0]
        if any(s["id"] == own and not _closes(s) for s in _side_steps(found)):
            continue
        out.setdefault(found.get("via") or found.get("key") or "", []).append(t)
    return out


def _cancelled(
    cut: list[tuple[str, str]], by_stage: Mapping[str, list[Json]]
) -> tuple[list[dict[str, Any]], list[CancelOut]]:
    cut = [(i, k) for i, k in cut if k != END]
    return [
        {"activity_instance_id": i, "stage": k, "task_ids": [t["id"] for t in by_stage.get(k, [])]}
        for i, k in cut
    ], [
        CancelOut(task_id=t["id"], name=t["name"], stage=k)
        for k in dict.fromkeys(k for _, k in cut)
        for t in by_stage.get(k, [])
    ]


def _what(
    redo: rework.Redo, by_stage: Mapping[str, list[Json]], started: Iterable[str], **more: Any
) -> dict[str, Any]:
    """The `Plan` fields that say what becomes of the work started on what comes again."""
    paused = [{"stage": e.stage, "after": e.after} for e in redo.effects if e.how == "pause"]
    restarted = [e.stage for e in redo.effects if e.how == "restart"]
    record = {"paused": paused, "started": [*started, *restarted], **more}
    return {
        "redo": redo,
        "tell": [
            (t, e)
            for e in redo.effects
            for t in by_stage.get(e.stage, [])
            if not e.tasks or tasks.step_id(t["taskDefinitionKey"]) in e.tasks
            # one started again has a new task: only whoever had taken the old one lost it
            if e.how in ("keep_going", "pause") or (e.how == "restart" and t.get("assignee"))
        ],
        "effects": {k: v for k, v in record.items() if v},
    }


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
    step: str | None = None,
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
    if (action == "step") != (step is not None):
        raise UnprocessableContent(
            "Reopening a step needs the step",
            errors=[FieldError(path="/step", message="Name the step to reopen, and only then")],
        )
    if step is not None:
        return await _plan_step(ctx, case, workflow, flow, stage, step)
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
    # a stage that waits for an approval (issue 844) is next, though none of its work has started
    held, waiting = _held(tree), _waiting(tree)
    running = [*_running(tree), *held]
    unstarted = {k for _, k in held}
    on = {k for _, k in running}
    open_tasks = await ctx.operaton.all_tasks({"processInstanceBusinessKey": case.code})
    if action == "move" and stage in on - unstarted and restart_running:
        return await _plan_restart(ctx, case, stage, branches, tree, open_tasks, workflow, flow)
    by_stage = _by_stage(workflow, open_tasks)
    notes: list[str] = []
    redo, started = rework.Redo([], []), list[str]()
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
            *_with_sides(stages, cut, tree),
        ]
    else:
        if not running:
            raise Conflict("No stage is running")
        if branches is not None and (unknown := set(branches) - on | set(branches) & {END}):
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
        early = _early(flow)
        apart = _apart(stages, early, stage)
        cut = [
            r
            for r in running
            # one that waits for its end has nothing else left
            if r[1] == END or (r[1] not in apart if branches is None else r[1] in branches)
        ]
        if stage in on and stage not in {k for _, k in cut}:
            raise Conflict("That stage is running and isn't among the ones to cancel")
        again = [k for k in dict.fromkeys(k for _, k in cut) if k in apart]
        starts = [stage, *again]
        done, left = await _done(ctx, case), on - {k for _, k in cut}
        started = sorted(_onward(stages, early, set(starts)) - left)
        redo = await _redo(ctx, case, workflow, {}, set(started), left - unstarted, done - left)
        more, restarts = _again(redo, stages, early, running, tree)
        cut, left = [*cut, *more], left - {k for _, k in more}
        instructions = [  # start first: above
            _start(stages, stage),
            *[
                {"type": "startBeforeActivity", "activityId": _entry(stages, early, k)}
                for k in again
            ],
            *[_cancel(i, waiting) for i, k in cut if (i, k) not in more],
            *restarts,
            *_with_sides(stages, cut, tree),
            # its gate would start it a second time once its triggers are met (#409, #546)
            *[
                _cancel(str(a["id"]), waiting)
                for a in tree.get("childActivityInstances", [])
                if a.get("activityId") in _gate_nodes(stage)
                and str(a["id"]) not in {i for i, _ in cut}
            ],
        ]
        # a skip continues through the join itself, as the stage finishing does
        instructions += _joins(stages, early, set(starts), left, done, tree)
        # issue 247: each finished run of a stage leaves its own compensation subscription
        again = next((s for s in stages if s["key"] == stage and s.get("cleanup")), None)
        # one that names the steps it undoes (issue 525) undoes each once
        if again is not None and stage in done and not cleanup_marks(again):
            notes.append(
                f"{again['name']} finished before: its cleanup will run twice if the case closes"
            )
        notes += [e.words for e in redo.effects]
        names = {s["key"]: s.get("name", s["key"]) for s in stages}
        notes += [f"{names[k]} starts again from its beginning" for k in starts[1:]]
    cancelled, cancels = _cancelled(cut, by_stage)
    return Plan(
        action,
        stage,
        case.process_instance_id,
        None,
        instructions,
        cancelled,
        cancels,
        starts,
        notes,
        **_what(redo, by_stage, started),
    )


async def _plan_step(
    ctx: ClientContext,
    case: tasks.Case,
    workflow: Mapping[str, Any],
    flow: Mapping[str, Any],
    stage: str,
    step: str,
) -> Plan:
    """Issue 550: one step of a running stage opens again, in one modification of the stage's own
    process; the steps beside it stay as they are."""
    found = next((s for s in flow["stages"] if s["key"] == stage), None)
    if found is None or not any(t["id"] == step for t in tasks_in(tasks.stage_steps(found))):
        raise UnprocessableContent(
            "No such step", errors=[FieldError(path="/step", message="Not a step of this stage")]
        )
    if side := next((t for t in _side_steps(found) if t["id"] == step), None):
        name = side["name"]
        late = f"The case may go on without {name}"  # issue 775
        why = late if side.get("go_on_without") else f"{name} doesn't hold its stage"
        raise Conflict(
            f"{why}, so it can't be reopened on its own: move the case back to its stage, and it"
            " opens again"
        )
    if await cases.status_of(ctx, case) != "open":
        raise Conflict("Only an open case can have a step reopened")
    async with ctx.db.connect() as conn:
        if await hooks._held(conn, case.id):
            raise Conflict("The case is on hold: resume it before you reopen a step")
        asked_apart = await conn.execute(
            text(
                "select task, not bool_or(closed_at is null) as has from app.missing_approvals"
                " where case_id = :c and status <> 'not_needed' group by task"
            ),
            {"c": case.id},
        )
        apart = {r.task: r.has for r in asked_apart.all()}
    key = found.get("via") or stage
    tree = await ctx.operaton.activity_instances(case.process_instance_id)
    running = _running(tree)
    name = found.get("name", stage)
    mine = await _processes(ctx, case, workflow, found)
    if key not in {k for _, k in running} or not mine:
        raise Conflict(
            f"{name} isn't running, so a step of it can't be reopened on its own: move the case"
            " back to it instead"
        )
    if len(mine) > 1:
        raise Conflict(f"{name} is running more than once: move the case back to it instead")
    plan = rework.plan_step(found, step, await ctx.operaton.activity_instances(mine[0]))
    ran = await ctx.operaton.history_activities(mine[0], "userTask")
    if not any(a["activityId"] == step and _finished(a) for a in ran):
        raise Conflict("That step wasn't done yet, so there is nothing to reopen")
    task = next(t for t in tasks_in(found["tasks"]) if t["id"] == step)
    every = [task, *plan.again]
    open_tasks = await ctx.operaton.all_tasks({"processInstanceBusinessKey": case.code})
    here = [t for t in open_tasks if t["processInstanceId"] == mine[0]]
    live = {tasks.step_id(t["taskDefinitionKey"]) for t in here}
    stands = rework.kept(every, ran, live, await ctx.operaton.values(mine[0]), apart)
    keeps = [t["id"] for t in every if (t.get("approval") or {}).get("if_reopened") == "keep"]
    if keeps:
        plan.instructions[0]["variables"] = variables(
            {kept_flag(k): "true" if k in stands else "false" for k in keeps}
        )
    again = {t["id"] for t in every}
    done = await _done(ctx, case)
    on = {k for _, k in running} - {key}
    redo = await _redo(
        ctx, case, workflow, {} if found.get("via") else {stage: again}, set(), on, done - on
    )
    entries = _entries(workflow, case.flow)
    if not found.get("via"):
        raw = next(s for s in entries if s["key"] == stage)
        redo = replace(redo, marks=[*redo.marks, *rework.lanes_open_again(raw, step)])
    cut, restarts = _again(redo, entries, _early(flow), running, tree)
    by_stage = _by_stage(workflow, open_tasks)
    cancelled, cancels = _cancelled(cut, by_stage)
    # a side step (issue 507) still open in the main process stays as it is
    beside = {
        t["taskDefinitionKey"].split("__appr_", 1)[0]
        for t in open_tasks
        if t["processInstanceId"] == case.process_instance_id
    }
    names = [t["name"] for t in plan.again if t["id"] not in beside]
    return Plan(
        "step",
        stage,
        mine[0],
        None,
        plan.instructions,
        cancelled,
        [
            *[
                CancelOut(task_id=t["id"], name=t["name"], stage=stage)
                for t in here
                if t["taskDefinitionKey"] in plan.cancelled
            ],
            *cancels,
        ],
        [],
        [
            f"{task['name']} opens again in {name}; the steps beside it stay as they are",
            *([f"These come again after it: {', '.join(names)}"] if names else []),
            *[f"{t['name']} keeps its approval" for t in every if t["id"] in stands],
            *[e.words for e in redo.effects],
        ],
        step=step,
        restarts=[*restarts, *_with_sides(entries, cut, tree)],
        **_what(redo, by_stage, [], steps=sorted(again)),
    )


def _finished(a: Mapping[str, Any]) -> bool:
    return bool(a.get("endTime")) and not a.get("canceled")


async def _processes(
    ctx: ClientContext, case: tasks.Case, workflow: Mapping[str, Any], stage: Mapping[str, Any]
) -> list[str]:
    """The running process instances of a stage, one of a sub-flow's too."""
    key = process_key(ctx.client.slug, case.flow)
    if use := stage.get("via"):
        entry = next(s for s in _entries(workflow, case.flow) if s["key"] == use)
        key = subflow_process_key(ctx.client.slug, entry["use"])
    found = await ctx.operaton.find_instances({"businessKey": case.code})
    return [i["id"] for i in found if i.get("definitionKey") == f"{key}__{stage['key']}"]


async def _plan_restart(
    ctx: ClientContext,
    case: tasks.Case,
    stage: str,
    branches: list[str] | None,
    main: Mapping[str, Any],
    open_tasks: list[Json],
    workflow: Mapping[str, Any],
    flow: Mapping[str, Any],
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
    by_stage = _by_stage(workflow, open_tasks)
    running, held = _running(main), {k for _, k in _held(main)}
    others = {k for _, k in running} - {stage}
    stages = _entries(workflow, case.flow)
    done = await _done(ctx, case) if any(map(gated, stages)) else set[str]()
    redo = await _redo(ctx, case, workflow, {}, {stage}, others, done - others - held)
    cut, restarts = _again(redo, stages, _early(flow), running, main)
    cancelled, cancels = _cancelled(cut, by_stage)
    notes = ["The other running stages keep running"] if others - {k for _, k in cut} else []
    notes += [e.words for e in redo.effects]
    return Plan(
        "move",
        stage,
        child["id"],
        None,
        [
            {"type": "startBeforeActivity", "activityId": "start"},  # first: it keeps it alive
            *[_cancel(str(a["id"]), waiting) for a in now],
        ],
        cancelled,
        [
            *[
                CancelOut(task_id=t["id"], name=t["name"], stage=stage)
                for t in by_stage.get(stage, [])
                if t.get("processInstanceId") != case.process_instance_id  # a side step stays
            ],
            *cancels,
        ],
        [stage],
        notes,
        restarts=[*restarts, *_with_sides(stages, cut, main)],
        **_what(redo, by_stage, [stage]),
    )


def _raw(workflow: Mapping[str, Any], flow_key: str) -> dict[str, Any]:
    return next(f for f in workflow["flows"] if f["key"] == flow_key)


def _entries(workflow: Mapping[str, Any], flow_key: str) -> list[dict[str, Any]]:
    """The flow's stages as its main process runs them: each sub-flow use is one stage, named
    for its sub-flow (a repair can't reach inside it)."""
    flow = _raw(workflow, flow_key)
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
    # the instance's, not its activities': those keep the release they ran on, before a move
    main = await ctx.operaton.history_instance(case.process_instance_id)
    did = await cases.without_idle_cleanups(ctx, found, stages)
    last: dict[str, Json] = {}
    for a in found:  # sorted by start: the last run of a stage wins
        key = str(a.get("activityId", ""))
        # one that waited for an approval (issue 844) waits for it again
        last[_stage_key(key.removeprefix("holdrule_").removeprefix("hold_"))] = a
    last.pop(END, None)
    # the runs the close cut short (not those an earlier repair cancelled)
    closed = {k: a for k, a in last.items() if a.get("canceled") and a["id"] not in earlier}
    # parallel branches resume with it: neither before the stage nor after it
    apart = set(closed) - {stage} - _before(stages, stage) - cases._after(stages, stage)
    others = [s["key"] for s in stages if s["key"] in apart]
    joins = _joins(stages, set(), {stage, *others}, set(), await _done(ctx, case), {})
    if await ctx.operaton.find_instances(
        {"businessKey": case.code, "processDefinitionId": main["processDefinitionId"]}
    ):
        raise Conflict("The case is already running again")
    # a side step the close cut short opens again, unless its stage comes again and opens it
    runs = _onward(stages, set(), {stage, *others})
    sides = [
        t
        for s in stages
        if s["key"] not in runs
        for t in _side_steps(s)
        if t.get("at_stage_end") != "close"
    ]
    if sides:
        flags = [f(t["id"]) for t in sides for f in (side_flag, went_on_flag)]
        ran = await ctx.operaton.history_variables([case.process_instance_id], flags)
        held = {v["name"]: v["value"] for v in ran}
        sides = [
            t
            for t in sides
            if held.get(side_flag(t["id"])) == case.process_instance_id
            # issue 775: its stage waited for it still, and is behind the case now
            and (held.get(went_on_flag(t["id"])) or not t.get("go_on_without"))
        ]
    return Plan(
        "reopen",
        stage,
        case.process_instance_id,
        main["processDefinitionId"],
        [*[_start(stages, k) for k in (stage, *others)], *joins, *_undoables(stages)],
        [{"activity_instance_id": a["id"], "stage": k, "task_ids": []} for k, a in closed.items()],
        [],
        [stage, *others],
        [  # issue 247: the close undid these stages' work, and the reopen doesn't redo it
            f"{name}'s cleanup ran when the case closed: its work stays undone"
            for name in _cleaned(did, stages)
        ]
        + [f"{t['name']} opens again" for t in sides],
        sides=[t["id"] for t in sides],
    )


def _cleaned(found: list[Json], stages: list[Mapping[str, Any]]) -> list[str]:
    """The names of the stages whose cleanup (`cleanup-<stage>`) ran in the history `found`."""
    ran = {str(a.get("activityId", "")) for a in found}
    return [s["name"] for s in stages if f"cleanup-{s['key']}" in ran]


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


async def steps(ctx: ClientContext, actor: UUID, kind: Kind, code: str) -> list[RepairStepOut]:
    """The steps of the case that can be reopened now (issue 550), for someone who may repair it:
    done, in a stage that runs, and not in a for-each. Empty when the case isn't open."""
    case = await _case_for(ctx, actor, kind, code)
    tasks.refuse_archived(case)
    async with ctx.db.connect() as conn:
        workflow = (await tasks._workflows(conn, [case.release_version]))[case.release_version]
        held = await hooks._held(conn, case.id)
    flow = tasks._flow(workflow, case.flow)
    if flow is None or held or await cases.status_of(ctx, case) != "open":
        return []
    out = []
    for stage in flow["stages"]:
        mine = await _processes(ctx, case, workflow, stage)
        if len(mine) != 1:
            continue
        tree = await ctx.operaton.activity_instances(mine[0])
        ran = await ctx.operaton.history_activities(mine[0], "userTask")
        done = {a["activityId"] for a in ran if _finished(a)}
        for t in tasks_in(stage["tasks"]):
            if t["id"] not in done:
                continue
            try:
                rework.plan_step(stage, t["id"], tree)
            except Conflict:
                continue
            out.append(
                RepairStepOut(
                    step=t["id"], name=t["name"], stage=stage["key"], stage_name=stage["name"]
                )
            )
    return out


async def preview(
    ctx: ClientContext,
    actor: UUID,
    kind: Kind,
    code: str,
    action: Action,
    stage: str,
    branches: list[str] | None = None,
    step: str | None = None,
) -> RepairPreviewOut:
    """The confirmation screen: what would be cancelled and started, what becomes of the work that
    started on it, and who is told. Changes nothing."""
    case = await _case_for(ctx, actor, kind, code)
    tasks.refuse_archived(case)
    found = await plan(ctx, case, action, stage, branches, step=step)
    return RepairPreviewOut(
        cancels=found.cancels,
        starts=found.starts,
        notes=found.notes,
        told=await _told(ctx, case, found, actor),
    )


async def _told(ctx: ClientContext, case: tasks.Case, found: Plan, actor: UUID) -> list[str]:
    """Whom the repair tells: each affected step and who has it. Not by name where the holder
    follows from a field that some may not see (issue 500)."""
    if not found.tell:
        return []
    holding = {u for t, _ in found.tell if (u := tasks._person_uuid(t.get("assignee")))}
    async with ctx.db.connect() as conn:
        workflow = (await tasks._workflows(conn, [case.release_version]))[case.release_version]
        names = await tasks.names_of(conn, holding)
    flow, unseen = tasks._flow(workflow, case.flow) or {}, tasks.hidden_fields(workflow, {})
    out = []
    for t, _ in found.tell:
        if t.get("assignee") == str(actor):
            continue
        who = "whoever can take it"
        if t.get("assignee"):
            secret = holders.is_secret(workflow, flow, t["taskDefinitionKey"], unseen)
            who = "its holder" if secret else names.get(t["assignee"], "its holder")
        out.append(f"{t['name']}: {who}")
    return out


async def _take_back(
    ctx: ClientContext, case: tasks.Case, names: list[str], had: dict[str, Json]
) -> None:
    """Delete these variables wherever the case holds them: on its main instance, and on each
    running stage, whose copy would come back with it as it ends. `had` gets what each instance
    held before it loses it, so a failure halfway can be undone (`_put_back`)."""
    if not names:
        return
    running = await ctx.operaton.find_instances({"businessKey": case.code})
    for i in {case.process_instance_id, *(r["id"] for r in running)}:
        values = await ctx.operaton.values(i)
        if held := {n: values[n] for n in names if n in values}:
            had[i] = held  # first: a call that got no answer may have deleted them
            await ctx.operaton.delete_variables(i, list(held))


async def _put_back(ctx: ClientContext, case: tasks.Case, had: Mapping[str, Json]) -> None:
    """Undo `_take_back` after a repair that failed: each instance on its own, tried again, as one
    may have ended meanwhile."""
    for i, values in had.items():
        for _ in range(3):
            try:
                await ctx.operaton.set_variables(i, values)
                break
            except OperatonError:
                _log.warning("%s: marks not put back on %s", case.code, i, exc_info=True)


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
            handovers.reading(ctx, conn),
            case,
            body.action,
            body.stage,
            body.branches,
            step=body.step,
            restart_running=restart_running,
        )
        if found.action == "reopen":  # #481: another case may have taken its values meanwhile
            await uniques.recheck(conn, case.id)
        annotation = f"Repaired by {kind} {actor}: {body.reason}"[:500]
        now = case.process_instance_id
        had: dict[str, Json] = {}
        try:
            await _take_back(ctx, case, found.redo.marks, had)
            if found.action == "reopen":
                now = await _reopen(ctx, case, found)
                await uniques.settle(conn, case.id, locked=True)
            else:
                await ctx.operaton.modify(found.instance_id, found.instructions, annotation)
        except PoolTimeout:  # `_reopen` got no connection: nothing has restarted yet (#749)
            await _put_back(ctx, case, had)
            raise
        except OperatonError as e:
            await _put_back(ctx, case, had)
            raise UnprocessableContent(
                f"The process engine refused the repair: {e.upstream_message or e.upstream_type}"
            ) from e
        if found.restarts and not await _restart(ctx, case, found.restarts, annotation):
            found = _paused_instead(found)
        row = await _record(conn, case, found, body, actor, kind)
        workflow = (await tasks._workflows(conn, [case.release_version]))[case.release_version]
    await _wake(ctx, case, now, workflow)
    from zm_api import missing_approvals  # it reads this module

    await missing_approvals.after(ctx, case)  # issue 844: what it lacks, where it stands now
    # #231: notify
    return RepairOut(id=row, case_code=case.code, process_instance_id=now)


async def _wake(
    ctx: ClientContext, case: tasks.Case, main: str, workflow: Mapping[str, Any]
) -> None:
    """Issue 548: a stage skipped marks it on the case's main process, which a step waiting in
    another stage's process doesn't see by itself. It takes no connection: the repair is saved, so
    a full pool must not answer that it failed."""
    key = process_key(ctx.client.slug, case.flow)
    try:
        await step_gates.wake(ctx.operaton, workflow, case.flow, key, main)
    except (OperatonError, NotFound):  # the repair is done and recorded: the next mark wakes them
        _log.exception("%s: its waiting steps weren't woken after a repair", case.code)


async def _restart(
    ctx: ClientContext, case: tasks.Case, instructions: list[Json], annotation: str
) -> bool:
    """Start the dependent stages again, on the main instance. The repair itself, on another
    instance, is done by now: a failure is tried again, never raised."""
    for _ in range(3):
        try:
            await ctx.operaton.modify(case.process_instance_id, instructions, annotation)
            return True
        except OperatonError:
            _log.warning("a stage of %s didn't start again", case.code, exc_info=True)
    return False


def _paused_instead(found: Plan) -> Plan:
    """The engine didn't start the dependent stages again: they are paused, so that none goes on
    with what was reopened."""

    def pause(e: rework.Effect) -> rework.Effect:
        return replace(e, how="pause") if e.how == "restart" else e

    lost = [e for e in found.redo.effects if e.how in ("restart", "waits") and not e.tasks]
    paused = [{"stage": e.stage, "after": e.after} for e in lost]
    started = [k for k in found.effects.get("started", []) if k not in {e.stage for e in lost}]
    return replace(
        found,
        cancelled=[],
        tell=[(t, pause(e)) for t, e in found.tell],
        effects={
            **found.effects,
            "paused": [*found.effects.get("paused", []), *paused],
            "started": started,
        },
    )


async def _reopen(ctx: ClientContext, case: tasks.Case, found: Plan) -> str:
    """Restart the closed instance, and return the new one (`case_status` open again). The case
    is relinked to it as soon as it is found, in its own transaction: a failure after that can't
    leave a running instance the case doesn't point at. Its connection is taken before the restart,
    for the same reason: a full pool refuses the reopen while nothing has changed (#749)."""
    assert found.definition_id is not None
    async with ctx.db.connect() as own:
        return await _reopen_on(handovers.on(ctx, own), case, found, found.definition_id)


async def _reopen_on(ctx: ClientContext, case: tasks.Case, found: Plan, definition_id: str) -> str:
    await ctx.operaton.restart(definition_id, [found.instance_id], found.instructions)
    # restart answers nothing: the new instance is the case's main process instance now running
    running = await ctx.operaton.find_instances(
        {"businessKey": case.code, "processDefinitionId": definition_id}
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
    if found.sides:
        await ctx.operaton.set_variables(new, {side_flag(t): new for t in found.sides})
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
    """The repair's row, once the engine took it (a reopen's relink is already done), and the
    notice to whoever has work that started on what was reopened (issue 550)."""
    row = (
        await conn.execute(
            text(
                "insert into app.case_repairs (case_id, action, stage, reason, by_user,"
                " by_kind, cancelled, step, effects)"
                " values (:c, :a, :s, :r, :u, :k, :x, :step, :e) returning id"
            ).bindparams(bindparam("x", type_=JSONB), bindparam("e", type_=JSONB)),
            {
                "c": case.id,
                "a": found.action,
                "s": found.stage,
                "r": body.reason,
                "u": actor,
                "k": kind,
                "x": found.cancelled,
                "step": found.step,
                "e": found.effects,
            },
        )
    ).scalar_one()
    for t, effect in found.tell:
        await notifications.emit(
            conn,
            notifications.STEP_REOPENED,
            case.id,
            f"{notifications.STEP_REOPENED}:{row}:{t['id']}",
            task_id=t["id"],
            task_key=t["taskDefinitionKey"],
            stage=effect.stage,
            actor=actor if kind == "client" else None,
            payload={
                "user": t.get("assignee"),
                "name": t["name"],
                "of": effect.of,
                "how": effect.how,
                "reason": body.reason,
            },
        )
    return row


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
