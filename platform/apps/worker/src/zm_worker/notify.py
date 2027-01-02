"""Notifications (#231), the worker's side: poll, fan out, mail.

1. **Poll.** Events the API can't emit come from Operaton's history over REST: tasks started
   (`task_assigned`), stage start and end (`call_<stage>` activities; they also apply
   `Stage.sets_status`), the main process's completed end event (`case_completed`), a main
   instance ended externally (`case_withdrawn`), a stage's reject or close caught there
   (`case_rejected`, `case_closed`), escalations (`escalated`), what a missed deadline did
   (`deadline_action`, issue 516; it also sets the status it names), follow-ups now due
   (`follow_up_due`), steps an SLA took from their holder (`step_reassigned`, issue 500) and
   watches that fired (`watch_fired`, issue 249: to whom the watch's `notify` names). Each source
   has a watermark in `app.event_cursors`; a pass re-reads a 2-minute overlap and relies on the
   outbox's unique `dedupe`.
2. **Fan out.** Every unprocessed `app.events` row becomes `app.notifications` rows, by the case's
   release (`Flow.notify`; unset: the defaults), unique by (event, user, channel).
3. **Mail.** Unsent email rows are claimed the way reminders are (`sent_at` set, put back with the
   reason when Resend fails) and sent with `Idempotency-Key: zm-notify:<id>`, so an event reaches
   a person once. Someone who switched mail off (`preferences.email_notifications = off`) has the
   row settled without a mail; their bell still lists it.

An escalation is a candidate or assignee the job executor added to a task (its identity-link log
entry has no `assignerId`: the API's changes carry the service account) more than a second after
the task began (its first candidates are added at creation) and that a target of the task's
`Sla.escalate` names: the timeout-listener jobs themselves can't be told apart in the job log at
Operaton v2.2.2 (no job definition).
"""

import logging
import os
from collections import Counter
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID
from zoneinfo import ZoneInfo

import httpx
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from zm_api import (
    approval_requests,
    approvals,
    attention,
    cases,
    holders,
    missing_approvals,
    missing_details,
    notifications,
    overwrite_reviews,
    reassign,
    sandbox,
    tasks,
    unreachable,
)
from zm_api.context import ClientContext
from zm_api.errors import ApiError, NotFound
from zm_api.operaton import OperatonError, time_of
from zm_api.words import deadline_words
from zm_compiler.compile import STEP_UNMET, UNMET
from zm_schema import approvals as policy
from zm_schema import flat_stages, group_id, role_group
from zm_schema.blocks import tasks_in
from zm_schema.models import DEFAULT_TIMEZONE, Escalation, Sla
from zm_schema.semantics import sla_later, sla_offset, watch_of_start
from zm_worker import invites, reminders, working_days

log = logging.getLogger("zm_worker.notify")

OVERLAP = timedelta(minutes=2)
FIRST_ACTIVITY = timedelta(seconds=1)
SAME_MOVE = timedelta(minutes=1)
"""A `reassign` escalation clears the holder and adds its target by a timer each, due together."""
SOURCES = (
    "task_assigned",
    "stage_started",
    "stage_completed",
    "case_completed",
    "case_withdrawn",
    "case_rejected",
    "case_closed",
    "escalated",
    "deadline_action",
    "step_reassigned",
    "watch_fired",
)
BATCH = 500
ATTENTION = "/app/admin/attention"
"""The client admin's Needs attention, where the notices of `TO_ADMINS` open."""
TO_ADMINS = (unreachable.KIND, attention.STUCK)
"""For the client admins, whatever the flow's rules: steps no one can take (#423), and cases a
failure holds up (issue 756)."""
MY_ATTENTION = "/app/needs-attention"
"""Everyone's own, where a request for more time is answered (issue 720)."""
ASKED = (missing_details.OPENED, missing_approvals.OPENED)
"""For the people a request names, whatever the flow's rules (#424, issue 844)."""
WATCH_START = "conditionalStartEvent"
"""The history activity type of a watch's start event (Operaton's `ActivityTypes`)."""

DEFAULTS: list[dict[str, Any]] = [
    {"on": "task_assigned", "to": "performer", "channel": "in_app"},
    {"on": "approved", "to": "initiator", "channel": "email"},
    {"on": "rejected", "to": "initiator", "channel": "email"},
    {"on": "escalated", "to": "performer", "channel": "in_app"},
    # issue 500: whoever lost the step, the colleague asked, whoever asked
    *(
        {"on": kind, "to": "performer", "channel": "in_app"}
        for kind in (*notifications.STEP_MOVED, *notifications.HELP)
    ),
]
"""What `Flow.notify` unset means."""


# --- polling -----------------------------------------------------------------------------------


async def _since(ctx: ClientContext, source: str, now: datetime) -> datetime:
    async with ctx.db.connect() as conn:
        at = (
            await conn.execute(
                text("select at from app.event_cursors where source = :s"), {"s": source}
            )
        ).scalar_one_or_none()
    return (at or now) - OVERLAP


async def _advance(ctx: ClientContext, source: str, now: datetime) -> None:
    async with ctx.db.begin() as conn:
        await conn.execute(
            text(
                "insert into app.event_cursors (source, at) values (:s, :at)"
                " on conflict (source) do update set at = excluded.at"
            ),
            {"s": source, "at": now},
        )


async def _cases(ctx: ClientContext, roots: set[str]) -> dict[str, Mapping[str, Any]]:
    """Root process instance -> its case (any instance a case ran on, #243), and each case's
    release workflow under `workflow`."""
    if not roots:
        return {}
    async with ctx.db.connect() as conn:
        rows = await conn.execute(
            text(
                "select c.id, c.code, c.flow_key, c.release_version, c.created_by,"
                " i.instance_id as root from app.cases c join lateral"
                " (select c.process_instance_id as instance_id union all select instance_id"
                " from app.case_instances where case_id = c.id) i on true"
                " where i.instance_id = any(:roots)"
            ),
            {"roots": sorted(roots)},
        )
        found = {r["root"]: dict(r) for r in rows.mappings()}
        workflows = await tasks._workflows(conn, {r["release_version"] for r in found.values()})
    for r in found.values():
        r["workflow"] = workflows.get(r["release_version"])
    return found


def _stage(case: Mapping[str, Any], key: str) -> dict[str, Any] | None:
    flow = tasks._flow(case["workflow"], case["flow_key"]) if case["workflow"] else None
    return next((s for s in (flow or {}).get("stages", []) if s["key"] == key), None)


async def _task_assigned(ctx: ClientContext, now: datetime, out: Counter[str]) -> None:
    found = await ctx.operaton.history_tasks_started_after(await _since(ctx, "task_assigned", now))
    # a task outside any process (a standalone task, kept in history after it is deleted) has no
    # root and no case
    cases = await _cases(ctx, {r for t in found if (r := t.get("rootProcessInstanceId"))})
    async with ctx.db.begin() as conn:
        for t in found:
            case = cases.get(t["rootProcessInstanceId"])
            if case is None:
                continue
            stage = (
                tasks.stage_of(case["workflow"], t["taskDefinitionKey"])
                if case["workflow"]
                else None
            )
            if await notifications.emit(
                conn,
                "task_assigned",
                case["id"],
                f"task_assigned:{t['id']}",
                task_id=t["id"],
                task_key=t["taskDefinitionKey"],
                stage=stage["key"] if stage else None,
                payload={"assignee": t.get("assignee"), "name": t.get("name")},
                at=time_of(t["startTime"]),
            ):
                out["events"] += 1


async def _stages(ctx: ClientContext, now: datetime, out: Counter[str], *, end: bool) -> None:
    """`call_<stage>` activities started (or finished, not cancelled) since the watermark: the
    event, and the status the stage sets at that edge, unless a newer one stands."""
    source = "stage_completed" if end else "stage_started"
    since = await _since(ctx, source, now)
    found = await ctx.operaton.history_activities_after(
        **({"finished_after": since} if end else {"started_after": since})
    )
    found = [
        a for a in found if a["activityId"].startswith("call_") and not (end and a.get("canceled"))
    ]
    cases = await _cases(ctx, {a["rootProcessInstanceId"] for a in found})
    kind = "stage_completed" if end else "stage_started"
    async with ctx.db.begin() as conn:
        for a in found:
            case = cases.get(a["rootProcessInstanceId"])
            stage = _stage(case, a["activityId"].removeprefix("call_")) if case else None
            if case is None or stage is None:
                continue
            at = time_of(a["endTime"] if end else a["startTime"])
            if not await notifications.emit(
                conn, kind, case["id"], f"{kind}:{a['id']}", stage=stage["key"], at=at
            ):
                continue
            out["events"] += 1
            key = (stage.get("sets_status") or {}).get("end" if end else "start")
            label = (
                notifications.status_label(case["workflow"], case["flow_key"], key) if key else None
            )
            if (
                key
                and label
                and await notifications.set_case_status(
                    conn,
                    case["id"],
                    case["workflow"],
                    case["flow_key"],
                    key,
                    label,
                    at,
                    stage["department"],
                )
            ):
                await notifications.emit(
                    conn,
                    f"status_changed:{key}",
                    case["id"],
                    f"status_changed:{key}:{kind}:{a['id']}",
                    stage=stage["key"],
                    at=at,
                )
                out["events"] += 1


async def _watches(ctx: ClientContext, now: datetime, out: Counter[str]) -> None:
    """A watch fired (issue 249): its event subprocess's conditional start event ran."""
    found = await ctx.operaton.history_activities_after(
        started_after=await _since(ctx, "watch_fired", now), activity_type=WATCH_START
    )
    keyed = [(a, k) for a in found if (k := watch_of_start(a["activityId"])) is not None]
    cases = await _cases(ctx, {a["rootProcessInstanceId"] for a, _ in keyed})
    async with ctx.db.begin() as conn:
        for a, key in keyed:
            case = cases.get(a["rootProcessInstanceId"])
            if case is None:
                continue
            if await notifications.emit(
                conn,
                "watch_fired",
                case["id"],
                f"watch_fired:{a['id']}",
                payload={"watch": key},
                at=time_of(a["startTime"]),
            ):
                out["events"] += 1


def _watch(flow: Mapping[str, Any], workflow: Mapping[str, Any], key: str) -> dict[str, Any]:
    """The flow's watch `key`, or one of its stages' (a sub-flow's too); {} when gone."""
    stages = flat_stages(workflow, flow)
    every = [*(flow.get("watch") or []), *(w for st in stages for w in st.get("watch") or [])]
    return next((w for w in every if w["key"] == key), {})


async def _caught(ctx: ClientContext, since: datetime) -> list[dict[str, Any]]:
    """The main processes' `rejected_<stage>` and `closed_<stage>` boundaries that fired: the case
    is rejected (issue 552) or closed (issue 516)."""
    found = await ctx.operaton.history_activities_after(
        finished_after=since, activity_type="boundaryError"
    )
    return [
        a
        for a in found
        if a["processInstanceId"] == a["rootProcessInstanceId"]  # a sub-flow throws it on
        and not a.get("canceled")
        and a["activityId"].startswith(("rejected_", "closed_"))
    ]


async def _case_ends(ctx: ClientContext, now: datetime, out: Counter[str]) -> None:
    """The main process's `completed_end` event finished; its withdraw event's end (issue 220);
    a main instance deleted from outside; a stage's `rejected_<stage>` or `closed_<stage>` boundary,
    which fires as the case is rejected (issue 552) or closed (issue 516), before any cleanup, or
    the `unmet_<stage>` event before it, when a stage's failed trigger rejects it (issue 546), or
    the `<step>__unmet` of a step's own (issue 548)."""
    since = await _since(ctx, "case_completed", now)
    done = await ctx.operaton.history_activities_after(
        finished_after=since, activity_type="noneEndEvent", activity_id="completed_end"
    )
    withdrawn_since = await _since(ctx, "case_withdrawn", now)
    gone = await ctx.operaton.history_ended_externally_after(withdrawn_since)
    pulled = await ctx.operaton.history_activities_after(
        finished_after=withdrawn_since, activity_type="noneEndEvent", activity_id="withdraw_end"
    )
    rejected_since = await _since(ctx, "case_rejected", now)
    caught = await _caught(ctx, rejected_since)
    rejected = [a for a in caught if a["activityId"].startswith("rejected_")]
    closed = [a for a in caught if a["activityId"].startswith("closed_")]
    unmet = [
        a
        for a in await ctx.operaton.history_activities_after(
            finished_after=rejected_since, activity_type="intermediateNoneThrowEvent"
        )
        if (a["activityId"].startswith(UNMET) or a["activityId"].endswith(STEP_UNMET))
        and not a.get("canceled")
    ]
    cases = await _cases(
        ctx,
        {a["rootProcessInstanceId"] for a in [*done, *pulled, *rejected, *unmet, *closed]}
        | {i["id"] for i in gone},
    )
    async with ctx.db.begin() as conn:
        for kind, rows, root, end in (
            ("case_completed", done, "rootProcessInstanceId", "endTime"),
            ("case_withdrawn", gone, "id", "endTime"),
            ("case_withdrawn", pulled, "rootProcessInstanceId", "endTime"),
            # before `rejected`: a sub-flow's passes a `rejected_` boundary too, with no reason
            ("case_rejected", unmet, "rootProcessInstanceId", "endTime"),
            ("case_rejected", rejected, "rootProcessInstanceId", "endTime"),
            ("case_closed", closed, "rootProcessInstanceId", "endTime"),
        ):
            for row in rows:
                case = cases.get(row[root])
                if case is None or (root == "id" and row["id"] != row[root]):
                    continue
                at = time_of(row[end]) if row.get(end) else None
                stage, how = None, {}
                if rows is unmet:
                    stage, how = _if_not_met(case, row["activityId"])
                elif rows is rejected or rows is closed:
                    stage = row["activityId"].split("_", 1)[1]
                if not await notifications.emit(
                    conn,
                    kind,
                    case["id"],
                    f"{kind}:{case['id']}:{row[root]}",  # a reopened case ends again
                    stage=stage,
                    payload={"reason": how.get("reason") or row.get("deleteReason")},
                    at=at,
                ):
                    continue
                out["events"] += 1
                key = how.get("sets_status")
                wf, flow = case["workflow"], case["flow_key"]
                label = key and notifications.status_label(wf, flow, key)
                if (
                    key
                    and label
                    and at
                    and await notifications.set_case_status(
                        conn, case["id"], wf, flow, key, label, at, _whose(case, row["activityId"])
                    )
                ):
                    await notifications.emit(
                        conn,
                        f"status_changed:{key}",
                        case["id"],
                        f"status_changed:{key}:{kind}:{row['id']}",
                        stage=stage,
                        at=at,
                    )
                    out["events"] += 1


def _whose(case: Mapping[str, Any], event: str) -> str | None:
    """The department whose work couldn't start at `event`: its status is the case's then."""
    if event.endswith(STEP_UNMET):
        step = event.removesuffix(STEP_UNMET)
        return notifications.department_of(case["workflow"], case["flow_key"], step)
    return (_stage(case, event.removeprefix(UNMET)) or {}).get("department")


def _if_not_met(case: Mapping[str, Any], event: str) -> tuple[str | None, Mapping[str, Any]]:
    """The stage whose `if_not_met` rejected a case at `event` (issue 546), or a step of it whose
    own did (issue 548), with its reason and status, or {}."""
    workflow = case["workflow"] or {}
    if event.endswith(STEP_UNMET):
        step = event.removesuffix(STEP_UNMET)
        held = tasks.stage_of(workflow, step) or {}
        own = next((t for t in tasks_in(held.get("tasks")) if t["id"] == step), {})
        found = own.get("if_not_met")
        return held.get("key"), found if isinstance(found, dict) else {}
    stage = event.removeprefix(UNMET)
    flow = tasks._flow(workflow, case["flow_key"]) or {}
    raw = next((f for f in workflow.get("flows", []) if f["key"] == case["flow_key"]), {})
    entries = [*raw.get("stages", []), *flow.get("stages", [])]  # a sub-flow's use, its stages
    found = next((s for s in entries if s["key"] == stage), {}).get("if_not_met")
    return stage, found if isinstance(found, dict) else {}


async def _target_users(
    ctx: ClientContext, case: Mapping[str, Any], to: Any, task_def: Mapping[str, Any], link: int
) -> tuple[set[str], set[str]]:
    """The groups and users an escalation target stands for."""
    if to == "next_level":
        performer = task_def.get("performer") or {}
        chain = ((task_def.get("approval") or {}).get("chain")) if link >= 0 else None
        step = policy.approver(chain[link]) if chain and link < len(chain) else performer
        if step and "department" in step:
            return {group_id(step["department"], step["level"] + 1)}, set()
        return set(), set()
    if to == "initiator":
        return set(), {str(case["created_by"])}
    if "role" in to:
        return {role_group(to["role"])}, set()
    if "department" in to:
        return {group_id(to["department"], to["level"])}, set()
    if "from_field" in to:
        return set(), set(await _field_users(ctx, case["id"], to["from_field"]))
    return set(), set()


async def _field_users(ctx: ClientContext, case_id: UUID, field: str) -> list[str]:
    async with ctx.db.connect() as conn:
        value = (
            await conn.execute(
                text(
                    "select value from app.case_values where case_id = :c and field = :f"
                    " order by id desc limit 1"
                ),
                {"c": case_id, "f": field},
            )
        ).scalar_one_or_none()
    return [str(v) for v in (value if isinstance(value, list) else [value]) if v]


def _sla(workflow: Mapping[str, Any], flow_key: str, task_key: str) -> tuple[dict, Any, int]:
    """The task definition, its SLA (an approval step's own or the approval's) and the step's index
    in the chain (-1: the task itself)."""
    step = approvals.step_of(workflow, task_key)
    if step is not None:
        i = step.ids.index(task_key)
        return step.task, policy.task_sla(workflow, step.task, i) or None, i
    flow = tasks._flow(workflow, flow_key)
    found = next((t for t in tasks._flow_tasks(flow or {"stages": []}) if t["id"] == task_key), {})
    return found, policy.task_sla(workflow, found) or None, -1


async def _fired(
    conn: AsyncConnection, sla: Any, fits: list[dict[str, Any]], entry: Mapping[str, Any]
) -> dict[str, Any]:
    """The escalation behind a link of the engine's log, of those (`fits`) with its
    target. The log doesn't name the timer: they fire in turn, so as many came before it as the
    outbox has for that target."""
    if len(fits) == 1:
        return fits[0]
    whole = Sla.model_validate(sla)
    timed = [(Escalation.model_validate(e), e) for e in fits]
    every = [x for x, _ in timed]
    if len({sla_offset(whole, x)[0] for x in every}) == 1:  # else no order is certain: as listed
        timed.sort(key=lambda t: sum(sla_later(whole, t[0], x) for x in every))
    before = (
        await conn.execute(
            text(
                "select count(*) from app.events where kind = 'escalated' and task_id = :t"
                " and payload ->> 'group' is not distinct from cast(:g as text)"
                " and payload ->> 'user' is not distinct from cast(:u as text)"
            ),
            {"t": entry["taskId"], "g": entry.get("groupId"), "u": entry.get("userId")},
        )
    ).scalar_one()
    return timed[min(before, len(timed) - 1)][1]


async def _escalated(ctx: ClientContext, now: datetime, out: Counter[str]) -> None:
    since = await _since(ctx, "escalated", now)
    entries = await ctx.operaton.identity_link_log_after(since)
    entries = [e for e in entries if e.get("assignerId") is None and e.get("taskId")]
    histories: dict[str, dict[str, Any] | None] = {}
    for e in entries:
        if e["taskId"] not in histories:
            found = await ctx.operaton.history_task(e["taskId"])
            histories[e["taskId"]] = found[0] if found else None
    cases = await _cases(
        ctx, {h["rootProcessInstanceId"] for h in histories.values() if h is not None}
    )
    lost: list[dict[str, Any]] | None = None  # the holders cleared since: read for a handover
    async with ctx.db.begin() as conn:
        for e in entries:
            task = histories[e["taskId"]]
            case = cases.get(task["rootProcessInstanceId"]) if task else None
            if task is None or case is None or not case["workflow"]:
                continue
            if time_of(e["time"]) - time_of(task["startTime"]) <= FIRST_ACTIVITY:
                continue  # a candidate of the task's creation
            task_def, sla, link = _sla(
                case["workflow"], case["flow_key"], task["taskDefinitionKey"]
            )
            fits: list[dict[str, Any]] = []  # the escalations to this target
            for esc in (sla or {}).get("escalate", []):
                if esc.get("action") == "notify":  # the worker's own (issue 516)
                    continue
                g, u = await _target_users(ctx, case, esc["to"], task_def, link)
                if e.get("groupId") in g or e.get("userId") in u:
                    fits.append(esc)
            if not fits:
                continue
            fired = await _fired(conn, sla, fits, e)
            action = fired.get("action", "add")
            at, name = time_of(e["time"]), task.get("name")
            deadline = deadline_words(sla, fired, case["workflow"].get("schema_version", 1))
            if await notifications.emit(
                conn,
                "escalated",
                case["id"],
                f"escalated:{e['taskId']}:{e['id']}",
                task_id=e["taskId"],
                task_key=task["taskDefinitionKey"],
                payload={
                    "group": e.get("groupId"),
                    "user": e.get("userId"),
                    "name": name,
                    # issue 463: the case's activity says the step was handed over, not only raised
                    "action": "handover" if action == "reassign" else None,
                    "deadline": deadline,
                },
                at=at,
            ):
                out["events"] += 1
                holder = task.get("assignee")
                if action == "reassign":  # whoever held it till then, not who took it since
                    if lost is None:
                        lost = await ctx.operaton.identity_link_log_after(since, "delete")
                    holder = next((x["userId"] for x in lost if _cleared(x, e["taskId"], at)), None)
                await notifications.emit(
                    conn,
                    "deadline_action",
                    case["id"],
                    f"deadline_action:{e['taskId']}:esc{sla['escalate'].index(fired)}",
                    task_id=e["taskId"],
                    task_key=task["taskDefinitionKey"],
                    payload={"do": action, "name": name, "holder": holder, "deadline": deadline},
                    at=at,
                )


def _cleared(link: Mapping[str, Any], task_id: str, at: datetime) -> bool:
    """A holder an SLA's timer took off the step just then."""
    return bool(
        link.get("assignerId") is None
        and link.get("type") == "assignee"
        and link.get("taskId") == task_id
        and link.get("userId")
        and abs(time_of(link["time"]) - at) <= SAME_MOVE
    )


def _done(task: Mapping[str, Any]) -> bool:
    """A person completed it (`TaskEntity.DELETE_REASON_COMPLETED`)."""
    return task.get("deleteReason") == "completed"


async def _breached(ctx: ClientContext, now: datetime, out: Counter[str]) -> None:
    """Issue 516: a step its deadline ended: its `<step>_breach` timer boundary fired. The status is
    the breach's own, else the one the button it pressed sets. What people were still to be told
    before that goes out first (`reminders.missed`)."""
    since = await _since(ctx, "deadline_action", now)
    found = await ctx.operaton.history_activities_after(
        finished_after=since, activity_type="boundaryTimer"
    )
    found = [a for a in found if a["activityId"].endswith("_breach") and not a.get("canceled")]
    known = await _cases(ctx, {a["rootProcessInstanceId"] for a in found})
    # read after the timers: a case one of them ended is among these
    ends = await _caught(ctx, since) if found else []
    cals = working_days.Calendars(ctx)
    for a in found:
        case = known.get(a["rootProcessInstanceId"])
        if case is None or not case["workflow"]:
            continue
        workflow, flow, key = case["workflow"], case["flow_key"], a["activityId"][: -len("_breach")]
        sla = _sla(workflow, flow, key)[1] or {}
        if not (breach := sla.get("on_breach")):
            continue
        at, do, outcome = time_of(a["endTime"]), breach["do"], breach.get("outcome")
        route = None
        if do == "outcome":  # issue 495: the button's routes were tried, and one may end the case
            route = await notifications.route_that_ended(
                ctx, workflow, flow, key, instance=a["processInstanceId"]
            )
        pressed = notifications.effects(
            workflow, flow, key, outcome if do == "outcome" else None, route=route
        )
        # shortcut: of a for-each's items late in the same moment, the closest one's holder; the
        # history has no link from the boundary to its task
        held = await ctx.operaton.history_tasks_of(a["processInstanceId"], key)
        held = [t for t in held if t.get("endTime")]
        held.sort(key=lambda t: abs(time_of(t["endTime"]) - at))
        stage = tasks.stage_of(workflow, key)
        where: dict[str, Any] = {
            "task_key": key,
            "stage": stage["key"] if stage else None,
            "at": at,
        }
        # the engine knows: a button's routes are tried before its own `@close` or `@reject`
        ended = any(
            x["rootProcessInstanceId"] == a["rootProcessInstanceId"]
            and abs(time_of(x["endTime"]) - at) <= FIRST_ACTIVITY
            for x in ends
        )
        async with ctx.db.begin() as conn:
            for t in held:  # an N-of-M step's, or several items', end together
                if abs(time_of(t["endTime"]) - at) <= FIRST_ACTIVITY and not _done(t):
                    out["events"] += await reminders.missed(ctx, cals, conn, case["id"], t)
            if not await notifications.emit(
                conn,
                "deadline_action",
                case["id"],
                f"deadline_action:{a['id']}",
                task_id=held[0]["id"] if held else None,
                payload={
                    "do": do,
                    "outcome": outcome,
                    "reason": breach.get("reason"),
                    "name": held[0].get("name") if held else None,
                    "holder": held[0].get("assignee") if held else None,
                    "deadline": deadline_words(sla, breach, workflow.get("schema_version", 1)),
                    # the initiator hears of it by default; not of a `close_case`, which published
                    # releases have
                    "ended": do == "reject_case" or (do == "outcome" and ended),
                },
                **where,
            ):
                continue
            out["events"] += 1
            status = breach.get("sets_status") or (pressed.status if do == "outcome" else None)
            label = notifications.status_label(workflow, flow, status) if status else None
            if (
                status
                and label
                and await notifications.set_case_status(
                    conn,
                    case["id"],
                    workflow,
                    flow,
                    status,
                    label,
                    at,
                    notifications.department_of(workflow, flow, key),
                )
            ):
                dedupe = f"status_changed:{status}:deadline_action:{a['id']}"
                await notifications.emit(
                    conn, f"status_changed:{status}", case["id"], dedupe, **where
                )
                out["events"] += 1


async def _handed_over(ctx: ClientContext, now: datetime, out: Counter[str]) -> None:
    """A step an SLA took from its holder (issue 500): a `reassign` escalation clears the assignee,
    which the log keeps as an assignee link deleted by nobody (the API's own changes carry the
    service account; a finished task's links go without a log entry). The holder is whoever asked,
    when a colleague was helping; that question ends, in the engine first."""
    since = await _since(ctx, "step_reassigned", now)
    entries = [
        e
        for e in await ctx.operaton.identity_link_log_after(since, "delete")
        if e.get("assignerId") is None
        and e.get("type") == "assignee"
        and e.get("taskId")
        and e.get("userId")
    ]
    histories = {}
    for task_id in {e["taskId"] for e in entries}:
        found = await ctx.operaton.history_task(task_id)
        if found:
            histories[task_id] = found[0]
    known = await _cases(ctx, {h["rootProcessInstanceId"] for h in histories.values()})
    added = await ctx.operaton.identity_link_log_after(since, "add") if entries else []
    for e in entries:
        task = histories.get(e["taskId"])
        case = known.get(task["rootProcessInstanceId"]) if task else None
        if task is None or case is None or not case["workflow"]:
            continue
        key = task["taskDefinitionKey"]
        task_def, sla, link = _sla(case["workflow"], case["flow_key"], key)
        moves = [x for x in (sla or {}).get("escalate", []) if x.get("action") == "reassign"]
        if not moves:
            continue
        groups: set[str] = set()
        users: set[str] = set()
        for x in moves:
            g, u = await _target_users(ctx, case, x["to"], task_def, link)
            groups |= g
            users |= u
        # only those it went to now, whom `escalated` tells: another timer may never fire
        given = [
            x
            for x in added
            if x.get("assignerId") is None
            and x.get("taskId") == e["taskId"]
            and abs(time_of(x["time"]) - time_of(e["time"])) <= SAME_MOVE
        ]
        groups &= {x["groupId"] for x in given if x.get("groupId")}
        users &= {x["userId"] for x in given if x.get("userId")}
        async with ctx.db.connect() as conn:
            asked = (
                await conn.execute(
                    text(
                        "select owner, delegate from app.task_delegations where"
                        " operaton_task_id = :t and resolved_at is null and at <= :at"
                    ),
                    {"t": e["taskId"], "at": time_of(e["time"])},
                )
            ).first()
        helping = asked is not None and str(asked.delegate) == e["userId"]
        if asked is not None:
            holder = None
            try:  # or the new holder couldn't complete it: the engine still waits for an answer
                now_open = await ctx.operaton.get_task(e["taskId"])
                holder = now_open.get("assignee")
                if now_open.get("owner") or now_open.get("delegationState"):
                    await ctx.operaton.hand(e["taskId"], holder)
            except NotFound:
                pass  # finished meanwhile
        async with ctx.db.begin() as conn:
            if asked is not None:
                await reassign.end_questions(
                    conn, case["id"], [e["taskId"]], None, tasks._person_uuid(holder)
                )
            if await notifications.emit(
                conn,
                "step_reassigned",
                case["id"],
                f"step_reassigned:{e['taskId']}:{e['id']}",
                task_id=e["taskId"],
                task_key=key,
                payload={
                    "user": str(asked.owner) if asked is not None and helping else e["userId"],
                    "name": task.get("name"),
                    "sla": {"groups": sorted(groups), "users": sorted(users)},
                },
                at=time_of(e["time"]),
            ):
                out["events"] += 1


async def _follow_ups(ctx: ClientContext, now: datetime, out: Counter[str]) -> None:
    """Follow-ups (#250) that have come due: back with their holder."""
    found = await ctx.operaton.tasks_follow_up_before(now)
    if not found:
        return
    async with ctx.db.begin() as conn:
        for item, case, stage in await tasks._items(ctx, found, None):
            if item.assignee is None or item.follow_up is None:
                continue
            if await notifications.emit(
                conn,
                "follow_up_due",
                case.id,
                f"follow_up:{item.id}:{item.follow_up.isoformat()}",
                task_id=item.id,
                stage=stage["key"] if stage else None,
                payload={"user": item.assignee, "name": item.name},
            ):
                out["events"] += 1


async def poll(ctx: ClientContext, now: datetime, out: Counter[str]) -> None:
    """Read each source; one failing (the engine down) is logged and the watermark stays."""
    steps = {
        ("task_assigned",): lambda: _task_assigned(ctx, now, out),
        ("stage_started",): lambda: _stages(ctx, now, out, end=False),
        ("stage_completed",): lambda: _stages(ctx, now, out, end=True),
        ("case_completed", "case_withdrawn", "case_rejected", "case_closed"): lambda: _case_ends(
            ctx, now, out
        ),
        ("escalated",): lambda: _escalated(ctx, now, out),
        ("deadline_action",): lambda: _breached(ctx, now, out),
        ("step_reassigned",): lambda: _handed_over(ctx, now, out),
        ("follow_up_due",): lambda: _follow_ups(ctx, now, out),
        ("watch_fired",): lambda: _watches(ctx, now, out),
    }
    for sources, step in steps.items():
        try:
            await step()
        except (OperatonError, NotFound):
            log.warning("history not read (%s)", sources[0], extra={"client": ctx.client.slug})
            out["poll_failed"] += 1
            continue
        for source in sources:
            if source in SOURCES:
                await _advance(ctx, source, now)


# --- fan out -----------------------------------------------------------------------------------


def _name(workflow: Mapping[str, Any], case: Mapping[str, Any], event: Mapping[str, Any]) -> str:
    payload = event["payload"] or {}
    if payload.get("name"):
        return str(payload["name"])
    if event["task_key"]:
        task, _, _ = _sla(workflow, case["flow_key"], event["task_key"])
        return str(task.get("name") or event["task_key"])
    return ""


def _watch_words(
    workflow: Mapping[str, Any], case: Mapping[str, Any], event: Mapping[str, Any]
) -> str:
    """What a fired watch saw, in words (issue 249): its rule, not its key."""
    key = (event["payload"] or {}).get("watch", "")
    flow = tasks._flow(workflow, case["flow_key"]) or {}
    when = _watch(flow, workflow, key).get("when") if flow else None
    if when is None:
        return "a watched value changed"
    return sandbox.rule_words(when, workflow.get("fields", {}))


def _by(
    workflow: Mapping[str, Any], case: Mapping[str, Any], event: Mapping[str, Any], user: str | None
) -> str:
    """ " by <name>", who did it (issue 500). Whoever takes a step, or asks about one, holds it: on
    a step whose holder a field some may not see decides, that would tell its value, so only the
    colleague asked is told it."""
    name, kind, payload = event.get("by_name"), event["kind"], event["payload"] or {}
    if payload.get("sla"):
        return " after its SLA"
    if kind == "step_taken" or (kind == "help_asked" and user != payload.get("user")):
        flow = tasks._flow(workflow, case["flow_key"])
        unseen = tasks.hidden_fields(workflow, {})
        if not flow or holders.is_secret(workflow, flow, event["task_key"] or "", unseen):
            return ""
    return f" by {name}" if name else ""


def title(
    workflow: Mapping[str, Any],
    case: Mapping[str, Any],
    event: Mapping[str, Any],
    user: str | None = None,
) -> str:
    code, kind, name = case["code"], event["kind"], _name(workflow, case, event)
    if kind in MOVES:
        return f"{MOVES[kind]}{_by(workflow, case, event, user)}: {name} ({code})"
    if kind.startswith("status_changed:"):
        label = notifications.status_label(workflow, case["flow_key"], kind.split(":", 1)[1])
        return f"{code} is now {label or kind.split(':', 1)[1]}"
    if kind == "deadline_action":
        return _late_words(workflow, case, event)
    if kind in notifications.MORE_TIME:
        return _time_words(workflow, f"{name} ({code})", kind, event["payload"])
    if kind == notifications.WENT_ON:
        why = event["payload"]["reason"]
        return f"{code} went on without {name}, which you can still do: {why}"
    if kind == notifications.STEP_REOPENED:
        did, why = event["payload"], REOPENED[event["payload"]["how"]]
        return f"{did['of']} was reopened: {did['reason']}. {name} ({code}) {why}"
    stage = (_stage({**case, "workflow": workflow}, event["stage"] or "") or {}).get("name", "")
    return {
        "task_assigned": f"New task: {name} ({code})",
        "approved": f"{code} was approved",
        "rejected": f"{code} was rejected",
        "sent_back": f"{code} was sent back",
        "stage_started": f"{code}: {stage} started",
        "stage_completed": f"{code}: {stage} completed",
        "case_completed": f"{code} is complete",
        "case_withdrawn": f"{code} was closed"
        if (event["payload"] or {}).get("closed")
        else f"{code} was withdrawn",
        "case_rejected": f"{code} was rejected in {stage}",
        "case_closed": f"{code} was closed" + (f" in {stage}" if stage else ""),
        "overdue": f"Overdue: {name} ({code})",
        "due_soon": f"{(event['payload'] or {}).get('head', 'Due soon')}: {name} ({code})",
        "escalated": f"Escalated to you: {name} ({code})",
        "mentioned": f"You were mentioned on {code}",
        overwrite_reviews.KIND: f"{event.get('by_name') or 'Someone'} replaced your answer to"
        f" {(event['payload'] or {}).get('field', '')} ({code})",
        reassign.HELP_CANCELLED: f"No longer needed: {name} ({code}) changed hands",
        notifications.NOT_TAKEN: f"Nobody has taken {name} ({code}) yet",
        notifications.NOT_SENT: f"Not sent: {name} ({code})."
        f" {(event['payload'] or {}).get('reason', '')}",
        "follow_up_due": f"Back on your list: {name} ({code})",
        "watch_fired": f"{code}: {_watch_words(workflow, case, event)}",
        unreachable.KIND: _nobody(event["payload"] or {}),
        attention.STUCK: _stuck(code, event["payload"] or {}),
        missing_details.OPENED: "Missing details: "
        + ", ".join((event["payload"] or {}).get("fields") or [])
        + f" ({code})",
        missing_approvals.OPENED: f"Approval missing: {(event['payload'] or {}).get('name')}"
        f" ({code})",
    }.get(kind, f"{code}: {kind}")


def _time_words(
    workflow: Mapping[str, Any], step: str, kind: str, payload: Mapping[str, Any]
) -> str:
    """More time for a step (issue 720), its dates as the client's days."""
    zone = ((workflow.get("org") or {}).get("calendar") or {}).get("timezone") or DEFAULT_TIMEZONE

    def day(key: str) -> str:
        at = datetime.fromisoformat(payload[key]).astimezone(ZoneInfo(zone))
        return f"{at.day} {at:%b}"

    why = f": {payload['reason']}" if payload.get("reason") else ""
    return {
        notifications.TIME_ASKED: f"More time asked for {step}, until {day('due')}{why}",
        notifications.TIME_GIVEN: f"{step} is due {day('due')} now, was {day('was')}{why}",
        notifications.TIME_REFUSED: f"No more time for {step}{why}",
        notifications.TIME_TOO_LATE: f"Too late for more time: {step} has ended already",
    }[kind]


REOPENED = {
    "keep_going": "goes on: check whether this changes it",
    "pause": "is paused until it is done again",
    "restart": "starts again, with its earlier answers, once it is done again",
}
"""What a reopened step means for one that started on it (issue 550), by `rework.How`."""


LATE = {
    "add": "others may do it too",
    "reassign": "it was handed over",
    "approve": "approved automatically",
    "reject": "rejected automatically",
    "send_back": "sent back automatically",
    "end_stage": "its stage ended",
    "reject_case": "the case was rejected",
    "close_case": "the case was closed",
}


def _late_words(
    workflow: Mapping[str, Any], case: Mapping[str, Any], event: Mapping[str, Any]
) -> str:
    """What a missed deadline did (issue 516)."""
    payload = event["payload"] or {}
    step, do = f"{_name(workflow, case, event)} ({case['code']})", payload.get("do", "")
    if do == "notify":
        return f"{'Deadline missed' if payload.get('ended_since') else 'Still open'}: {step}"
    did = LATE.get(do)
    if do == "outcome":
        label = approvals.outcome_label(workflow, event["task_key"] or "", payload.get("outcome"))
        did = f"answered “{label}” automatically"
    why = f": {payload['reason']}" if payload.get("reason") else ""
    return f"Deadline missed, {did}: {step}{why}"


MOVES = {
    "step_taken": "Taken",
    "step_released": "Released",
    "step_reassigned": "Reassigned",
    "help_asked": "Help asked",
    "help_answered": "Answered",
}
"""How the notice of each event of issue 500 begins."""


def _nobody(payload: Mapping[str, Any]) -> str:
    """#423: "No one can take 3 steps: Audit · L1"."""
    n = payload.get("steps", 1)
    return f"No one can take {n} step{'' if n == 1 else 's'}: {payload.get('label', '')}"


def _stuck(code: str, payload: Mapping[str, Any]) -> str:
    """Issue 756: "Create vendor didn't finish: MX-0002 and 2 more", in Needs attention's words."""
    step = payload.get("step")
    if payload.get("kind") == "approval":  # issue 844
        what = {
            "to_choose": f"Choose whom to ask: {step}",
            "refused": f"{step} was refused",
            "nobody": f"Nobody asked can decide it: {step}",
            "late": f"Still waiting: {step}",
        }.get(payload.get("cause", ""), f"{step} can't be asked")
    else:
        what = _held_up(payload)
    more = payload.get("cases", 1) - 1
    return f"{what}: {code}" + (f" and {more} more" if more > 0 else "")


def _held_up(payload: Mapping[str, Any]) -> str:
    step, stage = payload.get("step"), payload.get("stage")
    return {
        "waiting": f"{step or stage} waits for someone to start it",
        "unsaved": f"{step}: its details weren't saved",
        "refused": f"{step} couldn't be sent",
        "unheard": f"{step}: its case ended, but this one can't go on",
    }.get(payload.get("kind", ""), f"{step} didn't finish" if step else f"{stage} couldn't start")


_GIVEN = text(
    "select 1 from (select r.kind, r.to_user, exists (select 1 from app.users u"
    # `to_group` holds people, not groups
    " where u.id::text = any(string_to_array(r.to_group, ','))) as people,"
    " row_number() over (order by r.at desc, r.id desc) as latest"
    " from app.task_reassignments r"
    " where r.case_id = :c and r.operaton_task_id = :t and r.kind <> 'claim') g"
    " having bool_or(g.kind = 'reassign' and g.to_user is null and g.people)"
    # not opened to its group since
    " and bool_or(g.latest = 1 and (g.to_user is not null or g.people))"
)


async def _given_by_hand(ctx: ClientContext, event: Mapping[str, Any]) -> bool:
    """Whether the new step was given to several people before this pass (issue 712), and not
    opened to its group since: the event of that tells them, once."""
    async with ctx.db.connect() as conn:
        found = await conn.execute(_GIVEN, {"c": event["case_id"], "t": event["task_id"]})
        return found.first() is not None


async def _performer(ctx: ClientContext, event: Mapping[str, Any]) -> list[tuple[str, str]]:
    """The task's assignee, else its candidates; for an escalation, whom it escalated to; for a
    step that moved or a question, whom it happened to, and nobody else (issue 500)."""
    payload = event["payload"] or {}
    found: dict[str, str] = {}
    # only the poll's own event has `assignee`: whoever took it meanwhile was told by hand too
    if event["kind"] == "task_assigned" and "assignee" in payload:
        if await _given_by_hand(ctx, event):
            return []

    async def add(target: Mapping[str, Any]) -> None:
        for uid, email in await reminders.recipients_for(ctx, target):
            found.setdefault(uid, email)

    # a step that fell back tells only whom it went to, as an escalation does (issue 503)
    given = event["kind"] == "escalated" or bool(payload.get("group"))
    if given:
        if payload.get("user"):
            await add({"user": payload["user"]})
        else:  # by hand (issue 506), to a level and those above it: `groups`
            for group in payload.get("groups") or [payload.get("group")]:
                if group and (target := reminders.group_target(group)):
                    await add(target)
    elif event["kind"] == "deadline_action" and "users" not in payload:  # whoever held it
        await add({"user": payload.get("holder")})
        return list(found.items())
    elif named := payload.get("users") or [payload.get("user") or payload.get("assignee")]:
        for user in filter(None, named):
            await add({"user": user})
    if not found and event["task_id"] and not given and event["kind"] not in MOVES:
        for task_id in payload.get("tasks") or [event["task_id"]]:  # issue 775: each
            try:  # a task still open: its assignee, else its candidates
                task = await ctx.operaton.get_task(task_id)
                for uid, email in await reminders.people(ctx, task):
                    found.setdefault(uid, email)
            except (NotFound, OperatonError):
                pass
    return list(found.items())


async def _recipients(
    ctx: ClientContext, to: Any, event: Mapping[str, Any], case: Mapping[str, Any]
) -> list[tuple[str, str]]:
    if to == "performer":
        return await _performer(ctx, event)
    if to == "initiator":
        return await reminders.recipients_for(ctx, {"user": str(case["created_by"])})
    if to == "holders_manager":  # issue 516
        async with ctx.db.connect() as conn:
            holder = (event["payload"] or {}).get("holder")
            boss = await reminders.manager_of(conn, holder) if holder else None
        return await reminders.recipients_for(ctx, {"user": boss}) if boss else []
    if to == "next_level":  # a deadline that only tells
        task_def, _, link = _sla(case["workflow"], case["flow_key"], event["task_key"] or "")
        groups, _ = await _target_users(ctx, case, to, task_def, link)
        targets = [t for g in groups if (t := reminders.group_target(g))]
        return [p for t in targets for p in await reminders.recipients_for(ctx, t)]
    if isinstance(to, dict) and "from_field" in to:
        out: list[tuple[str, str]] = []
        for user in await _field_users(ctx, case["id"], to["from_field"]):
            out += await reminders.recipients_for(ctx, {"user": user})
        return out
    return await reminders.recipients_for(ctx, to)


async def _wanted(
    ctx: ClientContext, event: Mapping[str, Any], case: Mapping[str, Any], flow: Mapping[str, Any]
) -> dict[tuple[str, str], str]:
    """(user id, channel) -> email, for everyone the event is for: by the flow's rules (the
    defaults when `notify` is unset), the mentioned user or the assignee for the two events no
    rule drives. Active users only; never the one who did it."""
    kind, payload = event["kind"], event["payload"] or {}
    pairs: list[tuple[Any, str]]
    if kind in ("mentioned", "follow_up_due", notifications.NOT_SENT, overwrite_reviews.KIND):
        pairs = [({"user": payload["user"]}, "in_app"), ({"user": payload["user"]}, "email")]
    elif kind == reassign.HELP_CANCELLED:  # #553: the colleague whose question was withdrawn
        pairs = [({"user": payload["user"]}, "in_app")]
    elif kind == notifications.NOT_TAKEN:  # issue 712: who gave it, else the client admins
        to = {"user": payload["user"]}
        if not await reminders.recipients_for(ctx, to):
            to = {"client_admins": True}
        pairs = [(to, "in_app"), (to, "email")]
    elif kind == notifications.STEP_REOPENED:  # issue 550: whoever has the step it touches
        pairs = [("performer", "in_app")]
    elif kind == notifications.WENT_ON:  # issue 775: whoever is late
        pairs = [("performer", "in_app"), ("performer", "email")]
    elif kind in notifications.MORE_TIME:  # issue 720: whom it concerns, by name
        concerned: list[Any] = [{"users": payload["tell"]}]
        concerned += ["performer"] if payload.get("performer") else []
        pairs = [(t, channel) for t in concerned for channel in ("in_app", "email")]
    elif kind in TO_ADMINS:
        pairs = [({"client_admins": True}, "in_app"), ({"client_admins": True}, "email")]
    elif kind in ASKED:  # the people it is asked of
        targets = [{"user": u} for u in payload.get("users") or []] + [
            t for g in payload.get("groups") or [] if (t := reminders.group_target(g))
        ]
        pairs = [(t, channel) for t in targets for channel in ("in_app", "email")]
    elif kind == "watch_fired":  # whom the watch names, not the flow's rules (issue 249)
        then = _watch(flow, case["workflow"], payload.get("watch", "")).get("then") or {}
        pairs = [(n["to"], n["channel"]) for n in then.get("notify") or []]
    elif kind == "deadline_action" and payload.get("do") == "notify":  # whom the deadline names
        pairs = [(payload["to"], payload["channel"])]
    else:
        rules = DEFAULTS if flow.get("notify") is None else flow["notify"]
        pairs = [(r["to"], r["channel"]) for r in rules if r["on"] == kind]
        if flow.get("notify") is None and payload.get("ended"):  # issue 516
            pairs.append(("initiator", "email"))
    out: dict[tuple[str, str], str] = {}
    actor = str(event["actor"]) if event["actor"] else None
    for to, channel in pairs:
        people = (
            await reminders.recipients_for(ctx, to)
            if isinstance(to, dict) and ("user" in to or "users" in to)
            else await _recipients(ctx, to, event, case)
        )
        for uid, email in people:
            if uid != actor:
                out.setdefault((uid, channel), email)
    if kind == "case_withdrawn" and payload.get("closed") and out:  # issue 516
        for told in await _wanted(ctx, {**event, "kind": "case_closed"}, case, flow):
            out.pop(told, None)  # `case_closed` tells them there: one notice for one act
    if kind in notifications.STEP_MOVED and out:  # issue 500: one notice for one act
        rules = DEFAULTS if flow.get("notify") is None else flow["notify"]
        for uid, channel, on in await _has_it(ctx, payload):
            if {"on": on, "to": "performer", "channel": channel} in rules:
                out.pop((uid, channel), None)
    return out


async def _has_it(ctx: ClientContext, payload: Mapping[str, Any]) -> list[tuple[str, str, str]]:
    """(user id, channel, event) of whoever has the moved step now, and the event that tells them so
    already: `task_assigned`, or `escalated` when an SLA moved it."""
    if (sla := payload.get("sla")) is None:
        found, on = {payload["to"]} if payload.get("to") else set(), "task_assigned"
    else:
        found, on = set(sla["users"]), "escalated"
        for group in sla["groups"]:
            if target := reminders.group_target(group):
                found |= {uid for uid, _ in await reminders.recipients_for(ctx, target)}
    return [(uid, channel, on) for uid in sorted(found) for channel in ("in_app", "email")]


def _link(event: Mapping[str, Any], case: Mapping[str, Any]) -> str:
    if event["kind"] in TO_ADMINS:
        return ATTENTION
    if event["kind"] == notifications.TIME_ASKED:  # they may not be able to open the step
        return MY_ATTENTION
    if event["kind"] == missing_details.OPENED:  # #424: the request's own page
        return f"/app/missing-details/{(event['payload'] or {}).get('id')}"
    if event["kind"] == missing_approvals.OPENED:  # issue 844: it opens as a step does
        request = approval_requests.PREFIX + str((event["payload"] or {}).get("id"))
        return f"/app/cases/{case['code']}?tab=tasks&task={request}"
    # the step itself: with their answers, or to give it to someone else
    if event["kind"] in (notifications.NOT_SENT, notifications.NOT_TAKEN):
        return f"/app/cases/{case['code']}?tab=tasks&task={event['task_id']}"
    comment = (event["payload"] or {}).get("comment") if event["kind"] == "mentioned" else None
    if comment is not None:  # issue 470: the case page opens its comments at this one
        return f"/app/cases/{case['code']}?comment={int(comment)}"
    return f"/app/cases/{case['code']}"


async def _link_for(
    ctx: ClientContext, event: Mapping[str, Any], case: Mapping[str, Any], user: str
) -> str:
    """`_link`, but their inbox for someone who lost the case with the step (issue 500): a level
    that sees only its own cases would open a 404. The inbox says who has it."""
    link = _link(event, case)
    moved = event["kind"] == "deadline_action" and event["payload"].get("do") == "reassign"
    if event["kind"] not in notifications.STEP_MOVED and not moved:
        return link
    try:
        async with ctx.db.connect() as conn:
            on = (await tasks._cases_by_code(conn, [case["code"]]))[case["code"]]
            levels = (await tasks.person(conn, UUID(user))).levels
        return link if await cases.visible(ctx, UUID(user), on, levels) else "/app"
    except (ApiError, OperatonError):  # the engine is down: the notice matters more than its link
        return link


async def fan_out(ctx: ClientContext, out: Counter[str]) -> None:
    async with ctx.db.connect() as conn:
        events = [
            dict(e)
            for e in (
                await conn.execute(
                    text(
                        "select id, kind, case_id, task_id, task_key, stage, actor, payload, at"
                        " from app.events where processed_at is null order by id limit :n"
                    ),
                    {"n": BATCH},
                )
            ).mappings()
        ]
        found = {
            c["id"]: dict(c)
            for c in (
                await conn.execute(
                    text(
                        "select id, code, flow_key, release_version, created_by from app.cases"
                        # an archived case (issue 555) tells nobody: its events just go
                        " where archived_at is null and id = any(:ids)"
                    ),
                    {"ids": sorted({e["case_id"] for e in events})},
                )
            ).mappings()
        }
        workflows = await tasks._workflows(conn, {c["release_version"] for c in found.values()})
        named = (*MOVES, overwrite_reviews.KIND)
        doers = {e["actor"] for e in events if e["kind"] in named and e["actor"]}
        names = await tasks.names_of(conn, doers) if doers else {}
    for event in events:
        event["by_name"] = names.get(str(event["actor"]))
        case = found.get(event["case_id"])
        workflow = workflows.get(case["release_version"]) if case else None
        flow = tasks._flow(workflow, case["flow_key"]) if workflow else None
        wanted = (
            await _wanted(ctx, event, {**case, "workflow": workflow}, flow) if case and flow else {}
        )
        links = {u: await _link_for(ctx, event, case, u) for u in {u for u, _ in wanted}}
        async with ctx.db.begin() as conn:
            for (user, channel), _ in wanted.items():
                await conn.execute(
                    text(
                        "insert into app.notifications (event_id, user_id, channel, case_id,"
                        " title, link) values (:event, :user, :channel, :case, :title, :link)"
                        " on conflict (event_id, user_id, channel) do nothing"
                    ),
                    {
                        "event": event["id"],
                        "user": user,
                        "channel": channel,
                        "case": case["id"],
                        "title": title(workflow, case, event, user),
                        "link": links[user],
                    },
                )
                out[f"notified_{channel}"] += 1
            await conn.execute(
                text("update app.events set processed_at = now() where id = :id"),
                {"id": event["id"]},
            )


# --- mail --------------------------------------------------------------------------------------


async def mail_out(ctx: ClientContext, mail: httpx.AsyncClient | None, out: Counter[str]) -> None:
    """Mails the due `email` rows. A rehearsal's (issue 361) are settled without a send, and
    stamped suppressed unless the person switched email off: the console's outbox lists those,
    whether email is set up or not (#472). A live client's wait for `mail`; those of a case archived
    since, perhaps while one was being sent (issue 555), are settled the same way."""
    rehearsal = not invites.mails_people(ctx.client)
    if mail is None and not rehearsal:
        return
    async with ctx.db.begin() as conn:
        rows = [
            dict(r)
            for r in (
                await conn.execute(
                    text(
                        "update app.notifications n set sent_at = now(),"
                        " suppressed_at = case when (:rehearsal or n.case_id in"
                        " (select id from app.cases where archived_at is not null)) and"
                        " u.preferences->>'email_notifications' is distinct from 'off'"
                        " then now() end from app.users u"
                        " where u.id = n.user_id and n.id in (select id from app.notifications"
                        " where channel = 'email' and sent_at is null order by id limit :n"
                        " for update skip locked) returning n.id, n.title, n.link, u.email,"
                        " u.preferences->>'email_notifications' as pref, n.suppressed_at"
                    ),
                    {"n": BATCH, "rehearsal": rehearsal},
                )
            ).mappings()
        ]
    if rehearsal:
        for row in rows:
            out["email_skipped" if row["pref"] == "off" else "email_suppressed"] += 1
        return
    base = os.environ.get("CLIENT_APP_BASE_URL", "").rstrip("/")
    for row in rows:
        if row["pref"] == "off":
            out["email_skipped"] += 1  # settled above: nothing to send, nothing to retry
            continue
        if row["suppressed_at"] is not None:
            out["email_suppressed"] += 1
            continue
        try:
            await invites.email(
                mail,
                row["email"],
                " ".join(row["title"].split()),  # a subject is one line; a reason may be several
                f"{row['title']}\n\nOpen it: {base}{row['link']}\n",
                f"zm-notify:{row['id']}",
            )
        except httpx.HTTPError as e:
            status = e.response.status_code if isinstance(e, httpx.HTTPStatusError) else None
            log.warning(
                "notification mail not sent (%s)",
                status or type(e).__name__,
                extra={"client": ctx.client.slug},
            )
            async with ctx.db.begin() as conn:
                await conn.execute(
                    text(
                        "update app.notifications set sent_at = null, send_error = :why"
                        " where id = :id"
                    ),
                    {"id": row["id"], "why": invites.why(e)},
                )
            out["email_failed"] += 1
            continue
        out["emailed"] += 1


async def send(
    ctx: ClientContext, mail: httpx.AsyncClient | None, now: datetime | None = None
) -> Counter[str]:
    """One pass: poll the engine's history, turn new events into notifications, mail the unsent.
    Counts `events`, `notified_in_app`, `notified_email`, `emailed`, `email_failed`,
    `email_suppressed`."""
    now = now or datetime.now(UTC)
    out: Counter[str] = Counter()
    await poll(ctx, now, out)
    await fan_out(ctx, out)
    await mail_out(ctx, mail, out)
    return out
