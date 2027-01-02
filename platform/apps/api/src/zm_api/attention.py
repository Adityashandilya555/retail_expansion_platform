"""Needs attention (#245, #261): the cases a failed step holds up, for the client's admins and us.

Work the engine runs on its own (a stage's start, a rule step, a timer, the worker's steps) is tried
again a few times, then becomes an *incident*, and the case waits with no task for anyone. This
lists them by case, with Retry: the failed job or external task gets one more try at once, so it
either goes on or is back in the list. A connector's step (#245) also has Do it by hand: a client
admin enters what it would have filled (the vendor code the ERP gave), saved as their submission,
and the case goes on.

An incident in a stage's process is copied to the case's main process (`IncidentEntity
.createRecursiveIncidents`), without its message or job: only the root one is listed.

A step the engine took whose values the reconciler failed to save `tasks.STUCK_AFTER` times is
listed too (issue 446, kind `unsaved`), its id the submission's: Retry saves them once more.

A stage whose trigger can no longer be met, or whose `run_if` doesn't hold (issue 483), waits for
someone when its `if_not_met` says so (issue 546, kind `waiting`): Start anyway opens it. So does a
step with a trigger of its own (issue 548).

A step whose submission the engine refused through no fault of its sender (issue 756, kind
`refused`) is listed while it is open and nobody has sent it again. There is nothing to retry: once
the cause is mended, the person sends it again.

A case that waited for one it opened, and which the engine refuses to continue now that one has
ended, is listed after `tasks.STUCK_AFTER` tries (issue 724, kind `unheard`). The worker keeps
trying, so it leaves the list by itself once the cause is mended.

The worker tells the client's admins of what is listed, by bell and mail (`announce`, issue 756).
"""

import json
import logging
import re
from collections import Counter
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict, Field, JsonValue, PrivateAttr
from sqlalchemy import text

from zm_api import (
    approval_requests,
    connections,
    handovers,
    hooks,
    notifications,
    one_value,
    overwrite_reviews,
    reassign,
    rework,
    step_gates,
    tasks,
    unreachable,
)
from zm_api.cases_routes import ReceivableField
from zm_api.context import ClientContext, ClientCtx, OwnerCtx, client_context, owner_router
from zm_api.drafts import OwnedClient
from zm_api.errors import Conflict
from zm_api.operaton import OperatonError, time_of
from zm_api.people import client_admin
from zm_compiler import process_key
from zm_compiler.compile import (
    UNMET,
    go_flag,
    lanes_read,
    over_flag,
    own_over,
    step_gate,
    step_go_flag,
    subflow_process_key,
    trigger_marks,
    trigger_state,
    unruled_node,
)
from zm_schema.blocks import blocks_in, stage_steps, steps_in
from zm_schema.models import (
    Stage,
    after_any,
    after_key,
    after_needs,
    after_step,
    after_triggers,
    enough_words,
    gated,
)
from zm_schema.semantics import stage_tasks

_log = logging.getLogger("zm_api.attention")

JOB, EXTERNAL = "failedJob", "failedExternalTask"


class AttentionItem(BaseModel):
    model_config = ConfigDict(use_attribute_docstrings=True)

    id: str
    kind: Literal["incident", "unsaved", "waiting", "refused", "unheard", "replaced"] = "incident"
    """`unsaved` (issue 446): the engine took the step but its details weren't saved; `id` is the
    submission's. Retry saves them again. `waiting` (issue 546): the stage's trigger, or the
    `step`'s own (issue 548), can't be met any more and someone has to start it; `id` is the process
    instance that waits, `start` the stage or step. `refused` (issue 756): someone sent the step and
    the engine refused it, not for their answers; `id` is the submission's. No Retry: they send it
    again once the cause is mended. `unheard` (issue 724): the case the step opened has ended, but
    the engine can't go on with this one; no Retry, as it is tried again all the time.
    `replaced` (issue 644): nothing is stuck; one person's answer replaced another's although a rule
    reads it, `overwrite`, to accept or correct."""
    case_code: str
    flow: str | None
    """Null when the process has no case recorded (its start failed half-way): the owner's only."""
    stage: str | None
    """The stage's name."""
    step: str | None
    """The step's name; null when the stage itself couldn't start."""
    since: datetime
    message: str | None
    """Why. Null for a client admin when the reason is the engine's own, which can carry
    internals; the worker's reasons are written for people."""
    by_hand: list[ReceivableField] | None = None
    """A connector's step: the fields a client admin fills to do it by hand (none: they only say
    it is done). Null: it can only be retried."""
    start: str | None = None
    """`waiting`: the key of the stage, or the id of the step, to start with
    `POST …/attention/{id}/start`."""
    overwrite: overwrite_reviews.OverwriteOut | None = None
    _at: str = PrivateAttr("")
    # where it stopped, by the engine's own keys: `announce` tells causes apart by it, as two steps
    # may have one name


def where(
    workflow: Mapping[str, Any], flow_key: str, process_key: str, activity: str
) -> tuple[str | None, str | None]:
    """The names of the stage and the step an incident's activity belongs to."""
    stages = (tasks._flow(workflow, flow_key) or {"stages": []})["stages"]
    names = {s["key"]: s["name"] for s in stages}
    if activity.startswith("call_"):
        key = activity.removeprefix("call_")
        return names.get(key, key), None
    # a step's own elements: its approval steps, a wait's event, timeout and follow-up, who
    # a rule step asks, what fills its field, its failed trigger (issue 548), the timer that closes
    # the case when it's late (a step may itself be called `data_breach`)
    owner = re.split(r"__(?:appr_|event$|timeout$|remind$|unmet$)", tasks.step_id(activity))[0]
    # its own stage first: another may have a decision with the same key (issue 492)
    near = sorted(stages, key=lambda s: not process_key.endswith(f"__{s['key']}"))
    for step in (owner, owner.removesuffix("_breach")):
        for s in near:
            for i in (*steps_in(stage_steps(s)), *blocks_in(s["tasks"])):
                if step in (i.get("id"), i.get("key")):
                    return s["name"], i.get("name") or step
    if activity.startswith(UNMET) and (stage := names.get(activity.removeprefix(UNMET))):
        return stage, None  # its trigger failed (issue 546): it never starts
    *_, before, last = ["", *process_key.split("__")]  # `<flow>__<stage>`, or `…__cleanup`
    if last == "cleanup":
        return names.get(before), "Cleanup"
    return names.get(last), activity


UNSAVED = "The step was taken, but its details couldn't be saved"


async def unsaved_items(ctx: ClientContext, *, engine_messages: bool) -> list[AttentionItem]:
    """The steps whose details keep failing to save (issue 446): the database's error for the
    owner."""
    stuck = await tasks.stuck_saves(ctx)
    if not stuck:
        return []
    async with ctx.db.connect() as conn:
        workflows = await tasks._workflows(conn, {u.release_version for u in stuck})
    out = []
    for u in stuck:
        stage, step = where(workflows.get(u.release_version, {}), u.flow, "", u.task_def_key)
        out.append(
            AttentionItem(
                id=str(u.id),
                kind="unsaved",
                case_code=u.case_code,
                flow=u.flow,
                stage=stage,
                step=step,
                since=u.since,
                message=(u.last_error or UNSAVED) if engine_messages else UNSAVED,
            )
        )
        out[-1]._at = u.task_def_key
    return out


REFUSED = (
    "Someone sent this step and the system refused it. Their answers aren't the cause. The platform"
    " team can see why; once it is mended, the step can be sent again."
)


async def refused_items(ctx: ClientContext, *, engine_messages: bool) -> list[AttentionItem]:
    """The open steps whose submission the engine refused (issue 756): its words for the owner."""
    found = await tasks.refused_submissions(ctx)
    if not found:
        return []
    async with ctx.db.connect() as conn:
        workflows = await tasks._workflows(conn, {r.release_version for r in found})
    out = []
    for r in found:
        stage, step = where(workflows.get(r.release_version, {}), r.flow, "", r.task_def_key)
        why = (r.last_error or "").removeprefix(tasks.REFUSED)
        out.append(
            AttentionItem(
                id=str(r.id),
                kind="refused",
                case_code=r.case_code,
                flow=r.flow,
                stage=stage,
                step=step,
                since=r.since,
                message=why if engine_messages else REFUSED,
            )
        )
        out[-1]._at = r.task_def_key
    return out


UNHEARD = (
    "The case this step opened has ended, but the system couldn't go on with this one. It keeps"
    " trying; the platform team can see why it fails."
)


async def unheard_items(ctx: ClientContext, *, engine_messages: bool) -> list[AttentionItem]:
    """The cases that waited for another one and can't go on (issue 724): why, for the owner."""
    async with ctx.db.connect() as conn:
        found = (
            await conn.execute(
                text(
                    "select l.id, l.step, l.last_error, l.failing_since, c.code, c.flow_key,"
                    " c.release_version from app.case_links l"
                    " join app.cases c on c.id = l.parent_case_id"
                    " where l.wait and l.notified_at is null"
                    " and l.failures >= :n and c.archived_at is null order by l.failing_since"
                ),
                {"n": tasks.STUCK_AFTER},
            )
        ).all()
        if not found:
            return []
        workflows = await tasks._workflows(conn, {r.release_version for r in found})
    out = []
    for r in found:
        stage, step = where(workflows.get(r.release_version, {}), r.flow_key, "", r.step)
        out.append(
            AttentionItem(
                id=str(r.id),
                kind="unheard",
                case_code=r.code,
                flow=r.flow_key,
                stage=stage,
                step=step,
                since=r.failing_since,
                message=r.last_error if engine_messages else UNHEARD,
            )
        )
        out[-1]._at = r.step
    return out


def _gates(workflow: Mapping[str, Any], unit: Mapping[str, Any]) -> dict[str, Mapping[str, Any]]:
    """The stages of a flow (or sub-flow) that wait for someone when a trigger fails, or their
    `run_if` doesn't hold (issue 483), by where they wait."""
    early = {(r.get("opens") or {}).get("stage") for r in unit.get("start_rules") or []}
    version = workflow.get("schema_version")
    ruled = {
        unruled_node(s["key"]): s
        for s in unit.get("stages", [])
        if gated(s) and s.get("if_not_met") == "wait" and s.get("run_if")
    }
    return ruled | {
        f"early_{s['key']}" if s["key"] in early else f"after_{s['key']}": s
        for s in unit.get("stages", [])
        if gated(s) and _by_hand(s, version)
    }


def _by_hand(entry: Mapping[str, Any], version: Any) -> bool:
    """Whether someone has to start a stage or step whose trigger fails."""
    return entry.get("if_not_met") in (None, "wait") and any(
        after_needs(a, version) == "success" for a in after_triggers(entry["after"])
    )


async def waiting_items(ctx: ClientContext, instance_id: str | None = None) -> list[AttentionItem]:
    """The stages waiting for a trigger that can't be met any more (issue 546), or with their
    triggers met and a `run_if` that doesn't hold (issue 483). `instance_id`: only that process
    instance's."""
    async with ctx.db.connect() as conn:
        rows = await conn.execute(
            text("select distinct release_version from app.cases where archived_at is null")
        )
        workflows = await tasks._workflows(conn, list(rows.scalars()))
    gates: dict[tuple[int, str], dict[str, Mapping[str, Any]]] = {}
    for version, wf in workflows.items():
        units = {process_key(ctx.client.slug, f["key"]): f for f in wf.get("flows", [])}
        for k, sub in (wf.get("subflows") or {}).items():
            units[subflow_process_key(ctx.client.slug, k)] = sub
        gates |= {(version, k): g for k, u in units.items() if (g := _gates(wf, u))}
    if not gates:  # every release before v9, and most after
        return []
    query: dict[str, Any] = {"activityIdIn": sorted({a for g in gates.values() for a in g})}
    if instance_id is not None:
        query["processInstanceIds"] = [instance_id]
    found = await ctx.operaton.find_instances(query)
    # the marks can't tell a rule that doesn't hold from a stage whose start is still a job
    unruled = {
        node: {i["id"] for i in await ctx.operaton.find_instances(query | {"activityIdIn": [node]})}
        for node in sorted({unruled_node(s["key"]) for g in gates.values() for s in g.values()})
        if found and any(node in g for g in gates.values())
    }
    names = {f"m_{s['key']}" for g in gates.values() for s in g.values()}  # whether it has started
    names |= {n for (v, _), g in gates.items() for s in g.values() for a in s["after"]
              for n in trigger_marks(a, workflows[v].get("schema_version"))}  # fmt: skip
    held: dict[str, dict[str, Any]] = {}
    since: dict[str, datetime] = {}
    for v in await ctx.operaton.history_variables([str(i["id"]) for i in found], sorted(names)):
        held.setdefault(v["processInstanceId"], {})[v["name"]] = v.get("value")
        if v.get("createTime"):  # when the last stage or step it waits for was reached
            at = time_of(v["createTime"])
            since[v["processInstanceId"]] = max(at, since.get(v["processInstanceId"], at))
    async with ctx.db.connect() as conn:
        cases = await tasks._cases_by_code(conn, {str(i.get("businessKey")) for i in found})
    out = []
    for i in found:
        case = cases.get(str(i.get("businessKey")))
        if case is None or case.archived_at is not None:
            continue
        wf = workflows.get(case.release_version, {})
        marks = held.get(str(i["id"]), {})
        at_gates = gates.get((case.release_version, str(i.get("definitionKey"))), {})
        for s in {s["key"]: s for s in at_gates.values()}.values():  # once, at two nodes
            if marks.get(f"m_{s['key']}") is not None:  # at another gate
                continue
            failed = [
                a
                for a in s["after"]
                if trigger_state(a, marks, wf.get("schema_version")) == "failed"
            ]
            if not failed and i["id"] not in unruled.get(unruled_node(s["key"]), ()):
                continue
            flow = tasks._flow(wf, case.flow) or {"stages": []}
            stages = {x["key"]: x for x in flow["stages"]}
            why = " and ".join(_failed_words(a, stages) for a in failed)
            out.append(
                AttentionItem(
                    id=str(i["id"]),
                    kind="waiting",
                    case_code=case.code,
                    flow=case.flow,
                    stage=s.get("name", s["key"]),
                    step=None,
                    since=since[str(i["id"])],
                    message=f"It waits for {why}, which can't happen any more"
                    if failed
                    else "The condition it runs on isn't met",
                    start=s["key"],
                )
            )
    return out


def _failed_words(entry: Any, stages: Mapping[str, Mapping[str, Any]]) -> str:
    """The trigger as people read it: "Sign LOI in Legal", or "Legal to succeed"; of an `any`
    (issue 547), "at least 2 of (Sign LOI in Legal, Finance to succeed, …)"."""
    if (some := after_any(entry)) is not None:
        return f"{enough_words(some[1])} ({', '.join(_failed_words(x, stages) for x in some[0])})"
    stage = stages.get(after_key(entry), {})
    name = str(stage.get("name", after_key(entry)))
    if not after_step(entry):
        return f"{name} to succeed"
    step = next((t for t in steps_in(stage.get("tasks")) if t.get("id") == entry["step"]), {})
    said = f"{step.get('name', entry['step'])} in {name}"
    chosen = next((o for o in step.get("outcomes") or [] if o["id"] == entry.get("outcome")), None)
    return said + (f" ({chosen['label']})" if chosen else "")


async def waiting_step_items(
    ctx: ClientContext, instance_id: str | None = None
) -> list[AttentionItem]:
    """`waiting_items` for the steps with a trigger of their own (issue 548): each waits in its
    stage's process and reads the marks of the case's main one."""
    async with ctx.db.connect() as conn:
        rows = await conn.execute(
            text("select distinct release_version from app.cases where archived_at is null")
        )
        workflows = await tasks._workflows(conn, list(rows.scalars()))
    gates: dict[tuple[int, str], tuple[Mapping[str, Any], list[Any]]] = {}
    for version, wf in workflows.items():
        for f in wf.get("flows", []):
            main = process_key(ctx.client.slug, f["key"])
            for k, (stage, steps) in step_gates.waiting(wf, f["key"]).items():
                if steps := [t for t in steps if _by_hand(t, wf.get("schema_version"))]:
                    gates[version, f"{main}__{k}"] = stage, steps
    if not gates:
        return []
    query: dict[str, Any] = {
        "activityIdIn": sorted({step_gate(t["id"]) for _, ts in gates.values() for t in ts})
    }
    if instance_id is not None:
        query["processInstanceIds"] = [instance_id]
    found = await ctx.operaton.find_instances(query)
    async with ctx.db.connect() as conn:
        cases = await tasks._cases_by_code(conn, {str(i.get("businessKey")) for i in found})
    out = []
    for i in found:
        case = cases.get(str(i.get("businessKey")))
        if case is None or case.archived_at is not None:
            continue
        gate = gates.get((case.release_version, str(i.get("definitionKey"))))
        if gate is None:
            continue
        (stage, steps), wf = gate, workflows[case.release_version]
        version, model = wf.get("schema_version"), Stage.model_validate(stage)
        lanes = [over_flag(*x) for x in lanes_read(model)]
        names = {n for t in steps for a in t["after"] for n in trigger_marks(a, version)}
        held: dict[str, dict[str, Any]] = {}
        main = case.process_instance_id
        for v in await ctx.operaton.history_variables(
            [main, str(i["id"])], sorted(names | set(lanes))
        ):
            held.setdefault(v["processInstanceId"], {})[v["name"]] = v
        marks = {k: v.get("value") for k, v in held.get(main, {}).items()}
        ended = {k: v.get("value") for k, v in held.get(str(i["id"]), {}).items()}
        events = await ctx.operaton.history_activities(str(i["id"]), "intermediateConditional")
        at = {a["activityId"]: time_of(a["startTime"]) for a in events if not a.get("endTime")}
        stages = {x["key"]: x for x in (tasks._flow(wf, case.flow) or {"stages": []})["stages"]}
        by_id = {t.id: t for t, *_ in stage_tasks(model, "")}
        for t in steps:
            if (since := at.get(step_gate(t["id"]))) is None:  # at another gate
                continue
            own = own_over(model, by_id[t["id"]], ended)
            failed = [a for a in t["after"] if trigger_state(a, marks, version, own) == "failed"]
            if not failed:
                continue
            reached = [
                time_of(v["createTime"])
                for a in t["after"]
                for n in trigger_marks(a, version)
                if (v := held.get(main, {}).get(n)) and v.get("createTime")
            ]
            why = " and ".join(_failed_words(a, stages) for a in failed)
            out.append(
                AttentionItem(
                    id=str(i["id"]),
                    kind="waiting",
                    case_code=case.code,
                    flow=case.flow,
                    stage=stage.get("name", stage["key"]),
                    step=t.get("name", t["id"]),
                    since=max([since, *reached]),
                    message=f"It waits for {why}, which can't happen any more",
                    start=t["id"],
                )
            )
    return out


async def start_waiting(ctx: ClientContext, instance_id: str, what: str, by: str) -> None:
    """Start a `waiting` item's stage or step without its trigger. 409: it doesn't wait for that
    any more, or its case is on hold."""
    if any(i.start == what for i in await waiting_items(ctx, instance_id)):
        flag = go_flag(what)
    elif any(i.start == what for i in await waiting_step_items(ctx, instance_id)):
        flag = step_go_flag(what)
    else:
        raise Conflict("That doesn't wait for someone any more")
    at = await ctx.operaton.process_instances([instance_id])
    if any(i.get("suspended") for i in at):
        raise Conflict(hooks.HELD)
    await ctx.operaton.set_variable(instance_id, flag, "true")
    _log.info("%s started without its trigger by %s", what, by, extra={"client": ctx.client.slug})


async def items(ctx: ClientContext, *, engine_messages: bool) -> list[AttentionItem]:
    """Every case held up by a failure, or by a trigger that failed, the longest wait first."""
    unsaved = await unsaved_items(ctx, engine_messages=engine_messages)
    unsaved += await refused_items(ctx, engine_messages=engine_messages)
    unsaved += await unheard_items(ctx, engine_messages=engine_messages)
    unsaved += [*await waiting_items(ctx), *await waiting_step_items(ctx)]
    found = await ctx.operaton.root_incidents()
    if not found:
        return sorted(unsaved, key=lambda a: a.since)
    instances = {
        i["id"]: i
        for i in await ctx.operaton.process_instances(
            sorted({str(i["processInstanceId"]) for i in found if i.get("processInstanceId")})
        )
    }
    codes = {str(i["businessKey"]) for i in instances.values() if i.get("businessKey")}
    async with ctx.db.connect() as conn:
        cases = await tasks._cases_by_code(conn, codes)
        workflows = await tasks._workflows(conn, [c.release_version for c in cases.values()])
    out = []
    for i in found:
        instance = instances.get(str(i.get("processInstanceId")))
        if instance is None:  # it ended between the two reads
            continue
        case, activity = cases.get(str(instance.get("businessKey"))), str(i.get("activityId") or "")
        if case is None and not engine_messages:
            continue
        if case is not None and case.archived_at is not None:  # issue 555: paused, out of the way
            continue
        stage, step = (
            (None, activity)
            if case is None
            else where(
                workflows[case.release_version],
                case.flow,
                str(instance.get("definitionKey") or ""),
                activity,
            )
        )
        external = i.get("incidentType") == EXTERNAL
        shown = engine_messages or external
        out.append(
            AttentionItem(
                id=i["id"],
                case_code=case.code if case else str(instance.get("businessKey") or ""),
                flow=case.flow if case else None,
                stage=stage,
                step=step,
                since=time_of(i["incidentTimestamp"]),
                message=(i.get("incidentMessage") or None) if shown else None,
                by_hand=by_hand(workflows[case.release_version], case.flow, activity)
                if case and external and not engine_messages
                else None,
            )
        )
        out[-1]._at = f"{instance.get('definitionKey')}/{activity}"
    return sorted(out + unsaved, key=lambda a: a.since)


async def replaced_items(ctx: ClientContext, user: UUID) -> list[AttentionItem]:
    """Issue 644: for the client's admins alone, as they hold the case's own answers."""
    rows = await overwrite_reviews.still_open(ctx)
    if not rows:
        return []
    async with ctx.db.connect() as conn:
        me = await tasks.person(conn, user)
        workflows = await tasks._workflows(conn, {r.version for r in rows})
    out = []
    for r, seen in await overwrite_reviews.shown(ctx, rows, me.levels):
        stage, step = where(workflows[r.version], r.flow, "", r.step)
        out.append(
            AttentionItem(
                id=str(r.id),
                kind="replaced",
                case_code=r.code,
                flow=r.flow,
                stage=stage,
                step=step,
                since=r.at,
                message=seen.reason or None,
                overwrite=seen,
            )
        )
    return out


STUCK = "case_stuck"


async def announce(ctx: ClientContext) -> Counter[str]:
    """The worker's pass (issue 756): one event per cause a day, until it is gone, on its
    longest-waiting case, for the client admins' bell and mail. A cause is one step (or stage) of
    one flow, stuck in one way, however many cases it holds up; fixed and stuck again the same day,
    it is told the next. Counts `case_stuck`."""
    counts = await approval_requests.announce(ctx)  # issue 844
    causes: dict[tuple[str, ...], list[AttentionItem]] = {}
    listed = await items(ctx, engine_messages=False)
    for i in listed:
        causes.setdefault((i.kind, i.flow or "", i.start or i._at), []).append(i)
    if not causes:
        return counts
    day = datetime.now(UTC).date().isoformat()
    async with ctx.db.connect() as conn:
        cases = await tasks._cases_by_code(conn, {i.case_code for i in listed})
    async with ctx.db.begin() as conn:
        for cause, found in causes.items():
            held = [c for i in found if (c := cases.get(i.case_code)) and c.archived_at is None]
            if not held:  # ended or archived since
                continue
            first = found[0]
            # names and a count only: the reason, which can carry internals, stays on the page
            step = first.step
            if step and step == first._at.rpartition("/")[2]:  # the engine's id: no name was found
                step = f"A step of {first.stage}" if first.stage else "A step"
            payload = {"kind": first.kind, "stage": first.stage, "step": step}
            payload["cases"] = len({c.code for c in held})
            dedupe = json.dumps([STUCK, *cause, day])
            if await notifications.emit(conn, STUCK, held[0].id, dedupe, payload=payload):
                counts[STUCK] += 1
    return counts


def by_hand(workflow: Mapping[str, Any], flow: str, step: str) -> list[ReceivableField] | None:
    """The fields a person fills instead of the connector; None when the step isn't a connector's,
    or it writes a document (Retry writes it; there is no upload here)."""
    it = connections.integration_of(workflow, flow, step)
    defs = workflow.get("fields", {})
    keys = list(it.get("outputs", {}).values()) if it else []
    if it is None or any(defs.get(k, {}).get("type") == "document" for k in keys):
        return None
    return [ReceivableField(**hooks.field_input(defs, k)) for k in keys]


LOCK_MS = 60_000


async def do_by_hand(
    ctx: ClientContext, incident_id: str, uid: UUID, values: Mapping[str, Any]
) -> None:
    """Save `values` as the person's submission for the step, then complete it. 404: no such
    incident; 409: it isn't a connector's step, its case is on hold, a try is running now, or an
    earlier one saved values already."""
    incident = await ctx.operaton.incident(incident_id)
    work = incident.get("configuration")
    if not work or incident.get("incidentType") != EXTERNAL:
        raise Conflict("This can't be done by hand")
    task = await ctx.operaton.external_task(work)
    step, code = str(task.get("activityId")), str(task.get("businessKey"))
    async with ctx.db.connect() as conn:
        case = (await tasks._cases_by_code(conn, [code])).get(code)
        if case is None:
            raise Conflict("This can't be done by hand")
        tasks.refuse_archived(case)
        workflow = (await tasks._workflows(conn, [case.release_version]))[case.release_version]
        held = await hooks._held(conn, case.id)
    fields = by_hand(workflow, case.flow, step)
    it = connections.integration_of(workflow, case.flow, step)
    if fields is None or it is None:
        raise Conflict("This can't be done by hand")
    if held:
        raise Conflict(hooks.HELD)
    await rework.refuse_if_paused(ctx, case, workflow, step)
    given = await hooks.limits(ctx, case, workflow)
    checked = hooks.check_fields(workflow, [f.key for f in fields], values, True, given)
    worker = f"by-hand-{uid}"
    run = connections.Run(checked, connections.BY_HAND, None)
    async with reassign.moving(ctx, case.id) as conn:  # first: the engine's lock would run out
        within = handovers.on(ctx, conn)
        # again, as the line may have been long: the engine refuses a held step, but its answers
        # would be saved by then
        if await hooks._held(conn, case.id):
            raise Conflict(hooks.HELD)
        await rework.refuse_if_paused(within, case, workflow, step)
        try:
            await ctx.operaton.lock_external(work, worker, LOCK_MS)  # no try can run meanwhile
        except OperatonError as e:
            if e.upstream_status == 400:
                raise Conflict("The step is being tried again now; wait a moment") from None
            raise
        try:
            engine = await connections.save_run(within, case, step, it, work, uid, run)
            own = str(task["processInstanceId"])
            async with one_value.everywhere(within, case, [own], engine) as told:
                await ctx.operaton.complete_external(work, worker, told.values)
        except Conflict:
            await ctx.operaton.unlock_external(work)  # the Retry it points to needn't wait for us
            raise
    _log.info("step %s of %s done by hand by %s", step, code, uid)


async def retry(ctx: ClientContext, incident_id: str, by: str) -> None:
    """One more try, now. 404: no such incident (it was retried already, or the case ended);
    409: the case is on hold, so the try would wait, out of this list, until it resumes. An
    unsaved step's id (issue 446) saves its details once more instead: 409 when that fails again."""
    if await tasks.retry_commit(ctx, incident_id):
        _log.info(
            "unsaved step %s retried by %s", incident_id, by, extra={"client": ctx.client.slug}
        )
        return
    incident = await ctx.operaton.incident(incident_id)
    kind, work = incident.get("incidentType"), incident.get("configuration")
    if not work or kind not in (JOB, EXTERNAL):  # a main process's copy, or an engine plugin's
        raise Conflict("This can't be retried from here")
    at = await ctx.operaton.process_instances([str(incident["processInstanceId"])])
    if any(i.get("suspended") for i in at):
        raise Conflict(hooks.HELD)
    if kind == JOB:
        await ctx.operaton.retry_job(work)
    else:
        await ctx.operaton.retry_external(work)
    # the route's id, which FastAPI parsed as a UUID: never text the engine or a caller sent
    _log.info("incident %s retried by %s", incident_id, by, extra={"client": ctx.client.slug})


routes = APIRouter(
    prefix="/app/admin", tags=["app"], dependencies=[Depends(client_context), Depends(client_admin)]
)


@routes.get("/attention")
async def get_attention(
    ctx: ClientCtx, uid: Annotated[UUID, Depends(client_admin)]
) -> list[AttentionItem]:
    """The cases a failed step holds up, and the answers one person replaced for another (issue
    644), the longest wait first. Client admins only."""
    found = await items(ctx, engine_messages=False) + await replaced_items(ctx, uid)
    return sorted(found, key=lambda a: a.since)


@routes.post("/attention/{incident}/retry", status_code=204)
async def post_retry(
    incident: UUID, ctx: ClientCtx, uid: Annotated[UUID, Depends(client_admin)]
) -> None:
    """Try the failed step again, once, now. Still failing, it is back in the list. `incident` is
    the engine's incident id (a UUID); anything else is a 422."""
    await retry(ctx, str(incident), f"client admin {uid}")


class StartIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    stage: Annotated[str, Field(max_length=64)]
    """The item's `start`."""


@routes.post("/attention/{instance}/start", status_code=204)
async def post_start(
    instance: UUID, body: StartIn, ctx: ClientCtx, uid: Annotated[UUID, Depends(client_admin)]
) -> None:
    """Start a stage (issue 546) or a step (issue 548) whose trigger can't be met any more.
    `instance` is the item's id."""
    await start_waiting(ctx, str(instance), body.stage, f"client admin {uid}")


class ByHandIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    values: dict[str, JsonValue] = {}
    """Every field of the item's `by_hand`."""


@routes.post("/attention/{incident}/by-hand", status_code=204)
async def post_by_hand(
    incident: str, body: ByHandIn, ctx: ClientCtx, uid: Annotated[UUID, Depends(client_admin)]
) -> None:
    """Do a connector's failed step by hand: what it would have filled, as your submission."""
    await do_by_hand(ctx, incident, uid, body.values)


# --- steps no one can take (#423) ---------------------------------------------------------------

TaskIds = Annotated[list[Annotated[str, Field(max_length=64)]], Field(min_length=1, max_length=200)]


class GiveIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    task_ids: TaskIds
    user_id: UUID
    reason: Annotated[str, Field(max_length=500)]
    """Why: shown in each case's activity."""


class OfferIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    task_ids: TaskIds
    department: Annotated[str, Field(max_length=40)]
    level: Annotated[int, Field(ge=1)]


@routes.get("/attention/unreachable")
async def get_unreachable(ctx: ClientCtx) -> list[unreachable.UnreachableCause]:
    """The open steps no active person can take, by cause, the longest wait first."""
    return await unreachable.causes(ctx)


@routes.post("/attention/unreachable/give")
async def post_give(
    body: GiveIn, ctx: ClientCtx, uid: Annotated[UUID, Depends(client_admin)]
) -> unreachable.UnreachableDone:
    """Give the steps to one active person, with a reason. A step they may not do (they submitted
    what it approves, or decided it already) is refused and named; so is one someone can take now.
    404: a step that isn't the client's."""
    return await unreachable.give(ctx, body.task_ids, body.user_id, body.reason, uid, "client")


@routes.post("/attention/unreachable/offer")
async def post_offer(
    body: OfferIn, ctx: ClientCtx, uid: Annotated[UUID, Depends(client_admin)]
) -> unreachable.UnreachableDone:
    """Offer the steps to a department and level of the live release that someone holds."""
    return await unreachable.offer(ctx, body.task_ids, body.department, body.level, uid, "client")


owner_routes = owner_router()


@owner_routes.get("/clients/{client_id}/attention/unreachable")
async def owner_unreachable(
    client_id: UUID, ctx: OwnedClient
) -> list[unreachable.UnreachableCause]:
    """The client's open steps no active person can take, by cause."""
    return await unreachable.causes(ctx)


@owner_routes.post("/clients/{client_id}/attention/unreachable/give")
async def owner_give(
    client_id: UUID, body: GiveIn, ctx: OwnedClient, owner: OwnerCtx
) -> unreachable.UnreachableDone:
    """Give the client's steps to one of its active people, with a reason."""
    return await unreachable.give(
        ctx, body.task_ids, body.user_id, body.reason, owner.owner_id, "owner"
    )


@owner_routes.post("/clients/{client_id}/attention/unreachable/offer")
async def owner_offer(
    client_id: UUID, body: OfferIn, ctx: OwnedClient, owner: OwnerCtx
) -> unreachable.UnreachableDone:
    """Offer the client's steps to a department and level of its live release."""
    return await unreachable.offer(
        ctx, body.task_ids, body.department, body.level, owner.owner_id, "owner"
    )


@owner_routes.get("/clients/{client_id}/attention")
async def owner_attention(client_id: UUID, ctx: OwnedClient) -> list[AttentionItem]:
    """The client's cases a failed step holds up, with the engine's message."""
    return await items(ctx, engine_messages=True)


@owner_routes.post("/clients/{client_id}/attention/{incident}/retry", status_code=204)
async def owner_retry(client_id: UUID, incident: UUID, ctx: OwnedClient) -> None:
    """Try the failed step again, once, now."""
    await retry(ctx, str(incident), "the owner")


@owner_routes.post("/clients/{client_id}/attention/{instance}/start", status_code=204)
async def owner_start(client_id: UUID, instance: UUID, body: StartIn, ctx: OwnedClient) -> None:
    """Start a stage or a step whose trigger can't be met any more, for the client."""
    await start_waiting(ctx, str(instance), body.stage, "the owner")
