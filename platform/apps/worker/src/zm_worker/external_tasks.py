"""External tasks of the stage processes (#223): the worker runs the steps the engine can't.

A start-case step is an external task on the topic `zm-start-case`. For each ready client a pass
locks the open tasks of the known topics and hands each to its handler (`TOPICS`, so a later topic
is one entry), then tells the stages waiting for a case they opened that it has ended.

`handle_start_case` opens the child case through the API's own start path, in process
(`zm_api.tasks.start_case`), with a start key made from the task id: a task fetched again after a
crash or an expired lock finds its child instead of opening another. A refused start (a flow that
is gone, a required value missing) is an incident carrying the reason; an engine or database
failure counts retries down. The client comes from the context, never from the task.

A waiting step's child is polled, not listened for: its `case_status` is already set by the end
events (`completed`, `closed:*`, `rejected:*`); an instance ended from outside is
`withdrawn`. The result goes to the stage as a message; one the engine refuses (the stage
hasn't reached its catch event yet) stays unsent in `app.case_links.notified_at`, so the table is
the outbox. `notified_at` is also set when there is nobody to tell any more (issue 724): the stage
is over, or its step ran again and opened a newer case. Needs PLATFORM_DATABASE_URL and
SECRETS_ENCRYPTION_KEY, like the reconciler.
"""

import asyncio
import logging
import os
import socket
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from functools import partial
from typing import Any
from uuid import UUID

import sentry_sdk
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection

from zm_api import connections, handovers, hooks, one_value, reassign, releases, tasks
from zm_api.context import ClientContext, PlatformRegistry, Resolver
from zm_api.errors import ApiError, ServiceUnavailable
from zm_api.operaton import OperatonError
from zm_api.registry import ready_clients
from zm_api.uniques import UniqueRefused
from zm_compiler.compile import (
    RULE_TOPIC,
    START_CASE_TOPIC,
    child_done_message,
    connector_error,
    connector_topic,
)
from zm_schema.blocks import steps_in
from zm_worker import connectors
from zm_worker.connectors import Busy, DataRefused, Refused, Unsaved

log = logging.getLogger("zm_worker.external_tasks")

WORKER_ID = f"zm-worker-{socket.gethostname()}-{os.getpid()}"
LOCK_MS = 300_000
"""How long a fetched task stays ours; after a crash it comes back once this has passed."""
MAX_TASKS = 10
"""Tasks one client's pass takes."""
PASS_S = 10
"""After this long a client's pass starts no more of them: they go back, for the next pass. So one
slow system holds a pass, and every client's next one, for this plus one request, not ten."""
CLIENTS_AT_ONCE = 5
RETRIES = 3
RETRY_TIMEOUT_MS = 60_000
CONNECTOR_WAITS_MS = {2: 60_000, 1: 600_000}
"""#245: a connector's tries left -> how long until the next one: 1 minute, then 10."""
WAIT_MS = 30_000
"""How long a step is put off while an answer it reads isn't saved (issue 694)."""
LINK_KEY = "zm-link:"


@dataclass(frozen=True)
class Parent:
    id: UUID
    created_by: UUID
    flow: str
    workflow: dict[str, Any]


def transient(e: Exception) -> bool:
    """An engine or database failure, or a case someone else is changing, which another try may get
    past; any other `ApiError` is the request refused (400 from the engine, an unknown flow, a
    missing value)."""
    if isinstance(e, OperatonError):
        return e.upstream_status != 400
    again = ServiceUnavailable | reassign.Busy | SQLAlchemyError | OSError
    return isinstance(e, again) or not isinstance(e, ApiError)


def reason(e: Exception) -> str:
    """What the incident says, which client admins read (#245): an `ApiError`'s or `Refused`'s own
    words. Any other error's text can carry SQL or a host name, so only its type; the log has it."""
    if not isinstance(e, ApiError | Refused | Busy):
        return f"Something went wrong on our side ({type(e).__name__})"
    detail = str(e.args[0]) if e.args and e.args[0] else type(e).__name__
    errors = getattr(e, "errors", None)
    if errors:
        detail += ": " + "; ".join(f"{x.path} {x.message}" for x in errors)
    return detail


def find_step(workflow: Mapping[str, Any], flow_key: str, step_id: str) -> dict[str, Any] | None:
    """The `start_case` of the step in the flow's stages (sub-flow stages included)."""
    flow = tasks._flow(workflow, flow_key)
    for stage in flow["stages"] if flow else []:
        for item in steps_in(stage["tasks"]):  # in a block too (#215)
            if item.get("id") == step_id and "start_case" in item:
                return dict(item["start_case"])
    return None


def child_result(state: str | None, status: str | None) -> str | None:
    """How a child case ended, from its process instance's state and `case_status`; None while
    it runs (or ended in no way the case's own end events record)."""
    if state == "ACTIVE" or state is None:
        return None
    if status in ("completed", "withdrawn"):  # withdrawn: its withdraw event (issue 220)
        return status
    if status is not None and status.startswith(("closed:", "rejected:")):
        return "rejected"
    if status == "closed":  # a person closed it (#526): its work was given up, not refused
        return "withdrawn"
    return "withdrawn" if state == "EXTERNALLY_TERMINATED" else None


# --- the client's database ---------------------------------------------------------------------


async def _linked_child(ctx: ClientContext, task_id: str) -> str | None:
    """The id of the case the step opened; `deleted` when that one is gone for good since (issue
    556): the step doesn't open another."""
    async with ctx.db.connect() as conn:
        return (
            await conn.execute(
                text(
                    "select coalesce(cast(child_case_id as text), 'deleted') from app.case_links"
                    " where external_task_id = :t"
                ),
                {"t": task_id},
            )
        ).scalar_one_or_none()


async def _parent(ctx: ClientContext, code: str) -> Parent | None:
    """The case a stage process belongs to: its business key is the case code."""
    async with ctx.db.connect() as conn:
        row = (
            (
                await conn.execute(
                    text(
                        "select c.id, c.created_by, c.flow_key, r.workflow from app.cases c"
                        " join app.releases r on r.version = c.release_version where c.code = :c"
                        " and c.deleting_at is null"
                    ),
                    {"c": code},
                )
            )
            .mappings()
            .one_or_none()
        )
    return (
        None
        if row is None
        else Parent(row["id"], row["created_by"], row["flow_key"], row["workflow"])
    )


async def _initiator(ctx: ClientContext, parent: Parent) -> UUID:
    """The user of the parent's latest submission; none yet: whoever started the parent."""
    async with ctx.db.connect() as conn:
        return await tasks.latest_submitter(conn, parent.id) or parent.created_by


async def _values(ctx: ClientContext, parent: Parent, mapping: Mapping[str, str]) -> dict[str, Any]:
    """The child's start values: each mapped parent field's latest value, those set only; `Unsaved`
    while one is on its way."""
    have = await connectors.saved_values(ctx, parent.id, list(mapping.values()))
    return {child: have[src] for child, src in mapping.items() if have.get(src) is not None}


async def _in_chain(ctx: ClientContext, parent: Parent, flow: str) -> int:
    """How many cases of `flow` are in the chain that opened the parent, itself included (issue
    487): by steps, date rules and schedules. A case deleted for good ends the chain."""
    async with ctx.db.connect() as conn:
        return (
            await conn.execute(
                text(
                    "with recursive opened(source, child) as ("
                    " select parent_case_id, child_case_id from app.case_links"
                    " union all select source_case_id, started_case_id from app.date_rule_runs"
                    " union all select source_case_id, started_case_id from app.schedule_runs"
                    "), chain(id) as (select cast(:c as uuid) union"  # union: a case counts once
                    " select o.source from opened o join chain on o.child = chain.id"
                    " where o.source is not null)"
                    " select count(*) from chain join app.cases c using (id) where c.flow_key = :f"
                ),
                {"c": parent.id, "f": flow},
            )
        ).scalar_one()


async def _record(
    conn: AsyncConnection,
    parent: Parent,
    child: UUID | None,
    step: str,
    task: Mapping[str, Any],
    wait: bool,
) -> None:
    """`child` None: the step was at its limit; what waits for a case hears `withdrawn`. The step
    run again waits for this case only: what it opened before can't end this wait (issue 724)."""
    await conn.execute(
        text(
            "update app.case_links set notified_at = now() where parent_instance_id = :i"
            " and step = :s and external_task_id <> :t and wait and notified_at is null"
        ),
        {"i": task["processInstanceId"], "s": step, "t": task["id"]},
    )
    await conn.execute(
        text(
            "insert into app.case_links (parent_case_id, child_case_id, step,"
            " parent_instance_id, external_task_id, wait, result)"
            " values (:p, :c, :s, :i, :t, :w, :r) on conflict (external_task_id) do nothing"
        ),
        {
            "p": parent.id,
            "c": child,
            "s": step,
            "i": task["processInstanceId"],
            "t": task["id"],
            "w": wait,
            "r": None if child else "withdrawn",
        },
    )


# --- the start-case step -----------------------------------------------------------------------


async def handle_start_case(ctx: ClientContext, task: Mapping[str, Any]) -> str:
    """Open the child case of a start-case step and complete the task with its id. Returns what
    happened: `started`, `resumed` (already linked: only completed), `limited` (its `limit` is
    reached: none is opened), `waiting` (a value it hands over isn't saved yet), `refused` or
    `retry`."""
    step = str(task["activityId"])
    try:
        child = await _linked_child(ctx, task["id"])
        outcome = "resumed"
        if child is None:
            outcome = "started"
            parent = await _parent(ctx, str(task.get("businessKey") or ""))
            if parent is None:
                raise Refused("The case this step belongs to was not found")
            spec = find_step(parent.workflow, parent.flow, step)
            if spec is None:
                raise Refused(f"The step '{step}' is not in the case's release")

            async def link(conn: AsyncConnection, opened: UUID | None) -> None:
                await _record(conn, parent, opened, step, task, bool(spec.get("wait")))

            limit = spec.get("limit")
            opened, linked = None, False
            if limit is not None and await _in_chain(ctx, parent, spec["flow"]) >= limit:
                outcome, child = "limited", "deleted"  # as `_linked_child` reads it back
            else:
                # linked in the transaction that saves it: its own steps, which may run at once,
                # find who opened it when they count the chain
                case, linked = await tasks.start_case(
                    ctx,
                    await _initiator(ctx, parent),
                    spec["flow"],
                    await _values(ctx, parent, spec.get("map") or {}),
                    start_key=f"{LINK_KEY}{task['id']}",
                    check_starter=False,  # the flow's author wired the step: that is the permission
                    record=link,
                )
                child = opened = case.id
            if not linked:
                async with ctx.db.begin() as conn:
                    await link(conn, opened)
        await ctx.operaton.complete_external(task["id"], WORKER_ID, {f"{step}_child": str(child)})
        return outcome
    except Unsaved:
        return await _wait(ctx, task)
    except Exception as e:
        return await _failed(ctx, task, e)


async def _wait(ctx: ClientContext, task: Mapping[str, Any]) -> str:
    """Put a step off untried: an answer it reads isn't saved yet (issue 694). One that can't be
    saved is on Needs attention itself. By its lock, as each unlock is an entry in the history."""
    try:
        await ctx.operaton.extend_external(task["id"], WORKER_ID, WAIT_MS)
    except Exception:  # the lock runs out and the task comes back, as in `_fail`
        log.exception("could not put off task %s", task["id"])
    return "waiting"


async def _failed(
    ctx: ClientContext, task: Mapping[str, Any], e: Exception, waits: Mapping[int, int] = {}
) -> str:
    """Report a step's error: an incident at once when it can't run as written (`refused`), else
    another try (`retry`) until none is left; `waits`: tries left -> how long until the next."""
    if isinstance(e, Refused) or (isinstance(e, ApiError) and not transient(e)):
        await _fail(ctx, task, reason(e), 0)
        return "refused"
    log.warning("step %s failed: %r", task["activityId"], e, extra={"client": ctx.client.slug})
    left = max((RETRIES if task.get("retries") is None else int(task["retries"])) - 1, 0)
    await _fail(ctx, task, reason(e), left, waits.get(left, RETRY_TIMEOUT_MS))
    return "retry"


async def _fail(
    ctx: ClientContext,
    task: Mapping[str, Any],
    message: str,
    retries: int,
    wait_ms: int = RETRY_TIMEOUT_MS,
) -> None:
    """Report the failure; retries 0 is an incident with `message`, the lock given back at once so
    Retry and Do it by hand need not wait for it. If even that fails the lock runs out and the
    task comes back."""
    try:
        await ctx.operaton.external_failure(
            task["id"], WORKER_ID, message, retries, wait_ms if retries else 0
        )
    except Exception:
        log.exception("could not report a failure of task %s", task["id"])


# --- a connector's step (#245) -----------------------------------------------------------------


async def handle_connector(ctx: ClientContext, task: Mapping[str, Any]) -> str:
    """Run the step's connector, save its values as the client's system user, then complete the
    task with the few a rule reads (D5). They are saved first and once per task, so a run repeated
    after a crash only completes. While the client isn't live (#364) a connector that reaches
    another system never runs: `connectors.stand_in` answers in its place. Returns `ran`,
    `stood_in`, `resumed` (an earlier try had saved it), `sent_back` (to the step's `on_error`),
    `waiting` (an answer it reads isn't saved yet), `refused` (an incident), `retry`, or `away`:
    the case moved or was archived meanwhile. Nothing is reported then, as the engine has the task
    paused or gone; a restore brings it back with every try it had."""
    try:
        step, run = await connectors.load(ctx, task)
        it = step.integration
        outcome = "resumed"
        if run is None:
            rehearsal = ctx.client.stage != "live" and it["connector"] in connectors.STANDS_IN
            outcome = "stood_in" if rehearsal else "ran"
            try:
                comment = None
                if rehearsal:
                    found, comment = await connectors.stand_in(step)
                else:
                    found = await connectors.CONNECTORS[it["connector"]](step)
                keys = list(it.get("outputs", {}).values())
                given = await hooks.limits(ctx, step.case, step.workflow)
                found = hooks.check_fields(step.workflow, keys, found, not rehearsal, given)
                run = connections.Run(found, connections.DONE, comment)
            except DataRefused as e:
                if it.get("on_error") is None:
                    raise Refused(str(e)) from e
                run = connections.Run({}, connections.REFUSED, str(e))
        # one change of the case at a time, up to the engine's part of it (issue 477)
        async with reassign.moving(ctx, step.case.id) as held:
            within = handovers.on(ctx, held)
            save = partial(connections.save_run, within, step.case, step.id, it, task["id"])
            try:
                engine = await save(step.system, run)
            except UniqueRefused as e:  # #481: what it returned is another case's (a vendor code)
                if it.get("on_error") is None or run.outcome != connections.DONE:
                    raise
                run = connections.Run({}, connections.REFUSED, e.detail)
                engine = await save(step.system, run)
            if run.outcome == connections.REFUSED:
                code, why = connector_error(it["connector"]), run.comment or ""
                await ctx.operaton.external_bpmn_error(task["id"], WORKER_ID, code, why)
                return "sent_back"
            own = [str(task["processInstanceId"])]
            async with one_value.everywhere(within, step.case, own, engine) as told:
                await ctx.operaton.complete_external(task["id"], WORKER_ID, told.values)
            return outcome
    except connections.Away as e:
        log.info("step %s: %s", task["activityId"], e, extra={"client": ctx.client.slug})
        return "away"
    except Unsaved:
        return await _wait(ctx, task)
    except Exception as e:
        return await _failed(ctx, task, e, CONNECTOR_WAITS_MS)


# --- what a rule table collected (issue 557) ---------------------------------------------------


async def handle_rule_result(ctx: ClientContext, task: Mapping[str, Any]) -> str:
    """Put what the rows a rule step matched give in its table's field, as the client's system
    user, then complete the task with what a rule reads of it. Returns `filled`, `refused` (an
    incident), `retry` or `away`, as `handle_connector`."""
    try:
        release = await releases.release_for_task(ctx, str(task["processDefinitionId"]))
        step, field, value = tasks.rule_result(release.workflow, task)
        code = str(task.get("businessKey") or "")
        async with ctx.db.connect() as conn:
            case = (await tasks._cases_by_code(conn, [code])).get(code)
            system = await hooks._system_user(conn)
        if case is None:
            raise Refused("The case this step belongs to was not found")
        case = tasks.at_least(case, release.version)  # a move may have it there already
        # one change of the case at a time, up to the engine's part of it (issue 477)
        async with reassign.moving(ctx, case.id) as held:
            within = handovers.on(ctx, held)
            save = partial(connections.save_rule, within, case, step, task["id"])
            engine = await save(field, value, system)
            own = [str(task["processInstanceId"])]
            async with one_value.everywhere(within, case, own, engine) as told:
                await ctx.operaton.complete_external(task["id"], WORKER_ID, told.values)
        return "filled"
    except connections.Away as e:
        log.info("step %s: %s", task["activityId"], e, extra={"client": ctx.client.slug})
        return "away"
    except Exception as e:
        return await _failed(ctx, task, e)


TOPICS: dict[str, Callable[[ClientContext, Mapping[str, Any]], Awaitable[str]]] = {
    START_CASE_TOPIC: handle_start_case,
    RULE_TOPIC: handle_rule_result,
    **{connector_topic(c): handle_connector for c in connectors.CONNECTORS},
}


# --- waiting steps -----------------------------------------------------------------------------


async def notify_waiting(ctx: ClientContext) -> Counter[str]:
    """Record how each linked child ended (waiting or not: the header shows it), then message
    the stage waiting for it, for the links that wait. One Operaton refuses is counted
    (`Needs attention` from `tasks.STUCK_AFTER`) and the others go on; with no answer the pass
    ends, as each of them would wait for the same timeout.

    shortcut: a stage whose own work outlasts the timeout holds up those after it; when that
    happens, take the longest untried first."""
    out: Counter[str] = Counter()
    async with ctx.db.connect() as conn:
        pending = (
            (
                await conn.execute(
                    text(
                        "select l.id, l.step, l.wait and l.notified_at is null as wait,"
                        " l.parent_instance_id, l.result, l.failures, c.process_instance_id,"
                        " p.code as parent"
                        # a child deleted for good (issue 556) left its result
                        " from app.case_links l left join app.cases c on c.id = l.child_case_id"
                        " join app.cases p on p.id = l.parent_case_id"
                        " where (l.result is null and c.deleting_at is null and c.id is not null)"
                        " or (l.result is not null and l.wait and l.notified_at is null)"
                        " order by l.id"
                    )
                )
            )
            .mappings()
            .all()
        )
    results = await _results(ctx, [k["process_instance_id"] for k in pending if not k["result"]])
    unreceived = []
    for link in pending:
        result = link["result"]
        if result is None:
            result = results.get(link["process_instance_id"])
            if result is None:
                continue
            await _note(ctx, link, "result = :r where id = :i and result is null", r=result)
            out["resulted"] += 1
        if not link["wait"]:  # nothing waits for it: the result is all there is to do
            continue
        step = link["step"]
        try:
            sent = await ctx.operaton.correlate(
                child_done_message(step), link["parent_instance_id"], {f"{step}_result": result}
            )
        except ApiError as e:  # `NotFound` too: a failing step can say something doesn't exist
            if not tasks.refused(e):
                raise
            await _refused_to_hear(ctx, link, e)
            out["error"] += 1
            continue
        if sent:
            await _note(ctx, link, "notified_at = now() where id = :i")
            out["notified"] += 1
        else:
            unreceived.append(link)
    if not unreceived:
        return out
    stages = await ctx.operaton.histories([k["parent_instance_id"] for k in unreceived])
    for link in unreceived:
        stage = stages.get(link["parent_instance_id"])
        if stage is None or stage.get("endTime"):  # over (issue 724): there is nobody to tell
            await _note(ctx, link, "notified_at = now() where id = :i")
            out["over"] += 1
            continue
        out["unreceived"] += 1  # no receiver yet, or on hold: the next pass tries again
        if link["failures"]:
            reset = "failures = 0, last_error = null, failing_since = null where id = :i"
            await _note(ctx, link, reset)
    return out


async def _results(ctx: ClientContext, children: list[str]) -> dict[str, str | None]:
    """How each of these child cases ended, by its process instance (`child_result`)."""
    states = await ctx.operaton.histories(children)
    ended = [i for i, found in states.items() if found.get("state") not in (None, "ACTIVE")]
    status: dict[str, str | None] = {}
    for n in range(0, len(ended), 100):
        for v in await ctx.operaton.history_variables(ended[n : n + 100], ["case_status"]):
            status.setdefault(v["processInstanceId"], v.get("value"))
    return {i: child_result(states[i].get("state"), status.get(i)) for i in ended}


async def _note(ctx: ClientContext, link: Mapping[str, Any], what: str, **values: Any) -> None:
    async with ctx.db.begin() as conn:
        await conn.execute(text(f"update app.case_links set {what}"), {"i": link["id"], **values})


async def _refused_to_hear(ctx: ClientContext, link: Mapping[str, Any], e: ApiError) -> None:
    """The waiting case can't go on: a rule right after the wait fails, say. Logged until it is on
    Needs attention, not every 5 seconds for as long as it lasts."""
    why = getattr(e, "upstream_message", None) or reason(e)
    if link["failures"] < tasks.STUCK_AFTER:
        log.error(
            "case %s couldn't go on after its wait at step %s: %s",
            link["parent"],
            link["step"],
            why,
            extra={"client": ctx.client.slug},
        )
    await _note(
        ctx,
        link,
        "failures = failures + 1, last_error = :e, failing_since = coalesce(failing_since, now())"
        " where id = :i",
        e=why[:1000],
    )


# --- the pass ----------------------------------------------------------------------------------


async def run_client(ctx: ClientContext) -> Counter[str]:
    out: Counter[str] = Counter()
    fetched = await ctx.operaton.fetch_and_lock(WORKER_ID, list(TOPICS), LOCK_MS, MAX_TASKS)
    until = time.monotonic() + PASS_S
    for n, task in enumerate(fetched):
        if time.monotonic() > until:
            for left in fetched[n:]:
                await ctx.operaton.unlock_external(left["id"])
            break
        handler = TOPICS.get(task.get("topicName", ""))
        if handler is None:  # a topic we didn't ask for: leave it to its lock
            continue
        out[await handler(ctx, task)] += 1
    out += await notify_waiting(ctx)
    return out


async def run_all() -> dict[str, Counter[str]]:
    """Client slug → counts (`started`, `ran`, `filled`, `resumed`, `sent_back`, `waiting`,
    `refused`, `retry`, `resulted`, `notified`, `unreceived`, `over`, or `error`). Clients run side
    by side; one failing is logged and doesn't stop the others."""
    registry = PlatformRegistry()
    resolver = Resolver(registry)
    out: dict[str, Counter[str]] = {}
    try:
        async with registry.engine().connect() as conn:
            rows = await ready_clients(conn)
        gate = asyncio.Semaphore(CLIENTS_AT_ONCE)

        async def one(row: Any) -> None:
            async with gate:
                with sentry_sdk.isolation_scope() as scope:
                    scope.set_tag("client", row.slug)
                    try:
                        out[row.slug] = await run_client(await resolver.context(row))
                    except Exception:
                        log.exception("external tasks failed", extra={"client": row.slug})
                        out[row.slug] = Counter(error=1)
                        return
                    if out[row.slug]:
                        counts = dict(out[row.slug])
                        log.info("external tasks %s", counts, extra={"client": row.slug})

        await asyncio.gather(*(one(row) for row in rows))
    finally:
        await resolver.aclose()
    return out


def run_once() -> dict[str, Counter[str]]:
    return asyncio.run(run_all())
