"""Junk, and deleting a case for good (issue 556).

An archived case can be moved to Junk (`app.cases.junked_at`; it stays archived, so it is in no
list) and taken out again. From Junk alone it can be deleted for good, with all its data.

Who may is the live release's `controls.junk` (unset: client admins) and `controls.delete` (unset:
nobody, client admins included). `may_delete` never reads the archive's client-admin default, and a
role counts for its own holders only, not for whoever covers for them.

A deletion is one row of `app.case_deletions`: `asked` until someone else the flow names agrees,
then `deleting`, then `done`, the one line that stays. Nothing is deleted without that second
person. `_begin` stores `deleting_at` before anything is removed: from there the case is gone for
everybody (`tasks._cases_by_code`), a trigger skips every write to it (0058), and only `carry_on`
(the worker's) works on it, again and again until all is gone. Each part can be repeated; what the
next one needs to find its share goes last: the engine (whose instance ids are written down first),
the files, and at last the case's row, whose going takes every table with it, frees its unique
values, and leaves the line.
"""

import asyncio
import json
import logging
from collections import Counter
from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Any, Literal
from uuid import UUID

from fastapi import Response
from pydantic import AwareDatetime, BaseModel, ConfigDict
from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncConnection

from zm_api import (
    archives,
    case_controls,
    cases,
    endings,
    imports,
    releases,
    sheets,
    start_rules,
    tasks,
    uniques,
)
from zm_api.context import ClientContext, ClientCtx, UserId, client_router
from zm_api.errors import ApiError, Conflict, Forbidden, NotFound, UnprocessableContent

_log = logging.getLogger(__name__)

NOT_IN_JUNK = "The case isn't in Junk"
CANT_DELETE = "You can't delete this case"
SELF_GRANT = "You can't give yourself the right to delete cases for good: ask another client admin"
UPLOADS = timedelta(hours=2, minutes=5)
"""A signed upload URL works that long (hosted Storage): a file may still land until then."""


# --- who may (pure) ------------------------------------------------------------------------------


def may_delete(workflow: Mapping[str, Any], flow: str, who: archives.Actor) -> bool:
    """Whether the flow's `controls.delete` names the person. No setting: nobody. A level is that
    level alone unless `or_above`, which other controls don't ask: whoever publishes reads exactly
    who is named."""
    named = archives.control(workflow, flow, "delete").get("who") or []
    return start_rules.admits(
        [
            e
            for e in named
            if "role" in e or e.get("or_above") or who.levels.get(e["department"]) == e["level"]
        ],
        user_id=who.id,
        initiator=None,
        memberships=who.levels,
        roles=who.held,
    )


async def rights(conn: AsyncConnection, user_id: UUID) -> frozenset[tuple[str, str]]:
    """The rules that let the person delete cases for good, active or not yet, each with its flow:
    the live release's, and of a dropped flow each its cases are still under (`every_rule`), which
    may name different people."""
    levels = await conn.execute(
        text("select department, level from app.memberships where user_id = :u"), {"u": user_id}
    )
    held = await conn.execute(
        text("select role from app.role_holders where user_id = :u"), {"u": user_id}
    )
    roles = frozenset(held.scalars())
    who = archives.Actor(user_id, False, {r.department: r.level for r in levels}, roles, roles)
    live = await releases.active_release(conn)
    if live is None:
        return frozenset()
    return frozenset(
        (flow, json.dumps(archives.control(rules, flow, "delete"), sort_keys=True))
        for flow, rules in await archives.every_rule(conn, live.workflow)
        if may_delete(rules, flow, who)
    )


async def granted(
    ctx: ClientContext,
    conn: AsyncConnection,
    user_id: UUID,
    by: UUID,
    before: frozenset[tuple[str, str]] = frozenset(),
) -> None:
    """A client admin changed what someone is: nobody gives themselves the right to delete for
    good, and who gave it to whom is logged."""
    if not (gained := await rights(conn, user_id) - before):
        return
    if user_id == by:
        raise Forbidden(SELF_GRANT)
    _log.warning(
        "junk: a client admin gave someone the right to delete cases for good",
        extra={
            "client": ctx.client.slug,
            "by": str(by),
            "to": str(user_id),
            "flows": sorted({flow for flow, _ in gained}),
        },
    )


# --- Junk ----------------------------------------------------------------------------------------


class JunkIn(BaseModel):
    model_config = ConfigDict(use_attribute_docstrings=True)

    reason: case_controls.Reason
    """Shown in Junk and in the case's activity."""


class TakeOutIn(BaseModel):
    reason: case_controls.Reason | None = None


class JunkOut(BaseModel):
    code: str
    junked: bool


async def _in(ctx: ClientContext, user_id: UUID, code: str) -> tuple[tasks.Case, archives.Actor]:
    case, me = await archives.in_scope(ctx, user_id, code)
    async with ctx.db.connect() as conn:
        return case, await archives.actor(conn, user_id, me)


async def move(ctx: ClientContext, user_id: UUID, code: str, body: JunkIn) -> JunkOut:
    """Move an archived case to Junk: 404/403 as the archive, 409 for one that isn't archived."""
    await archives._for(ctx, user_id, "junk", code)
    async with ctx.db.begin() as conn:
        case = await endings.locked(conn, code)
        if case.archived_at is None:
            raise Conflict("Only an archived case can be moved to Junk: archive it first")
        if case.junked_at is not None:
            raise Conflict("The case is in Junk already")
        await archives.allowed(conn, user_id, "junk", case)
        await conn.execute(
            text("update app.cases set junked_at = now() where id = :c"), {"c": case.id}
        )
        await endings.record_control(conn, case.id, "junk", body.reason, user_id, "client")
    return JunkOut(code=code, junked=True)


async def take_out(ctx: ClientContext, user_id: UUID, code: str, body: TakeOutIn) -> JunkOut:
    """Back to the Archive, by whoever may move it to Junk; a deletion someone asked for lapses."""
    await archives._for(ctx, user_id, "junk", code)
    async with ctx.db.begin() as conn:
        case = await endings.locked(conn, code)
        if case.junked_at is None:
            raise Conflict(NOT_IN_JUNK)
        await archives.allowed(conn, user_id, "junk", case)
        await conn.execute(
            text("update app.cases set junked_at = null where id = :c"), {"c": case.id}
        )
        await conn.execute(
            text("delete from app.case_deletions where case_id = :c"), {"c": case.id}
        )
        await endings.record_control(conn, case.id, "unjunk", body.reason, user_id, "client")
    return JunkOut(code=code, junked=False)


# --- ask, agree, begin ---------------------------------------------------------------------------


class LinkedOut(BaseModel):
    model_config = ConfigDict(use_attribute_docstrings=True)

    code: str | None
    """Null: a case the user can't see."""
    waiting: bool
    """The parent waits for this case: it goes on, as when this one was withdrawn."""


class DeletePreview(BaseModel):
    model_config = ConfigDict(use_attribute_docstrings=True)

    steps: int
    """Steps done, the start form included."""
    files: int
    """Every version."""
    comments: int
    parent: LinkedOut | None
    """The case whose step opened this one."""
    children: list[str]
    """The cases its own steps opened: they are not deleted."""
    hidden_children: int
    """More of them, that the user can't see."""


class DeleteIn(BaseModel):
    model_config = ConfigDict(use_attribute_docstrings=True)

    reason: case_controls.Reason
    """Stays in the log for good: nothing personal."""
    code: str
    """The case's code, typed by the person."""


class AgreeIn(BaseModel):
    code: str


class DeleteOut(BaseModel):
    code: str
    state: Literal["asked", "deleting"]


async def _may(ctx: ClientContext, user_id: UUID, code: str) -> tasks.Case:
    """The case, for someone its flow's `controls.delete` names: 404 before 403."""
    case, who = await _in(ctx, user_id, code)
    async with ctx.db.connect() as conn:
        rules = await archives._rules(conn, case)
    if not may_delete(rules, case.flow, who):
        raise Forbidden(CANT_DELETE)
    return case


async def preview(ctx: ClientContext, user_id: UUID, code: str) -> DeletePreview:
    """What deleting the case would remove; changes nothing."""
    case = await _may(ctx, user_id, code)
    if case.junked_at is None:
        raise Conflict(NOT_IN_JUNK)
    async with ctx.db.connect() as conn:
        n = (
            await conn.execute(
                text(
                    "select (select count(*) from app.submissions where case_id = :c"
                    " and status = 'committed') as steps,"
                    " (select count(*) from app.files where case_id = :c) as files,"
                    " (select count(*) from app.comments where case_id = :c) as comments"
                ),
                {"c": case.id},
            )
        ).one()
        links = (
            await conn.execute(
                text(
                    "select l.parent_case_id = :c as own, x.code,"
                    " l.wait and l.notified_at is null as waiting from app.case_links l"
                    " join app.cases x on x.id = case when l.parent_case_id = :c"
                    " then l.child_case_id else l.parent_case_id end"
                    " where :c in (l.parent_case_id, l.child_case_id) order by l.id"
                ),
                {"c": case.id},
            )
        ).all()
        me = await tasks.person(conn, user_id)
        found = await tasks._cases_by_code(conn, [r.code for r in links])
    # ponytail: a restricted scope is asked once a linked case; one `cases.viewer` if they get many
    seen = {k for k, c in found.items() if await cases.visible(ctx, user_id, c, me.levels)}
    above = next((r for r in links if not r.own), None)
    return DeletePreview(
        steps=n.steps,
        files=n.files,
        comments=n.comments,
        parent=above
        and LinkedOut(code=above.code if above.code in seen else None, waiting=above.waiting),
        children=[r.code for r in links if r.own and r.code in seen],
        hidden_children=sum(r.own and r.code not in seen for r in links),
    )


def _typed(typed: str, code: str) -> None:
    if typed.strip() != code:
        raise UnprocessableContent(f"Type the code {code} to delete the case")


async def delete(ctx: ClientContext, user_id: UUID, code: str, body: DeleteIn) -> DeleteOut:
    """Ask to delete a case in Junk for good; nothing goes before someone else agrees."""
    await _may(ctx, user_id, code)
    _typed(body.code, code)
    async with ctx.db.begin() as conn:
        case = await _junked(conn, code)
        if not await _named(conn, case, user_id):  # taken away meanwhile
            raise Forbidden(CANT_DELETE)
        asked = await _asked(conn, case)
        # someone else's request stands while they may still ask; without them it would block
        if asked and asked != user_id and await _named(conn, case, asked):
            raise Conflict("Someone has asked to delete this case: agree to it instead")
        await conn.execute(
            text(
                "insert into app.case_deletions (case_id, code, flow_key, reason, by_user)"
                " values (:c, :code, :f, :r, :u) on conflict (case_id) do update"
                " set reason = excluded.reason, by_user = excluded.by_user, at = now()"
            ),
            {"c": case.id, "code": code, "f": case.flow, "r": body.reason, "u": user_id},
        )
    return DeleteOut(code=code, state="asked")


async def agree(ctx: ClientContext, user_id: UUID, code: str, body: AgreeIn) -> DeleteOut:
    """The second person: someone else the flow names, while the one who asked still may."""
    case = await _may(ctx, user_id, code)
    _typed(body.code, code)
    result = await _result(ctx, case)
    async with ctx.db.begin() as conn:
        case = await _junked(conn, code)
        if not await _named(conn, case, user_id):
            raise Forbidden(CANT_DELETE)
        asked = await _asked(conn, case)
        if asked is None:
            raise Conflict("Nobody has asked to delete this case")
        if asked == user_id:
            raise Forbidden("Someone else has to agree: you asked for it")
        if not await _named(conn, case, asked):
            raise Conflict("Whoever asked may not delete it any more: ask for it yourself")
        await _begin(conn, case, user_id, result)
    return DeleteOut(code=code, state="deleting")


async def _junked(conn: AsyncConnection, code: str) -> tasks.Case:
    """The case, locked, and nobody's right to delete it taken away until this is over."""
    case = await endings.locked(conn, code)
    if case.junked_at is None:
        raise Conflict(NOT_IN_JUNK)
    await uniques._rules_lock(conn)  # before the requests' lock, as a publish takes them
    await _hold_requests(conn)
    return case


async def _hold_requests(conn: AsyncConnection) -> None:
    """Requests, and the rights they stand on, one at a time per client; always the last lock."""
    await conn.execute(text("select pg_advisory_xact_lock(hashtext('zm_junk_requests'))"))


async def _asked(conn: AsyncConnection, case: tasks.Case) -> UUID | None:
    """Who asked to delete the case, if anyone."""
    found = await conn.execute(
        text("select by_user from app.case_deletions where case_id = :c"), {"c": case.id}
    )
    return found.scalar_one_or_none()


async def _named(conn: AsyncConnection, case: tasks.Case, user_id: UUID) -> bool:
    """Whether the person may delete the case, by the rules as they are now."""
    try:
        who = await archives.actor(conn, user_id)
    except ApiError:  # deactivated
        return False
    return may_delete(await archives._rules(conn, case), case.flow, who)


async def lapse(conn: AsyncConnection, user_id: UUID | None = None) -> None:
    """Forget the requests (the person's, or all) of whoever may not delete the case any more. Last
    in every transaction that can take the right away, so having it back revives none of them."""
    await _hold_requests(conn)
    asked = await conn.execute(
        text(
            "select code, by_user from app.case_deletions where state = 'asked'"
            " and (cast(:u as uuid) is null or by_user = :u)"
        ),
        {"u": user_id},
    )
    by_code = {r.code: r.by_user for r in asked}
    if not by_code:
        return
    for code, case in (await tasks._cases_by_code(conn, list(by_code))).items():
        if not await _named(conn, case, by_code[code]):
            await conn.execute(
                text("delete from app.case_deletions where case_id = :c and state = 'asked'"),
                {"c": case.id},
            )


async def _result(ctx: ClientContext, case: tasks.Case) -> str:
    """How the case ended, for a stage of another case that hasn't been told. Read before any lock
    is taken: every change of a person waits for `_hold_requests`, so it is never held while the
    engine answers. An archived case doesn't end meanwhile, except by an owner's close."""
    async with ctx.db.connect() as conn:
        link = await conn.execute(
            text(
                "select 1 from app.case_links where child_case_id = :c and result is null limit 1"
            ),
            {"c": case.id},
        )
        if link.first() is None:
            return "withdrawn"
    status = await endings._status(ctx, case)
    if status.startswith(("closed:", "rejected:")):
        return "rejected"
    return "completed" if status == "completed" else "withdrawn"


async def _begin(conn: AsyncConnection, case: tasks.Case, agreed_by: UUID, result: str) -> None:
    """The point of no return, in the caller's transaction: how the case ended (`_result`) for a
    stage that waits for it, the counts reports keep, its unique values, and last the mark that
    shuts the case."""
    await conn.execute(
        text("update app.case_links set result = :r where child_case_id = :c and result is null"),
        {"r": result, "c": case.id},
    )
    await conn.execute(
        text(
            # midnight is on a quarter of an hour (UTC) in every time zone
            "insert into app.deleted_counts (flow_key, stage, at, n)"
            " select :f, stage, date_bin('15 minutes', min(ended_at), 'epoch'), 1"
            " from app.wh_v2_stages('-infinity')"
            " where case_id = :c and end_state = 'completed' and ended_at is not null"
            " group by stage on conflict (flow_key, stage, at)"
            " do update set n = app.deleted_counts.n + 1"
        ),
        {"f": case.flow, "c": case.id},
    )
    await conn.execute(
        text(
            "update app.case_deletions set state = 'deleting', agreed_by = :a, at = now()"
            " where case_id = :c"
        ),
        {"a": agreed_by, "c": case.id},
    )
    await uniques.keep_counted(conn, case.id)
    await conn.execute(
        text("update app.cases set deleting_at = now() where id = :c"), {"c": case.id}
    )


# --- the worker's part ---------------------------------------------------------------------------


class NotYet(Exception):
    """Something has to finish first: tried again at the next pass."""


async def carry_on(ctx: ClientContext) -> Counter[str]:
    """Go on with every deletion that has begun. One that can't goes on at the next pass, and
    doesn't hold up the others; never raises, so neither does it stop the worker's pass."""
    out: Counter[str] = Counter()
    try:
        async with ctx.db.connect() as conn:
            begun = (
                await conn.execute(
                    text(
                        "select c.id, c.code from app.case_deletions d join app.cases c"
                        " on c.id = d.case_id where d.state = 'deleting' order by d.at"
                    )
                )
            ).all()
    except Exception:
        _log.exception("junk: couldn't read the deletions")
        return Counter(delete_failed=1)
    for row in begun:
        try:
            await _delete(ctx, row.id, row.code)
            out["deleted"] += 1
        except Exception as e:
            out["delete_waits" if isinstance(e, NotYet) else "delete_failed"] += 1
            if not isinstance(e, NotYet):
                _log.exception("junk: a deletion stopped; it goes on at the next pass")
            await _note(ctx, row.id, str(e) if isinstance(e, NotYet) else type(e).__name__)
    return out


async def _note(ctx: ClientContext, case_id: UUID, error: str) -> None:
    try:
        async with ctx.db.begin() as conn:
            await conn.execute(
                text(
                    "update app.case_deletions set error = :e"
                    " where case_id = :c and state = 'deleting'"
                ),
                {"e": error[:200], "c": case_id},
            )
    except Exception:
        _log.exception("junk: couldn't note why a deletion stopped")


async def _delete(ctx: ClientContext, case_id: UUID, code: str) -> None:
    await _erase_engine(ctx, case_id, code)
    await _erase_files(ctx, case_id, code)
    async with ctx.db.begin() as conn:
        await _erase_rows(conn, case_id, code)


_INSTANCES = (
    # what calls what is in the history alone, so one called without the case's code is found too
    "select id_ from operaton.act_hi_procinst where business_key_ = :code"
    " or root_proc_inst_id_ in (select process_instance_id from app.cases where id = :c"
    " union select instance_id from app.case_instances where case_id = :c)"
)


async def _erase_engine(ctx: ClientContext, case_id: UUID, code: str) -> None:
    """Everything the case has in the engine. Its instance ids are written down before the first
    goes: rule results and the operation log are found by them alone."""
    engine = ctx.operaton
    async with ctx.db.begin() as conn:
        moving = await conn.execute(
            text(
                "select 1 from app.case_migrations where status = 'running' and :c = any(case_ids)"
            ),
            {"c": case_id},
        )
        if moving.first() is not None:
            raise NotYet("The case is being moved to another release")
        found = list((await conn.execute(text(_INSTANCES), {"c": case_id, "code": code})).scalars())
        ids = list(
            (
                await conn.execute(
                    text(
                        "update app.case_deletions set instances = (select array_agg(distinct i)"
                        " from unnest(coalesce(instances, '{}') || cast(:i as text[])) i)"
                        " where case_id = :c returning coalesce(instances, '{}')"
                    ),
                    {"i": found, "c": case_id},
                )
            ).scalar_one()
        )
    for i in await engine.find_instances({"businessKey": code, "rootProcessInstances": True}):
        try:  # roots first: deleting a called instance alone would make its caller go on
            await engine.delete_process_instance(i["id"])
        except NotFound:
            pass
    async with ctx.db.begin() as conn:
        await endings._forget_timers(conn, code)  # reads the history that goes next
    for i in ids:
        for operation in await engine.annotated_operations(i):
            # a repair's note: the entries themselves outlive the case (REST can't delete them),
            # but name neither it nor its values, only engine ids, people and times
            await engine.clear_annotation(operation)
    await _erase_decisions(ctx, ids)
    for i in found:
        try:
            await engine.delete_history_instance(i)
        except NotFound:
            pass
    async with ctx.db.connect() as conn:
        left = await conn.execute(
            text(
                f"select ({_INSTANCES} limit 1) is not null or exists"
                " (select 1 from operaton.act_hi_procinst where id_ = any(:i))"
                " or exists (select 1 from operaton.act_hi_decinst where proc_inst_id_ = any(:i))"
            ),
            {"c": case_id, "code": code, "i": ids},
        )
        if left.scalar_one():
            raise NotYet("The engine still has some of it")


async def _erase_decisions(ctx: ClientContext, ids: list[str]) -> None:
    """Its rule tables' results, which an instance's history leaves behind: a batch of the
    engine's, waited for."""
    left = text("select id_ from operaton.act_hi_decinst where proc_inst_id_ = any(:i)")
    for attempt in range(20):
        async with ctx.db.connect() as conn:
            found = list((await conn.execute(left, {"i": ids})).scalars())
        if not found:
            return
        if attempt == 0:
            await ctx.operaton.delete_async(
                "history/decision-instance", {"historicDecisionInstanceIds": found}
            )
        await asyncio.sleep(0.5)
    raise NotYet("The engine is still deleting its rule results")


async def _erase_files(ctx: ClientContext, case_id: UUID, code: str) -> None:
    async with ctx.db.connect() as conn:
        rows = (
            await conn.execute(
                text(
                    "select key, status = 'pending'"
                    " and created_at > now() - cast(:u as interval) as landing"
                    " from app.files where case_id = :c"
                ),
                {"c": case_id, "u": UPLOADS},
            )
        ).all()
    if rows and ctx.storage is None:
        raise RuntimeError("the case has files, but the client has no storage")
    await endings.erase_files(ctx, code, [r.key for r in rows])
    if any(r.landing for r in rows):
        raise NotYet("An upload begun before may still arrive")
    if ctx.storage is not None and await ctx.storage.list_objects(f"cases/{code}/"):
        raise NotYet("The storage still has some of its files")


async def _erase_rows(conn: AsyncConnection, case_id: UUID, code: str) -> None:
    """The last part, all or nothing: what other rows say of the case, the case with every row
    that names it, and the one line that stays."""
    await uniques._rules_lock(conn)  # its values go too: not while a publish makes them again
    begun = await conn.execute(
        text(
            "select id from app.case_deletions where case_id = :c and state = 'deleting' for update"
        ),
        {"c": case_id},
    )
    line = begun.scalar_one_or_none()
    if line is None:  # another worker finished it
        return
    await _forget_picks(conn, code)
    await _forget_sheets(conn, case_id)
    for statement in (
        # an owner's move of cases: why this one was left out
        "update app.case_migrations set skipped = skipped - :code, rechecks = rechecks - :code"
        " where skipped ? :code or rechecks ? :code",
        "update app.release_changes set codes = array_remove(codes, :code), sites = sites - :code"
        " where :code = any(codes) or sites ? :code",
        # events that named the case but were matched to none, by its code or inside
        "delete from app.events_inbox where case_code = :code"
        " or (case_id is null and jsonb_path_exists(payload, '$.** ? (@ == $code)',"
        " jsonb_build_object('code', cast(:code as text))))",
        "delete from app.notifications where case_id = :c",
    ):
        await conn.execute(text(statement), {"code": code, "c": case_id})
    await conn.execute(
        text(
            "update app.case_deletions set state = 'done', case_id = null, instances = null,"
            " error = null, at = now() where id = :i"
        ),
        {"i": line},
    )
    await conn.execute(text("delete from app.cases where id = :c"), {"c": case_id})


PICKS = {
    "case_values": ("value",),
    "submissions": ("values",),
    "value_corrections": ("old", "new"),
    "overwrite_reviews": ("had", "value"),
    "task_delegations": ("values",),
    "step_drafts": ("values",),
}
"""Where another case keeps a picked case: its code, and a label with one of its values."""
KEYS = {"step_drafts": "operaton_task_id"}
"""The primary key of each of those tables that isn't `id`."""


def _unlabel(value: Any, code: str) -> Any:
    """`value` with the label of each pick of the case `code` replaced by the code."""
    if isinstance(value, list):
        return [_unlabel(v, code) for v in value]
    if not isinstance(value, dict):
        return value
    if value.get("id") == code and str(value.get("source", "")).startswith("flow:"):
        return {**value, "label": code}
    return {k: _unlabel(v, code) for k, v in value.items()}


async def _forget_picks(conn: AsyncConnection, code: str) -> None:
    for table, columns in PICKS.items():
        key = KEYS.get(table, "id")
        for column in columns:
            rows = await conn.execute(
                text(
                    f'select {key} as id, "{column}" as v from app.{table} where jsonb_path_exists('
                    f"\"{column}\", '$.** ? (@.id == $code)',"
                    " jsonb_build_object('code', cast(:code as text)))"
                    # held: an answer saved meanwhile is waited for and read, not overwritten
                    f" order by {key} for no key update"
                ),
                {"code": code},
            )
            for r in rows.all():
                if (new := _unlabel(r.v, code)) != r.v:
                    await conn.execute(
                        text(f'update app.{table} set "{column}" = :v where {key} = :i').bindparams(
                            bindparam("v", type_=JSONB)
                        ),
                        {"v": new, "i": r.id},
                    )


async def _forget_sheets(conn: AsyncConnection, case_id: UUID) -> None:
    """The case's row in every sheet of sites of the flow it was imported into (it may have moved
    since), by the ID it had there: emptied but for its number, not taken out, so the rows after it
    keep their place."""
    ref = (
        await conn.execute(
            text(
                "select c.imported_ref, coalesce(i.target, c.flow_key) as target from app.cases c"
                " left join app.imports i on i.id = c.import_id where c.id = :c"
            ),
            {"c": case_id},
        )
    ).one()
    if ref.imported_ref is None:
        return
    batches = await conn.execute(
        text(
            "select id, sheet_rows, errors, mapping ->> 'id_column' as col from app.imports"
            " where kind = 'cases' and target = :f and mapping ->> 'id_column' is not null"
            " for update"
        ),
        {"f": ref.target},
    )
    for b in batches.all():
        mine = {
            i: sheets.row_number(r, i)
            for i, r in enumerate(b.sheet_rows)
            if imports.ref_of(r, b.col) == ref[0]
        }
        if not mine:
            continue
        said = tuple(f"Row {n}:" for n in mine.values())
        await conn.execute(
            text("update app.imports set sheet_rows = :r, errors = :e where id = :i").bindparams(
                bindparam("r", type_=JSONB), bindparam("e", type_=JSONB)
            ),
            {
                "r": [
                    {sheets.ROW: mine[i]} if i in mine else r for i, r in enumerate(b.sheet_rows)
                ],
                "e": [e for e in b.errors or [] if not str(e).startswith(said)],
                "i": b.id,
            },
        )


# --- the page ------------------------------------------------------------------------------------


class AskedOut(BaseModel):
    by_name: str | None
    at: datetime
    reason: str


class JunkedOut(BaseModel):
    model_config = ConfigDict(use_attribute_docstrings=True)

    code: str
    flow: str
    title: str
    status: cases.CaseStatus
    """How it ended; `open`: it still ran, and is paused."""
    junked_at: datetime
    by_name: str | None
    reason: str | None
    can_take_out: bool
    can_delete: bool
    """The flow names the user, and nobody has asked yet: `POST /junk/delete`."""
    can_agree: bool
    """Someone else has asked, and the user may agree: `POST /junk/agree`."""
    asked: AskedOut | None
    """A deletion that waits for someone else to agree."""


class DeletedOut(BaseModel):
    model_config = ConfigDict(use_attribute_docstrings=True)

    code: str
    flow: str
    state: Literal["deleting", "done"]
    """`deleting`: being deleted; it goes on until everything is gone."""
    at: datetime
    by_name: str | None
    """Null: someone who is gone."""
    agreed_by_name: str | None
    reason: str


async def listed(
    ctx: ClientContext, user_id: UUID, before: datetime | None = None
) -> tuple[list[JunkedOut], bool]:
    """The cases in Junk in the user's scope, last moved first, of the flows that let them move
    cases there or delete them; and whether there are more than the list's cap. `before`: only
    those moved earlier, for the next page."""
    async with ctx.db.connect() as conn:
        who = await archives.actor(conn, user_id)

        def moves(rules: Mapping[str, Any], c: Any) -> bool:
            return archives.named(archives.control(rules, c.flow_key, "junk"), who, c.created_by)

        theirs = await archives.reach(
            conn,
            before,
            lambda rules, c: may_delete(rules, c.flow_key, who) or moves(rules, c),
            junked=True,
        )
    if not theirs:
        return [], False
    rows, more = await cases.list_cases(ctx, user_id, archived=True, junked=True, among=theirs)
    codes = [r.code for r in rows]
    out = []
    async with ctx.db.connect() as conn:
        found = await archives.records(conn, codes, "junk")
        by_code = await tasks._cases_by_code(conn, codes)
        more_of = {
            r.code: r
            for r in await conn.execute(
                text(
                    "select c.code, d.by_user, d.at, d.reason, u.name"
                    " from app.cases c left join app.case_deletions d on d.case_id = c.id"
                    " left join app.users u on u.id = d.by_user where c.code = any(:c)"
                ),
                {"c": codes},
            )
        }
        for r in rows:
            case, record = by_code.get(r.code), found.get(r.code)
            if case is None or record is None:  # taken out meanwhile
                continue
            c, rules = theirs[r.code]
            had, mine = more_of[r.code], may_delete(rules, r.flow, who)
            stands = had.by_user is not None and await _named(conn, case, had.by_user)
            others = stands and had.by_user != user_id
            out.append(
                JunkedOut(
                    code=r.code,
                    flow=r.flow,
                    title=r.title,
                    status=r.status,
                    junked_at=record.at,
                    by_name=record.by_name,
                    reason=record.reason,
                    can_take_out=moves(rules, c),
                    can_delete=mine and not stands,
                    can_agree=mine and others,
                    asked=(
                        AskedOut(by_name=had.name, at=had.at, reason=had.reason) if stands else None
                    ),
                )
            )
    return out, more


LOGGED = " d.state <> 'asked' and (:all or :u in (d.by_user, d.agreed_by))"
"""The lines of the log someone sees: all for a client admin, else those they asked for or agreed
to, though they may delete no more."""


async def logged(conn: AsyncConnection, who: archives.Actor) -> bool:
    """Whether `log` has a line for the person."""
    found = await conn.execute(
        text(f"select exists (select 1 from app.case_deletions d where{LOGGED})"),
        {"all": who.admin, "u": who.id},
    )
    return found.scalar_one()


async def log(ctx: ClientContext, user_id: UUID) -> list[DeletedOut]:
    """The cases being deleted and those deleted, the last first: all for a client admin, else
    those the user deleted or agreed to. From the vault alone, so it opens with the engine down."""
    async with ctx.db.connect() as conn:
        who = await archives.actor(conn, user_id)
        rows = await conn.execute(
            text(
                "select d.code, d.flow_key, d.state, d.at, d.reason,"
                " b.name as by_name,"
                " a.name as agreed_by_name from app.case_deletions d"
                " left join app.users b on b.id = d.by_user"
                " left join app.users a on a.id = d.agreed_by"
                f" where{LOGGED}"
                " order by d.state = 'done', d.at desc limit 500"
            ),
            {"all": who.admin, "u": user_id},
        )
        return [
            DeletedOut(flow=r["flow_key"], **{k: v for k, v in r.items() if k != "flow_key"})
            for r in rows.mappings()
        ]


routes = client_router()


@routes.get(
    "/junk",
    responses={
        200: {
            "headers": {
                "X-Truncated": {
                    "description": "`true`: there are older ones; ask again with `before`."
                }
            }
        }
    },
)
async def get_junk(
    ctx: ClientCtx, uid: UserId, response: Response, before: AwareDatetime | None = None
) -> list[JunkedOut]:
    """The cases in Junk the user may see, last moved first, and what the user may do with each, at
    most 500: `before` (the last one's `junked_at`) gives the next ones."""
    found, more = await listed(ctx, uid, before)
    if more:
        response.headers["X-Truncated"] = "true"
    return found


@routes.get("/junk/deleted")
async def get_deleted(ctx: ClientCtx, uid: UserId) -> list[DeletedOut]:
    """The cases being deleted for good, and one line for each that was: code, flow, who, when and
    why, at most the last 500. A client admin sees all, others those they deleted or agreed to."""
    return await log(ctx, uid)


@routes.post("/cases/{code}/junk")
async def post_junk(code: str, body: JunkIn, ctx: ClientCtx, uid: UserId) -> JunkOut:
    """Move an archived case to Junk, with a reason; nothing is deleted. 403 unless the live
    release's `controls.junk` admits the user (unset: client admins), 409 unless archived."""
    return await move(ctx, uid, code, body)


@routes.post("/cases/{code}/junk/restore")
async def post_take_out(code: str, body: TakeOutIn, ctx: ClientCtx, uid: UserId) -> JunkOut:
    """Take a case out of Junk, back to the Archive; a deletion someone asked for lapses."""
    return await take_out(ctx, uid, code, body)


@routes.get("/cases/{code}/junk/delete")
async def get_delete_preview(code: str, ctx: ClientCtx, uid: UserId) -> DeletePreview:
    """What deleting the case would remove, and its linked cases; changes nothing."""
    return await preview(ctx, uid, code)


@routes.post("/cases/{code}/junk/delete")
async def post_delete(code: str, body: DeleteIn, ctx: ClientCtx, uid: UserId) -> DeleteOut:
    """Delete a case in Junk for good, with all its data: it can't be undone. 403 unless the live
    release's `controls.delete` names the user (unset: nobody), 422 unless `code` is the case's
    own. Where a second person must agree, this only asks."""
    return await delete(ctx, uid, code, body)


@routes.post("/cases/{code}/junk/agree")
async def post_agree(code: str, body: AgreeIn, ctx: ClientCtx, uid: UserId) -> DeleteOut:
    """Agree to a deletion someone else asked for: it begins. 403 for the one who asked."""
    return await agree(ctx, uid, code, body)
