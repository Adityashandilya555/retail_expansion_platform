"""End a case, or delete its data (issue 526).

`end_case` closes a case whatever its flow offers: it needs no withdraw event in the compiled
process. The API ends the main process instance itself, one of two ways:

- **no clean-up to run** (no finished stage has any, or the person skipped it): `case_status` is
  set to `closed`, then the instance is deleted, which cancels its stages and tasks and keeps the
  history;
- **clean-up to run**: one process instance modification cancels everything that runs and starts the
  clean-up of each finished stage (its compensation handler, `cleanup-<stage>`), and of each whose
  steps to undo were done, finished or not (issue 525), as a compiled close does (#247). The case
  reads `closing` while those steps are open, and the engine ends the instance with the last of
  them.

`closed` alone, with no stage, is only ever written here (a reject writes `closed:<stage>`), which
is how a retry after half of a close knows what is left to do. A repair can reopen the case.

`delete_case` removes one rehearsal case everywhere: engine, history, files, database. Every part
is safe to run again, and the database row goes last, so a failure half-way leaves a case that can
be deleted again.

Both hold the case's repair lock (`repair`), so a repair, a close and a delete never overlap. A
step may still finish meanwhile, and its stage with it: a close that would miss that stage's
clean-up is refused (`MOVED`) and changes nothing.
"""

import logging
from collections import Counter
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from zm_api import case_controls, cases, notifications, releases, tasks
from zm_api.context import ClientContext, OwnerCtx, owner_router
from zm_api.drafts import OwnedClient
from zm_api.errors import ApiError, Conflict, Forbidden, NotFound, UnprocessableContent
from zm_api.operaton import Json, OperatonError, variables
from zm_compiler.compile import child_done_message, cleanup_marks

_log = logging.getLogger(__name__)

Kind = Literal["client", "owner"]
CLOSED = "closed"
ENDED = "The case has already ended"
CLEANING = "Its clean-up steps are running: skip them to end the case now"
MOVED = "A stage has just finished: look at what closing does now, and close it again"
ONLY_REHEARSAL = "Only a client in rehearsal can have cases deleted: close or move them instead"
SKIPPED = "Without its clean-up steps"
"""Before the reason in the case's activity, when there were steps to skip."""
CLEANUP = "cleanup-"
"""A stage's clean-up in the main process: `cleanup-<stage>` (`zm_compiler`)."""


class CloseIn(BaseModel):
    model_config = ConfigDict(use_attribute_docstrings=True)

    reason: case_controls.Reason
    """Shown in the case's activity."""
    skip_cleanup: bool = False
    """End the case at once, without the finished stages' clean-up steps."""


class CloseOut(BaseModel):
    code: str
    status: Literal["closed", "closing"]


class ClosePreviewOut(BaseModel):
    model_config = ConfigDict(use_attribute_docstrings=True)

    tasks: list[str]
    """The open steps that go."""
    cleanup: list[str]
    """The stages whose clean-up steps would run first: finished, or with a step done that one of
    them undoes. One that finished more than once says how often (`BD (2 times)`), as its steps run
    for each."""
    cleaning: bool
    """Clean-up steps run already: only skipping them ends the case now."""
    linked: int
    """Open cases this one started: they go on."""


# --- who may -------------------------------------------------------------------------------------


def rules_from(live: Mapping[str, Any] | None, own: Mapping[str, Any], flow: str) -> Any:
    """The workflow whose `controls.close` counts: the live release's, so that a change reaches
    running cases; the case's own when the live one no longer has the flow."""
    return live if live is not None and tasks._flow(live, flow) is not None else own


async def _for(ctx: ClientContext, actor: UUID, kind: Kind, code: str) -> tasks.Case:
    """The case, for someone who may close it. Out of scope is 404 before any 403; a platform
    owner always may."""
    async with ctx.db.connect() as conn:
        case = (await tasks._cases_by_code(conn, [code])).get(code)
        if case is None:
            raise NotFound("No such case")
        if kind == "owner":
            return case
        me = await tasks.person(conn, actor)
        own = (await tasks._workflows(conn, [case.release_version]))[case.release_version]
        live = await releases.active_release(conn)
        initiator = (
            await conn.execute(
                text("select created_by from app.cases where id = :c"), {"c": case.id}
            )
        ).scalar_one()
    if not await cases.visible(ctx, actor, case, me.levels):
        raise NotFound("No such case")
    if not case_controls.may(
        rules_from(live and live.workflow, own, case.flow),
        case.flow,
        "close",
        user_id=actor,
        initiator=initiator,
        memberships=me.levels,
        roles=me.roles,
    ):
        raise Forbidden("You can't close this case")
    return case


# --- the engine's state --------------------------------------------------------------------------


async def locked(conn: AsyncConnection, code: str) -> tasks.Case:
    """The case, read once its repair lock is held (until `conn`'s transaction ends)."""
    case = (await tasks._cases_by_code(conn, [code])).get(code)
    if case is None:
        raise NotFound("No such case")
    await conn.execute(
        text("select pg_advisory_xact_lock(hashtext('zm_repair:' || cast(:c as text)))"),
        {"c": str(case.id)},
    )
    case = (await tasks._cases_by_code(conn, [code])).get(code)
    if case is None:  # deleted while we waited
        raise NotFound("No such case")
    return case


async def _status(ctx: ClientContext, case: tasks.Case) -> str:
    """The engine's own `case_status`, e.g. `closing:legal`."""
    found = await ctx.operaton.history_variables([case.process_instance_id], ["case_status"])
    by = cases._by_instance(found).get(case.process_instance_id, {})
    return str(by.get("case_status") or "open")


def _closing(status: str) -> bool:
    """Its clean-up runs, after a close, a reject (issue 552) or a withdraw."""
    return cases.case_status({"case_status": status}) == "closing"


def _cleaning(tree: Mapping[str, Any]) -> bool:
    return any(
        str(c.get("activityId", "")).startswith(CLEANUP) or _cleaning(c)
        for c in tree.get("childActivityInstances") or []
    )


@asynccontextmanager
async def paused(ctx: ClientContext, case: tasks.Case) -> AsyncIterator[None]:
    """No step of the case finishes from here on: the engine refuses even one it is half-way
    through. For the end of its main instance; after an error the case goes on."""
    engine, main = ctx.operaton, case.process_instance_id
    found = await engine.find_instances({"businessKey": case.code})
    if all(i.get("suspended") for i in found):  # on hold already
        yield
        return
    held = bool(await engine.variable(main, case_controls.ON_HOLD))
    await case_controls.suspend_case(engine, case.code, main, found)
    try:
        yield
    except BaseException:
        try:
            await engine.set_variables(main, {case_controls.ON_HOLD: held})
            found = await engine.find_instances({"businessKey": case.code})
            await case_controls.set_suspended(engine, found, False)
        except ApiError:  # it ended after all, or the engine is down
            _log.exception("couldn't let %s go on", case.code)
        raise


def _with_cleanup(workflow: Mapping[str, Any], flow: str) -> list[dict[str, Any]]:
    found = next((f for f in workflow["flows"] if f["key"] == flow), {"stages": []})
    return [s for s in found["stages"] if s.get("cleanup")]


async def _to_clean(
    ctx: ClientContext, case: tasks.Case, workflow: Mapping[str, Any]
) -> list[dict[str, Any]]:
    """The finished stages of this run that have clean-up steps, in flow order: what a compiled
    close would undo. One that a repair ran again is there once for each time it finished, as the
    engine's own compensation counts it: what each run did is undone. One whose clean-up names the
    steps it undoes (issue 525) is there once, when any of them was done."""
    stages = _with_cleanup(workflow, case.flow)
    if not stages:
        return []
    runs = Counter(
        a.get("activityId")
        for a in await ctx.operaton.history_activities(case.process_instance_id)
        if a.get("endTime") and not a.get("canceled")
    )
    marks = {s["key"]: cleanup_marks(s) for s in stages}
    names = sorted({m for found in marks.values() for m in found})
    held = await ctx.operaton.history_variables([case.process_instance_id], names)
    done = {v.get("name") for v in held if v.get("value") == "true"}
    times = {k: any(m in done for m in found) for k, found in marks.items() if found}
    return [s for s in stages for _ in range(times.get(s["key"], runs[f"call_{s['key']}"]))]


# --- close ---------------------------------------------------------------------------------------


async def preview(ctx: ClientContext, actor: UUID, kind: Kind, code: str) -> ClosePreviewOut:
    """What closing the case would do; changes nothing."""
    case = await _for(ctx, actor, kind, code)
    async with ctx.db.connect() as conn:
        workflow = (await tasks._workflows(conn, [case.release_version]))[case.release_version]
        linked = (
            await conn.execute(
                text(
                    "select count(*) from app.case_links where parent_case_id = :c"
                    " and result is null"
                ),
                {"c": case.id},
            )
        ).scalar_one()
    try:
        tree = await ctx.operaton.activity_instances(case.process_instance_id)
    except NotFound:
        raise Conflict(ENDED) from None
    cleaning = _cleaning(tree) or _closing(await _status(ctx, case))
    found = await ctx.operaton.all_tasks({"processInstanceBusinessKey": case.code})
    clean = Counter(s["name"] for s in ([] if cleaning else await _to_clean(ctx, case, workflow)))
    return ClosePreviewOut(
        tasks=[t["name"] for t in found],
        cleanup=[name if n == 1 else f"{name} ({n} times)" for name, n in clean.items()],
        cleaning=cleaning,
        linked=linked,
    )


async def close(ctx: ClientContext, actor: UUID, kind: Kind, code: str, body: CloseIn) -> CloseOut:
    """Close the case for someone who may: 404/403 as `_for`, 409 once it has ended or while it is
    archived."""
    tasks.refuse_archived(await _for(ctx, actor, kind, code))
    return await end_case(
        ctx, code, body.reason, by=actor, by_kind=kind, skip_cleanup=body.skip_cleanup
    )


async def end_case(
    ctx: ClientContext,
    code: str,
    reason: str,
    *,
    by: UUID | None,
    by_kind: Kind,
    skip_cleanup: bool = False,
    archived: bool = False,
) -> CloseOut:
    """Close the case, without a permission check; an archived one only with `archived` (a flow the
    draft drops takes its archived cases too). The record is written in the same transaction
    before the engine is told, so it stays only if the engine did it; a commit lost after that is
    put right by closing again."""
    async with ctx.db.begin() as conn:
        case = await locked(conn, code)
        if not archived:  # again: it may have been archived while this waited for the lock
            tasks.refuse_archived(case)
        status = await _status(ctx, case)
        try:
            tree: Json | None = await ctx.operaton.activity_instances(case.process_instance_id)
        except NotFound:
            tree = None
        cleaning = tree is not None and (_cleaning(tree) or _closing(status))
        # an earlier close reached the engine and its record was lost
        lost = status == CLOSED and not await _recorded(conn, case)
        if tree is None and not lost:
            raise Conflict(ENDED)
        if cleaning and not skip_cleanup and not lost:
            raise Conflict(CLEANING)
        clean: list[dict[str, Any]] = []
        workflow = (await tasks._workflows(conn, [case.release_version]))[case.release_version]
        if tree is not None and not cleaning:
            clean = await _to_clean(ctx, case, workflow)
        if skip_cleanup and (clean or cleaning):  # steps that may undo a payment didn't run
            reason, clean = f"{SKIPPED}: {reason}", []
        await _record(conn, case, reason, by, by_kind)
        await _pause_over(conn, case)
        if tree is None or (cleaning and not skip_cleanup):
            return CloseOut(code=code, status="closing" if cleaning else "closed")
        if clean:
            if case.archived_at is not None:  # there is work on it again: back on people's lists
                await _unarchive(conn, case, by, by_kind)
            keys = [s["key"] for s in clean]
            # a step one of these undoes may be done meanwhile: each opens only what there is
            keys += [
                s["key"]
                for s in _with_cleanup(workflow, case.flow)
                if cleanup_marks(s) and s["key"] not in keys
            ]
            await _clean_up(ctx, case, keys, tree)
        elif skip_cleanup or not _with_cleanup(workflow, case.flow):
            await _stop(ctx, case, status)
        else:
            async with paused(ctx, case):
                if await _to_clean(ctx, case, workflow):
                    raise Conflict(MOVED)
                await _stop(ctx, case, status)
    return CloseOut(code=code, status="closing" if clean else "closed")


async def _pause_over(conn: AsyncConnection, case: tasks.Case) -> None:
    """A case archived while it ran was paused until now, or its pause would never end."""
    await conn.execute(
        text(
            "with over as (update app.cases set archive_state = null where id = :c"
            " and archived_at is not null and archive_state is not null returning id, archived_at)"
            " insert into app.case_pauses (case_id, started_at, ended_at)"
            " select id, archived_at, greatest(now(), archived_at) from over"
        ),
        {"c": case.id},
    )


async def _unarchive(
    conn: AsyncConnection, case: tasks.Case, by: UUID | None, by_kind: Kind
) -> None:
    """An archived case (issue 555) an owner closes, whose clean-up steps have to be done."""
    await conn.execute(
        text("update app.cases set archived_at = null, junked_at = null where id = :c"),
        {"c": case.id},
    )
    await conn.execute(  # and a deletion somebody asked for (issue 556) lapses
        text("delete from app.case_deletions where case_id = :c"), {"c": case.id}
    )
    await record_control(conn, case.id, "restore", "Its clean-up has to be done", by, by_kind)


async def _recorded(conn: AsyncConnection, case: tasks.Case) -> bool:
    """A close was recorded since the case last reopened."""
    return (
        await conn.execute(
            text(
                "select exists (select 1 from app.case_controls where case_id = :c"
                " and action = 'close' and at > coalesce((select max(at) from app.case_repairs"
                " where case_id = :c and action = 'reopen'), '-infinity'))"
            ),
            {"c": case.id},
        )
    ).scalar_one()


async def _record(
    conn: AsyncConnection, case: tasks.Case, reason: str, by: UUID | None, by_kind: Kind
) -> None:
    """Who closed it and why; people hear of it as of a withdrawn case, and nobody is asked for
    its missing details (#424) any more."""
    await record_control(conn, case.id, "close", reason, by, by_kind)
    person = by if by_kind == "client" else None
    await conn.execute(
        text(
            "update app.missing_details set status = 'waived', reason = 'The case was closed',"
            " done_at = now(), done_by = :u where case_id = :c and status = 'open'"
        ),
        {"c": case.id, "u": person},
    )
    await conn.execute(  # nor for an approval it missed (issue 844); a reopened case is read again
        text(
            "update app.missing_approvals set checked_at = '-infinity'"
            " where case_id = :c and closed_at is null"
        ),
        {"c": case.id},
    )
    for kind in ("case_withdrawn", "case_closed"):  # issue 516: a rule may name either
        await notifications.emit(
            conn,
            kind,
            case.id,
            # the worker's key for an instance that ended from outside: one event, whoever is first
            f"{kind}:{case.id}:{case.process_instance_id}",
            actor=person,
            payload={"reason": reason, "closed": True},
        )


async def record_control(
    conn: AsyncConnection,
    case_id: UUID,
    action: Literal["close", "change_flow", "archive", "restore", "junk", "unjunk"],
    reason: str | None,
    by: UUID | None,
    by_kind: Kind,
) -> None:
    await conn.execute(
        text(
            "insert into app.case_controls (case_id, action, reason, by_user, by_kind)"
            " values (:c, :a, :r, :u, :k)"
        ),
        {"c": case_id, "a": action, "r": reason, "u": by, "k": by_kind},
    )


ENDING = {"case_status": CLOSED, "stage": "Closed", case_controls.ON_HOLD: False}


async def _stop(ctx: ClientContext, case: tasks.Case, status: str) -> None:
    """The main instance deleted, with its stages. The status is set first (the history keeps it),
    and put back if the instance then stays."""
    main = case.process_instance_id
    held = bool(await ctx.operaton.variable(main, case_controls.ON_HOLD))
    await ctx.operaton.set_variables(main, ENDING)
    try:
        await ctx.operaton.delete_process_instance(main)
    except NotFound:
        pass  # it ended by itself meanwhile
    except BaseException:
        try:
            was = {"case_status": status, case_controls.ON_HOLD: held}
            await ctx.operaton.set_variables(main, was)
        except ApiError:  # gone after all, or the engine is down: closing again finishes it
            _log.exception("couldn't put the status of %s back", case.code)
        raise


async def _clean_up(
    ctx: ClientContext, case: tasks.Case, stages: list[str], tree: Mapping[str, Any]
) -> None:
    """One modification: the finished stages' clean-up starts, all that runs is cancelled. Starts
    come first, as in a repair (#261): cancelling the last activity first would end the instance.
    `tree`: what ran before the finished stages were read. If a stage has finished since, the engine
    no longer finds it and refuses the whole."""
    main = case.process_instance_id
    instances = await ctx.operaton.find_instances({"businessKey": case.code})
    held = [i for i in instances if i.get("suspended")]
    await case_controls.set_suspended(ctx.operaton, held, False)  # a held instance takes no change
    try:
        starts: list[Json] = [
            {
                "type": "startBeforeActivity",
                "activityId": f"{CLEANUP}{k}",
                "variables": variables(ENDING),
            }
            for k in stages
        ]
        cancels = [{"type": "cancel", key: i} for key, i in _running(tree)]
        await ctx.operaton.modify(main, [*starts, *cancels], "Closed, with clean-up")
    except BaseException as e:
        await case_controls.set_suspended(
            ctx.operaton, [{**i, "suspended": False} for i in held], True
        )
        if isinstance(e, OperatonError):
            if await _moved(ctx, main, tree):
                raise Conflict(MOVED) from e
            raise UnprocessableContent(
                f"The process engine refused: {e.upstream_message or e.upstream_type}"
            ) from e
        raise


def _running(tree: Mapping[str, Any]) -> list[tuple[str, str]]:
    """What runs in the main instance, as a modification names it."""
    return [
        (key, child["id"])
        for kind, key in (
            ("childActivityInstances", "activityInstanceId"),
            ("childTransitionInstances", "transitionInstanceId"),
        )
        for child in tree.get(kind) or []
    ]


async def _moved(ctx: ClientContext, main: str, tree: Mapping[str, Any]) -> bool:
    try:
        now = await ctx.operaton.activity_instances(main)
    except NotFound:
        return True
    except ApiError:
        return False
    return set(_running(now)) != set(_running(tree))


# --- delete --------------------------------------------------------------------------------------


async def delete_case(ctx: ClientContext, code: str) -> None:
    """The case gone everywhere, in rehearsal only: a live client's cases are never deleted here.
    404 for one already gone."""
    if ctx.client.stage != "rehearsal":
        raise Conflict(ONLY_REHEARSAL)
    async with ctx.db.begin() as conn:
        case = await locked(conn, code)
        await _tell_parents(ctx, conn, case)
        files = await conn.execute(
            text("select key from app.files where case_id = :c"), {"c": case.id}
        )
        keys = list(files.scalars())
        await _forget_timers(conn, code)  # reads the history the next line removes
        await erase_instances(ctx, code)
        await erase_files(ctx, code, keys)
        await conn.execute(text("delete from app.cases where id = :c"), {"c": case.id})
    _log.info("case deleted", extra={"client": ctx.client.slug, "case": code})


async def _tell_parents(ctx: ClientContext, conn: AsyncConnection, case: tasks.Case) -> None:
    """A stage that waits for this case goes on, as when it was withdrawn. One that isn't waiting
    yet is told later, by the worker: the link outlives the case (0058)."""
    waiting = await conn.execute(
        text(
            "select id, step, parent_instance_id, result from app.case_links"
            " where child_case_id = :c and wait and notified_at is null"
        ),
        {"c": case.id},
    )
    for r in waiting.all():
        told = {f"{r.step}_result": r.result or "withdrawn"}
        sent = await ctx.operaton.correlate(child_done_message(r.step), r.parent_instance_id, told)
        await conn.execute(
            text(
                "update app.case_links set result = coalesce(result, 'withdrawn'),"
                " notified_at = case when :sent then now() end where id = :i"
            ),
            {"sent": bool(sent), "i": r.id},
        )


async def erase_files(ctx: ClientContext, code: str, keys: list[str]) -> None:
    """The case's files: those it has rows for (a start form's lie elsewhere) and its folder."""
    if ctx.storage is None:  # a client without a bucket
        return
    listed = [key for key, _ in await ctx.storage.list_objects(f"cases/{code}/")]
    if gone := sorted({*keys, *listed}):
        await ctx.storage.delete_many(gone)


async def _forget_timers(conn: AsyncConnection, code: str) -> None:
    """The reminder records of its steps and timers (0022, 0034), which name engine tasks and
    jobs, not the case."""
    of_case = "join operaton.act_hi_procinst p on p.id_ = {} where p.business_key_ = :code"
    tasks_ = f"select t.id_ from operaton.act_hi_taskinst t {of_case.format('t.proc_inst_id_')}"
    jobs = (
        "select j.job_id_ from operaton.act_hi_job_log j"
        f" {of_case.format('j.process_instance_id_')}"
    )
    for table, column in (
        ("sla_notices", "operaton_task_id"),
        ("sla_adjusted", "operaton_id"),
        ("task_group_moves", "task_id"),
    ):
        await conn.execute(
            text(f"delete from app.{table} where {column} in ({tasks_} union {jobs})"),
            {"code": code},
        )


async def erase_instances(ctx: ClientContext, code: str) -> None:
    """Every process instance of the case (its stages carry its code) and their history. Roots
    first: deleting a called instance alone would make its caller go on."""
    engine = ctx.operaton
    for i in await engine.find_instances({"businessKey": code, "rootProcessInstances": True}):
        try:
            await engine.delete_process_instance(i["id"])
        except NotFound:
            pass  # ended meanwhile
    seen: set[str] = set()
    while found := [i for i in await engine.history_instances(code) if i["id"] not in seen]:
        # deleting an instance's history leaves its rule tables' results
        # (HistoricProcessInstanceManager.java:85-104 at v2.2.2)
        ids = [d["id"] for i in found for d in await engine.decision_history(i["id"])]
        if ids:
            await engine.delete_async(
                "history/decision-instance", {"historicDecisionInstanceIds": ids}
            )
        for i in found:
            seen.add(i["id"])
            try:
                await engine.delete_history_instance(i["id"])
            except NotFound:
                pass


# --- API: the console's (the client app's are in `cases_routes`) ----------------------------------

routes = owner_router()
CLOSE = "/clients/{client_id}/cases/{code}/close"


@routes.get(CLOSE + "/preview")
async def get_close_preview(
    client_id: UUID, code: str, ctx: OwnedClient, owner: OwnerCtx
) -> ClosePreviewOut:
    """What closing the case would do; changes nothing."""
    return await preview(ctx, owner.owner_id, "owner", code)


@routes.post(CLOSE)
async def post_close(
    client_id: UUID, code: str, body: CloseIn, ctx: OwnedClient, owner: OwnerCtx
) -> CloseOut:
    """Close one of the client's cases as a platform owner: always allowed, on any flow and
    release, with a reason."""
    return await close(ctx, owner.owner_id, "owner", code, body)
