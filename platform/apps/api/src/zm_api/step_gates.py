"""Steps with a trigger of their own (issue 548), as a case runs them.

Such a step waits at a gate in its stage's own process, `<step>__after`, while the marks it reads
are the case's main instance's. The engine reads a gate's condition again only when a variable of
the gate's own instance is written, so what changes those marks from outside the process (a repair,
a move to a new release) wakes the stages whose steps wait."""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from zm_api import triggers
from zm_api.context import ClientContext
from zm_api.errors import NotFound
from zm_api.operaton import Json, OperatonClient
from zm_api.triggers import TriggerOut
from zm_compiler.compile import (
    WAKE,
    lanes_read,
    over_flag,
    own_over,
    process_key,
    stage_tasks,
    step_gate,
    trigger_marks,
)
from zm_schema.blocks import blocks_in, sequences, steps_in, waiting_steps
from zm_schema.models import Stage


@dataclass(frozen=True)
class WaitingStep:
    """A step of an open stage that hasn't opened: it waits for its own triggers."""

    key: str
    name: str
    stage: str
    department: str
    """The name of its performer's department, else its stage's."""
    own_department: bool
    """The user belongs to it."""
    triggers: list[TriggerOut]
    """What it still waits for: those met are left out."""


def waiting(workflow: Mapping[str, Any], flow_key: str) -> dict[str, tuple[Json, list[Json]]]:
    """The flow's own stages with steps that wait, by key: the stage, those steps."""
    flow = next((f for f in workflow.get("flows", []) if f.get("key") == flow_key), {})
    return {s["key"]: (s, found) for s in flow.get("stages", []) if (found := waiting_steps(s))}


def activities(tree: Mapping[str, Any]) -> list[Json]:
    """Every activity an instance is in now, below its root (the process itself): activity
    instances and transition instances (an asynchronous continuation waiting to run)."""
    out: list[Json] = []
    for child in tree.get("childActivityInstances") or []:
        out.append(child)
        out.extend(activities(child))
    out.extend(tree.get("childTransitionInstances") or [])
    return out


async def still_waiting(
    ctx: ClientContext,
    workflow: Mapping[str, Any],
    flow: Mapping[str, Any],
    main: str,
    levels: Mapping[str, int],
) -> list[WaitingStep]:
    """The steps of a running case that wait at their gate, in flow order (issue 549). `flow`: as
    the release stores it; `levels`: the user's. A flow without such steps costs no request."""
    found = waiting(workflow, flow["key"])
    if not found:
        return []
    main_key = process_key(ctx.client.slug, flow["key"])
    version = workflow.get("schema_version")
    names_of = {d["key"]: d["name"] for d in workflow["org"]["departments"]}
    running = {
        str(i.get("definitionKey")): str(i["id"])
        for i in await ctx.operaton.find_instances({"superProcessInstance": main})
    }
    out = []
    for key, (stage, steps) in found.items():
        if (inner := running.get(f"{main_key}__{key}")) is None:
            continue
        events = await ctx.operaton.history_activities(inner, "intermediateConditional")
        at = {a["activityId"] for a in events if not a.get("endTime")}
        here = [t for t in steps if step_gate(t["id"]) in at]
        if not here:
            continue
        model = Stage.model_validate(stage)
        by_id = {t.id: t for t, *_ in stage_tasks(model, "")}
        names = {n for t in here for a in t["after"] for n in trigger_marks(a, version)}
        names |= {over_flag(*x) for x in lanes_read(model)}
        held: dict[str, dict[str, Any]] = {main: {}, inner: {}}
        for v in await ctx.operaton.history_variables([main, inner], sorted(names)):
            held.setdefault(str(v["processInstanceId"]), {})[v["name"]] = v.get("value")
        for t in here:
            own = own_over(model, by_id[t["id"]], held[inner])
            all_ = triggers.of_step(workflow, flow, t, held[main], own)
            if left := [x for x in all_ if x.state != "met"]:  # else it opens this moment
                dept = (t.get("performer") or {}).get("department") or stage["department"]
                name = names_of.get(dept, dept)
                out.append(WaitingStep(t["id"], t["name"], key, name, dept in levels, left))
    return out


async def wake(
    operaton: OperatonClient,
    workflow: Mapping[str, Any],
    flow_key: str,
    main_key: str,
    main: str,
    *,
    moved: bool = False,
) -> None:
    """Makes the case's waiting steps read their triggers again. `moved`: the case just moved to
    this release, whose gates may read the end of a lane that ended before: its stage is told."""
    stages = {f"{main_key}__{k}": s for k, (s, _) in waiting(workflow, flow_key).items()}
    if not stages:
        return
    for child in await operaton.find_instances({"superProcessInstance": main}):
        stage = stages.get(str(child.get("definitionKey")))
        if stage is None:
            continue
        names = [WAKE]
        if moved:
            tree = await operaton.activity_instances(child["id"])
            at = {str(a.get("activityId")) for a in activities(tree)}
            names = [*ended_lanes(stage, at), WAKE]
        for name in names:
            try:
                await operaton.set_variable(child["id"], name, "true")
            except NotFound:  # the write before skipped its last step: the stage is over
                break


def ended_lanes(stage: Mapping[str, Any], at: set[str]) -> list[str]:
    """The marks of the lanes a waiting step reads and nothing is open in, for a stage at `at` (its
    activity ids). A block the case hasn't got to forgets them as it starts."""
    lanes = {b["key"]: sequences(b) for b in blocks_in(stage.get("tasks")) if "key" in b}

    def is_open(items: list[Any]) -> bool:
        ids = {i.get("id") for i in steps_in(items)} | {b.get("key") for b in blocks_in(items)}
        return any(a == i or a.startswith((f"{i}__", f"{i}#")) for a in at for i in ids)

    read = sorted(lanes_read(Stage.model_validate(stage)))
    return [over_flag(b, n) for b, n in read if not is_open(lanes[b][n])]
