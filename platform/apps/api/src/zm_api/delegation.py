"""Taking and releasing a step, asking a colleague, being away, a leaver's steps (#232).

- **Claim and unclaim** take a step for me and give it back to its group. Both call Operaton as
  the service account and record a row in `app.task_reassignments` (`kind`, vault migration 0021)
  after it answered.
- **Ask a colleague** is Operaton's `delegate`: the holder stays the owner and the colleague is the
  assignee. The holder may say which fields they need (issue 554), and the colleague may answer
  only some of them: what they send is checked field by field, and what is still empty is the
  owner's to fill. The colleague's submit stores what they filled in
  `app.task_delegations.values` and in the step's draft (issue 478), and calls
  `resolve`: nothing goes to `case_values` or the engine. The owner's form is prefilled from
  them, and the owner's own submit is the normal one (the history credits the owner). The
  colleague is told of the question and the owner of the answer, and both are in the case's
  activity (issue 500). A colleague
  can't ask a third person (409), and an approval step goes only to someone who could do it.
- **Away** (`app.away`): the worker's sweep (`sweep_away`) delegates the tasks of someone in an
  active window to their cover, and resolves them back once it ends. The cover also holds the
  absent person's roles meanwhile (`tasks.person`).
- **Leaving**: deactivating someone sends their open steps back to their group, or to a person.
- **Team**: the open steps the flows' policies let the user reassign (`team.find`).

The engine is called first and the row recorded after it answered; no transaction spans an engine
call.
"""

import logging
import time
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from functools import partial
from typing import Any
from uuid import UUID

from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncConnection

from zm_api import (
    approvals,
    handovers,
    notifications,
    reassign,
    releases,
    returned,
    step_drafts,
    tasks,
    team,
)
from zm_api.context import ClientContext
from zm_api.errors import (
    ApiError,
    Conflict,
    FieldError,
    Forbidden,
    NotFound,
    Unauthorized,
    UnprocessableContent,
)
from zm_schema import approvals as policy
from zm_schema.groups import REGION_SEP

_log = logging.getLogger(__name__)


# --- take and release --------------------------------------------------------------------------


@dataclass(frozen=True)
class Held:
    task_id: str
    assignee: str | None
    assignee_name: str | None


async def claim(ctx: ClientContext, user_id: UUID, task_id: str) -> Held:
    """Take the open step for me: 409 "With <name>" if someone else holds it, 403 if I couldn't
    do it, 404 if I can't see it. An escalation that hands the step on meanwhile (issue 506) comes
    first or after, never in between: one claim or hand-over of a case at a time, and 409 when the
    step is offered to others than when I looked."""
    view = await tasks.open_task(ctx, user_id, task_id)
    holder = view.task.get("assignee")
    if holder == str(user_id):
        return Held(task_id, holder, view.assignee_name)  # mine already
    tasks.refuse_if_with_another(view, user_id)
    # read-only: level 2+ of its department, or barred (#217); whoever a list of the flow's policy
    # names takes it like its own people (issue 501)
    if not view.editable:
        raise Forbidden(view.read_only_reason or "You can't take this step")
    name = await _name(ctx, user_id)  # before it is theirs: nothing may fail after that (#749)
    async with reassign.moving(ctx, view.case.id) as conn:
        if await handovers._live(conn, [task_id]):  # issue 747: it may wait for its turn
            raise Conflict(handovers.SUBMITTED)
        try:
            await reassign.take(ctx, view, user_id)
        except ApiError as e:
            if tasks._claimed(e):
                raise Conflict("Someone else has taken this step") from e
            raise
        async with conn.begin():
            await reassign.record(
                conn,
                view,
                view.task["taskDefinitionKey"],
                task_id,
                user_id,
                to_user=user_id,
                kind="claim",
            )
    return Held(task_id, str(user_id), name)


async def unclaim(ctx: ClientContext, user_id: UUID, task_id: str) -> Held:
    """Give the step back to its group, or the people it is offered to by name (issue 712): the
    holder, or someone who may reassign it (403)."""
    view = await tasks.open_task(ctx, user_id, task_id)
    holder = view.task.get("assignee")
    if holder is None:
        raise Conflict("Nobody holds this step")
    if holder != str(user_id) and not await reassign.supervises(ctx, view):
        raise Forbidden("Only whoever holds this step, or a supervisor, can release it")
    async with handovers.handing(ctx, view.case.id, [task_id]) as conn:
        await handovers.refuse_if_moved(ctx, view.task)
        within = handovers.on(ctx, conn)  # whoever decided meanwhile can't do it any more
        back = await reassign.goes_back_to(
            within, task_id, lambda: reassign.kept_from(within, view)
        )
        if back is None:  # assigned from a field (#171, #217): released, nobody could take it
            raise Conflict(reassign.NOBODY_ELSE)
        group, as_before = back
        if as_before:
            await handovers.offer_as_before(ctx, task_id)
        await ctx.operaton.hand(task_id, None)  # #553: no owner or open question stays behind
        async with conn.begin():
            await reassign.record(
                conn,
                view,
                view.task["taskDefinitionKey"],
                task_id,
                user_id,
                from_user=tasks._person_uuid(reassign._holder(view.task)),  # the owner while asked
                kind="unclaim",
                to_group=group,
            )
    return Held(task_id, None, None)


async def _name(ctx: ClientContext, user_id: UUID) -> str:
    async with ctx.db.connect() as conn:
        return (await tasks.names_of(conn, [user_id])).get(str(user_id), tasks.UNKNOWN_PERSON)


# --- ask a colleague ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Pending:
    """An unresolved delegation of a task."""

    id: int
    case_id: UUID
    task_def_key: str
    owner: UUID
    delegate: UUID
    kind: str
    fields: list[str] | None = None
    """The fields the colleague was asked for (issue 554); None: any."""
    answer_key: str | None = None
    """The Idempotency-Key of the answer they sent, which the engine may have taken or not."""


_PENDING = (
    "select id, case_id, task_def_key, owner, delegate, kind, fields, answer_key"
    " from app.task_delegations"
    " where operaton_task_id = :t and resolved_at is null order by id desc limit 1"
)


async def pending(conn: AsyncConnection, task_id: str) -> Pending | None:
    row = (await conn.execute(text(_PENDING), {"t": task_id})).first()
    return Pending(**row._mapping) if row is not None else None


@dataclass(frozen=True)
class Delegated:
    task_id: str
    assignee: str
    assignee_name: str


def _task_def(view: tasks.TaskView) -> dict[str, Any]:
    flow = tasks._flow(view.release.workflow, view.case.flow)
    return (reassign._step_def(flow, view.task["taskDefinitionKey"]) if flow else None) or {}


async def _approval_link(ctx: ClientContext, view: tasks.TaskView) -> dict[str, Any] | None:
    """The `{department, level}` an approval step is for: a relative approver's (#217) from the
    group the case resolved it to, as a rule approver's (issue 228); a region approver's (issue
    256) with its `region` too, from `<dept>__L<n>__r_<region>`; `{role}` for a role approver
    (issue 509), or a rule's that gave `role__<key>`. None for any other step, and for a field
    approver, which any colleague may be asked about like a field step."""
    key = view.task["taskDefinitionKey"]
    step = approvals.step_of(view.release.workflow, key)
    if step is None:
        return None
    link = step.approval["chain"][step.ids.index(key)]
    if "role" in policy.approver(link):  # issue 509
        return {"role": policy.approver(link)["role"]}
    if {"relative", "rule", "region_from"} & set(policy.approver(link)):  # issue 256: region too
        for g in await reassign.own_groups(ctx, view.task["id"]):
            if g.startswith("role__"):  # issue 509: a rule table gave a role's group
                return {"role": g.removeprefix("role__")}
            base, rsep, region = g.partition(REGION_SEP)
            dept, sep, n = base.rpartition("__L")
            if sep and n.isdigit():
                found: dict[str, Any] = {"department": dept, "level": int(n)}
                return found | {"region": region} if rsep else found
    return policy.dept_level(link)


def _could_approve(
    link: dict[str, Any] | None,
    levels: Mapping[str, int],
    regions: Mapping[str, str],
    roles: Iterable[str] = (),
) -> bool:
    """Whether someone with these levels (and regions, and roles) could do the approval `link` is
    for: its level or above in its department, and in its region when it has one (issue 256); a
    role's only by holding it (issue 509)."""
    if link is None:
        return True
    if "role" in link:
        return link["role"] in set(roles)
    if levels.get(link["department"], 0) < link["level"]:
        return False
    return "region" not in link or regions.get(link["department"]) == link["region"]


def _cannot(message: str, path: str = "/to") -> UnprocessableContent:
    return UnprocessableContent(message, errors=[FieldError(path=path, message=message)])


def fillable(view: tasks.TaskView) -> list[str]:
    """The fields of the step's form a colleague may be asked for (issue 554): not its decision and
    comment, nor what the API computes."""
    own = {f"{view.form_key}_outcome", f"{view.form_key}_comment"}
    props = view.form["schema"].get("properties", {})
    return [k for k, p in props.items() if k not in own and p.get("x-zm-type") != "computed"]


async def delegate(
    ctx: ClientContext,
    user_id: UUID,
    task_id: str,
    to: UUID,
    reason: str | None = None,
    fields: Sequence[str] = (),
) -> Delegated:
    """Ask `to` to help with the step I hold: they get the task, I stay its owner. 403 unless I
    hold it, 409 if it is with someone else already (no chains), 422 if the step can't be
    delegated or `to` couldn't do an approval step. `fields`: those I need; none: any."""
    view = await tasks.open_task(ctx, user_id, task_id)
    holder = view.task.get("assignee")
    if holder is None:
        raise Conflict("Take this step first")
    if holder != str(user_id):
        raise Forbidden("Only whoever holds this step can ask a colleague")
    if _task_def(view).get("delegable") is False:
        raise _cannot("This step can't be delegated", "/")
    asked = list(dict.fromkeys(fields))
    if asked:
        may = fillable(view)
        for i, f in enumerate(asked):
            if f not in may:
                raise _cannot("Not a field they can fill on this form", f"/fields/{i}")
    async with ctx.db.connect() as conn:
        waiting = await pending(conn, task_id)
        names = await tasks.names_of(conn, [waiting.delegate if waiting else to])
        if waiting is None:
            colleague = await _active(conn, to)
    if waiting is not None:
        raise Conflict(f"With {names.get(str(waiting.delegate), tasks.UNKNOWN_PERSON)}")
    if to == user_id or colleague is None:
        raise _cannot("Ask someone else, who is active here")
    link = await _approval_link(ctx, view)
    if to in await tasks.barred_approvers(ctx, view):  # separation of duties (#217)
        raise _cannot(tasks.bar_reason(view.release.workflow, view.task["taskDefinitionKey"]))
    if not _could_approve(link, colleague.levels, colleague.regions, colleague.roles):
        raise _cannot("This approval goes only to someone who could approve it")
    async with handovers.handing(ctx, view.case.id, [task_id]) as conn:
        await handovers.refuse_if_moved(ctx, view.task)
        if view.task.get("owner") not in (None, str(user_id)):  # #553: an earlier asker's, which
            await ctx.operaton.set_owner(task_id, str(user_id))  # resolve would hand it back to
        await ctx.operaton.delegate(task_id, str(to))
        try:
            async with conn.begin():
                why = (reason or "").strip() or None
                await _insert(conn, view, user_id, to, user_id, "ask", why, asked or None)
        except Exception:
            try:  # the engine must not hold what the rows don't know
                await ctx.operaton.resolve(task_id)
            except Exception:
                _log.exception("delegate: couldn't take a task of case %s back", view.case.id)
            raise
    return Delegated(task_id, str(to), names.get(str(to), tasks.UNKNOWN_PERSON))


async def colleagues(ctx: ClientContext, user_id: UUID, task_id: str) -> list[tasks.Candidate]:
    """Whom the holder may ask about the step: the other active people, for an approval step only
    those who could do it. 403 unless I hold it."""
    view = await tasks.open_task(ctx, user_id, task_id)
    if view.task.get("assignee") != str(user_id):
        raise Forbidden("Only whoever holds this step can ask a colleague")
    link = await _approval_link(ctx, view)
    barred = await tasks.barred_approvers(ctx, view) | {user_id}
    return [
        who
        for uid, (who, levels, roles, regions) in (await reassign.people(ctx)).items()
        if uid not in barred and _could_approve(link, levels, regions, roles)
    ]


async def _active(conn: AsyncConnection, user_id: UUID) -> tasks.Person | None:
    try:
        return await tasks.person(conn, user_id)
    except Unauthorized:
        return None


async def _insert(
    conn: AsyncConnection,
    view: tasks.TaskView,
    owner: UUID,
    delegate_: UUID,
    by: UUID,
    kind: str,
    reason: str | None,
    fields: list[str] | None = None,
) -> None:
    """The question's row, once the engine gave the step to `delegate_`: what its owner sent and
    nobody settled yet is theirs to send again (issue 506)."""
    await handovers.cancel(conn, [view.task["id"]])
    await conn.execute(
        text(
            "insert into app.task_delegations (case_id, operaton_task_id, task_def_key, owner,"
            " delegate, by_user, kind, reason, fields)"
            " values (:c, :t, :k, :o, :d, :by, :kind, :r, :f)"
        ).bindparams(bindparam("f", type_=JSONB(none_as_null=True))),
        {
            "c": view.case.id,
            "t": view.task["id"],
            "k": view.task["taskDefinitionKey"],
            "o": owner,
            "d": delegate_,
            "by": by,
            "kind": kind,
            "r": reason,
            "f": fields,
        },
    )
    if delegate_ != by:  # #231: the colleague asked (issue 500) or the cover hears of it, once
        event = "help_asked" if kind == "ask" else "task_assigned"
        await notifications.emit(
            conn,
            event,
            view.case.id,
            f"{event}:{view.task['id']}:{delegate_}:{_epoch_ms()}",
            task_id=view.task["id"],
            task_key=view.task["taskDefinitionKey"],
            actor=by,
            payload={"user": str(delegate_)},
        )


def _epoch_ms() -> int:
    return int(datetime.now(UTC).timestamp() * 1000)


@dataclass(frozen=True)
class Resolved:
    task_id: str


async def submit_as_delegate(
    ctx: ClientContext,
    user_id: UUID,
    task_id: str,
    values: Mapping[str, Any],
    *,
    comment: str | None = None,
    seen: Mapping[str, int] | None = None,
    key: str | None = None,
    draft_version: int | None = None,
) -> Resolved | None:
    """The submit of a delegate: None when the task isn't delegated to `user_id` (the normal
    submit applies), and for a cover, whose submit is a normal one. A colleague's may be
    part of the form (issue 554): what they filled is checked beside the answers saved so far,
    what is still empty isn't, and a field they weren't asked for is left as it was. It is stored
    with the delegation and in the draft, and the task goes back to its owner (`resolve`); nothing
    reaches `case_values` or the engine's variables. `key`: the request's Idempotency-Key, which
    tells an answer sent again because the first reply was lost. `draft_version`: of the saved
    answers on their page, 409 when they saved newer ones on another."""
    until = time.monotonic() + reassign.SUBMIT_IN_LINE  # for both waits together
    async with ctx.db.connect() as conn:  # the DB first: a replay must not need the engine's task
        if await _answered(conn, task_id, user_id, key):  # before a later question to them
            return Resolved(task_id)
        waiting = await pending(conn, task_id)
        if waiting is None or waiting.delegate != user_id:
            return None
    if waiting.answer_key == key and await _took_back(ctx, waiting, task_id, key, until):
        return Resolved(task_id)
    try:
        view = await tasks.open_task(ctx, user_id, task_id)
        theirs_still = view.task.get("assignee") == str(user_id)
    except ApiError:
        if waiting.kind == "away":
            return None  # the normal submit knows a repeat of its own, and refuses as this would
        # sent twice at once: the first may have given it back since this one looked
        if await _took_back(ctx, waiting, task_id, key, until):
            return Resolved(task_id)
        raise
    if not theirs_still:
        return Resolved(task_id) if await _took_back(ctx, waiting, task_id, key, until) else None
    if waiting.kind == "away":  # a cover does the step itself: the normal submit, then `covered`
        return None
    came = await returned.for_view(ctx, user_id, view)  # issue 474: what the form opened with
    async with ctx.db.connect() as conn:
        known, mine = await step_drafts.saved_values(conn, view, user_id, came.answers)
    said = f"{view.form_key}_comment"  # a word to the owner, who decides
    sent = {
        k: v
        for k, v in values.items()
        if not tasks.blank(v)
        and (waiting.fields is None or k in (*waiting.fields, said))
        and (k in mine or known.get(k) != v)  # else the owner's, sent back as it was
    }
    sent.pop(f"{view.form_key}_outcome", None)
    if comment:
        sent[said] = comment
    # with what they saved before, half typed or not: it is theirs too, and the owner gets it
    filled = {*sent} | {
        k for k in mine & known.keys() if waiting.fields is None or k in (*waiting.fields, said)
    }
    filled.discard(f"{view.form_key}_outcome")
    merged, _, comment, _ = await tasks.check(
        ctx, view, user_id, known | sent, None, None, None, only=filled
    )
    if comment is not None:
        merged[said] = comment
    answer = {k: merged[k] for k in filled if k in merged}  # not one a rule hides now
    save = text(
        "update app.task_delegations set values = :v, answer_key = :key where id = :id"
    ).bindparams(bindparam("v", type_=JSONB))
    # `resolve` gives the step to its owner whoever has it by then, so not once it was handed on
    async with reassign.moving(ctx, waiting.case_id, in_line=until - time.monotonic()) as held:
        db = handovers.on(ctx, held).db
        async with db.connect() as conn:  # sent twice at once: the other had the lock first
            if await _answered(conn, task_id, user_id, key):
                return Resolved(task_id)
            now = await pending(conn, task_id)
        if now is None or now.id != waiting.id:
            raise handovers.HandedOn(handovers.CHANGED)
        await handovers.refuse_if_moved(ctx, view.task)  # a deadline doesn't wait for the lock
        try:
            async with db.begin() as conn:  # first: a failed resolve leaves them to send again
                # the storage cleanup can't take their files meanwhile
                await tasks._hold(conn, tasks._document_keys(view.form, answer))
                # issue 478: in the draft it outlives the question, and that says what is theirs
                # sent again after the engine didn't take it: the newer answers are its own
                if draft_version is not None and (key is None or now.answer_key != key):
                    await step_drafts.refuse_if_changed(conn, task_id, draft_version)
                theirs = await step_drafts.add_answer(conn, view, user_id, answer, seen)
                theirs = {
                    k: v for k, v in theirs.items() if k in answer
                }  # not one nobody asked for
                await conn.execute(save, {"v": theirs, "key": key, "id": waiting.id})
        except tasks.FileTaken:
            raise Conflict(tasks.FILE_GONE) from None
        await ctx.operaton.resolve(task_id)
        await _went_back(db, waiting, task_id)
    return Resolved(task_id)


async def covered(ctx: ClientContext, user_id: UUID, task_id: str) -> None:
    """The cover submitted the step, which ends their turn. Not before: a submit that is refused
    leaves it to go back to who was away (`sweep_away`, which also ends one this didn't reach)."""
    async with ctx.db.begin() as conn:
        await conn.execute(
            text(
                "update app.task_delegations set resolved_at = now() where operaton_task_id = :t"
                " and delegate = :me and kind = 'away' and resolved_at is null"
            ),
            {"t": task_id, "me": user_id},
        )


async def _took_back(
    ctx: ClientContext, asked: Pending, task_id: str, key: str | None, until: float
) -> bool:
    """Whether the engine gave the step back to its owner with the answer to `asked` sent with
    `key`, though its reply was lost: then the rest is done here. It waits in line no longer than
    `until`."""
    if key is None:
        return False
    async with reassign.moving(ctx, asked.case_id, in_line=until - time.monotonic()) as held:
        db = handovers.on(ctx, held).db
        async with db.connect() as conn:
            now = await pending(conn, task_id)
            if now is None or now.id != asked.id:  # the first was still at it, or the step moved on
                return await _answered(conn, task_id, asked.delegate, key)
        if now.answer_key != key:
            return False
        # a deadline takes it from its holder too, and leaves this as it was for the worker to see
        if (await ctx.operaton.get_task(task_id)).get("delegationState") != "RESOLVED":
            return False
        await _went_back(db, asked, task_id)
    return True


async def _went_back(db: Any, asked: Pending, task_id: str) -> None:
    async with db.begin() as conn:
        await _resolved(conn, asked.id)
        await notifications.emit(  # issue 500: whoever asked hears that the answer is in
            conn,
            "help_answered",
            asked.case_id,
            f"help_answered:{asked.id}",
            task_id=task_id,
            task_key=asked.task_def_key,
            actor=asked.delegate,
            payload={"user": str(asked.owner)},
        )


async def _answered(conn: AsyncConnection, task_id: str, user_id: UUID, key: str | None) -> bool:
    """Whether the user's answer sent with `key` went back to the step's owner."""
    if key is None:
        return False
    found = await conn.execute(
        text(
            "select 1 from app.task_delegations where operaton_task_id = :t"
            " and delegate = :me and answer_key = :key and resolved_at is not null"
        ),
        {"t": task_id, "me": user_id, "key": key},
    )
    return found.first() is not None


async def _open(db: Any, task_id: str, delegation_id: int) -> bool:
    """Within `reassign.moving`: whether the question still is, which whoever hands the step on
    closes (`reassign.end_questions`)."""
    async with db.connect() as conn:
        now = await pending(conn, task_id)
    return now is not None and now.id == delegation_id


async def _resolved(conn: AsyncConnection, delegation_id: int) -> None:
    await conn.execute(
        text("update app.task_delegations set resolved_at = now() where id = :id"),
        {"id": delegation_id},
    )


@dataclass(frozen=True)
class Delegation:
    by_name: str
    """The colleague asked."""
    values: dict[str, Any] | None
    """What they filled in; None until they answer."""
    resolved_at: datetime | None
    fields: list[str] | None = None
    """The fields they were asked for (issue 554); None: any."""
    kind: str = "ask"
    """`away`: a cover, who does the whole step (#177); else a colleague asked to help."""


async def for_task(ctx: ClientContext, user_id: UUID, task_id: str) -> Delegation | None:
    """The task's latest delegation, for the person who asked or the one asked; None for anyone
    else or none."""
    async with ctx.db.connect() as conn:
        row = (
            await conn.execute(
                text(
                    "select d.owner, d.delegate, d.values, d.resolved_at, d.fields, d.kind,"
                    " u.name from app.task_delegations d left join app.users u on u.id = d.delegate"
                    " where d.operaton_task_id = :t order by d.id desc limit 1"
                ),
                {"t": task_id},
            )
        ).first()
    if row is None or user_id not in (row.owner, row.delegate):
        return None
    name = row.name or tasks.UNKNOWN_PERSON
    return Delegation(name, row.values, row.resolved_at, row.fields, row.kind)


async def questions(conn: AsyncConnection, case_id: UUID) -> list[Any]:
    """Each colleague asked about a step of the case, oldest first, for its activity (issue 500).
    `answered`: they sent an answer, not a question the step's moving on ended. Neither the
    question's words nor the answer is read: those are between the two."""
    rows = await conn.execute(
        text(
            "select d.task_def_key, d.owner, d.delegate, d.at, d.resolved_at,"
            " d.values is not null and d.resolved_at is not null as answered,"
            " o.name as owner_name, u.name as delegate_name from app.task_delegations d"
            " left join app.users o on o.id = d.owner left join app.users u on u.id = d.delegate"
            " where d.case_id = :c and d.kind = 'ask' order by d.at, d.id"
        ),
        {"c": case_id},
    )
    return list(rows.all())


# --- out of office -----------------------------------------------------------------------------


@dataclass(frozen=True)
class Away:
    user_id: UUID
    starts_on: date
    ends_on: date
    cover: UUID
    cover_name: str


MAX_AWAY_DAYS = 90
"""A window's longest length, its first and last day included; set again, it starts anew."""


async def _may_edit_away(ctx: ClientContext, by: UUID, person_id: UUID) -> None:
    """401 once the caller is no longer active, 404 for someone who isn't here, 403 unless it is me
    or I am a client admin."""
    async with ctx.db.connect() as conn:
        admin = (
            await conn.execute(
                text(
                    "select is_client_admin from app.users"
                    " where id = :id and status = 'active' and not is_system"
                ),
                {"id": by},
            )
        ).scalar_one_or_none()
        if admin is None:
            raise Unauthorized()
        found = (
            await conn.execute(text("select 1 from app.users where id = :id"), {"id": person_id})
        ).first()
        if found is None:
            raise NotFound("No such person")
        if by != person_id and not admin:
            raise Forbidden("Only the person or a client admin can do this")


async def get_away(ctx: ClientContext, by: UUID, person_id: UUID) -> Away | None:
    await _may_edit_away(ctx, by, person_id)
    async with ctx.db.connect() as conn:
        row = (
            await conn.execute(
                text(
                    "select a.starts_on, a.ends_on, a.cover, c.name from app.away a"
                    " join app.users c on c.id = a.cover where a.user_id = :id"
                    " order by a.id desc limit 1"
                ),
                {"id": person_id},
            )
        ).first()
    return Away(person_id, row.starts_on, row.ends_on, row.cover, row.name) if row else None


async def put_away(
    ctx: ClientContext,
    by: UUID,
    person_id: UUID,
    starts_on: date,
    ends_on: date,
    cover: UUID,
) -> Away:
    """Set the person's out-of-office window (replacing any), of at most `MAX_AWAY_DAYS`; both the
    person and the cover, who is someone else, are active."""
    await _may_edit_away(ctx, by, person_id)
    if ends_on < starts_on:
        raise _cannot("The window ends before it starts", "/ends_on")
    if (ends_on - starts_on).days >= MAX_AWAY_DAYS:
        raise _cannot(
            f"A window lasts at most {MAX_AWAY_DAYS} days: set it again to stay away longer",
            "/ends_on",
        )
    if cover == person_id:
        raise _cannot("Someone else must cover", "/cover")
    async with ctx.db.begin() as conn:
        # held until this commits: a deactivation at this moment waits, and then ends the window
        rows = await conn.execute(
            text(
                "select id from app.users where id = any(:ids) and status = 'active'"
                " and not is_system order by id for share"
            ),
            {"ids": [person_id, cover]},
        )
        active = {r.id for r in rows}
        if person_id not in active:
            raise Conflict("They aren't active")
        if cover not in active:
            raise _cannot("The cover must be an active person", "/cover")
        await conn.execute(text("delete from app.away where user_id = :id"), {"id": person_id})
        await conn.execute(
            text(
                "insert into app.away (user_id, starts_on, ends_on, cover, by_user)"
                " values (:id, :s, :e, :c, :by)"
            ),
            {"id": person_id, "s": starts_on, "e": ends_on, "c": cover, "by": by},
        )
        name = (await tasks.names_of(conn, [cover])).get(str(cover), tasks.UNKNOWN_PERSON)
    return Away(person_id, starts_on, ends_on, cover, name)


async def delete_away(ctx: ClientContext, by: UUID, person_id: UUID) -> None:
    await _may_edit_away(ctx, by, person_id)
    async with ctx.db.begin() as conn:
        await conn.execute(text("delete from app.away where user_id = :id"), {"id": person_id})


async def sweep_away(ctx: ClientContext) -> Counter[str]:
    """One pass: while a window is active, each task held by the absent person, with no
    delegation yet, goes to the cover (`kind='away'`), unless the cover is barred from it by
    separation of duties (#217: `skipped`, it stays with the absent person); once none covers
    them, an `away` delegation still pending is resolved back. Counts `delegated`, `returned`,
    `skipped` and `failed`."""
    out: Counter[str] = Counter()
    async with ctx.db.connect() as conn:
        windows = (
            await conn.execute(
                text(
                    "select a.user_id, a.cover, a.by_user from app.away a"
                    " join app.users p on p.id = a.user_id and p.status = 'active'"
                    " join app.users c on c.id = a.cover and c.status = 'active'"
                    " where current_date between a.starts_on and a.ends_on"
                )
            )
        ).all()
        over = (
            await conn.execute(
                text(
                    "select d.id, d.case_id, d.operaton_task_id, d.delegate"
                    " from app.task_delegations d"
                    " where d.kind = 'away' and d.resolved_at is null and not exists ("
                    " select 1 from app.away a"
                    " join app.users p on p.id = a.user_id and p.status = 'active'"
                    " join app.users c on c.id = a.cover and c.status = 'active'"
                    " where a.user_id = d.owner and a.cover = d.delegate"
                    " and current_date between a.starts_on and a.ends_on)"
                )
            )
        ).all()
    for w in windows:
        await _hand_to_cover(ctx, w.user_id, w.cover, w.by_user, out)
    for d in over:
        try:
            async with reassign.moving(ctx, d.case_id) as held:
                db = handovers.on(ctx, held).db
                if not await _open(db, d.operaton_task_id, d.id):  # handed on, or done, meanwhile
                    out["skipped"] += 1
                    continue
                try:
                    task = await ctx.operaton.get_task(d.operaton_task_id)
                    if task.get("assignee") == str(d.delegate):  # else a deadline handed it on
                        await ctx.operaton.resolve(d.operaton_task_id)
                except NotFound:  # done meanwhile: nothing left to give back
                    pass
                async with db.begin() as conn:
                    await _resolved(conn, d.id)
            out["returned"] += 1
        except reassign.Busy:  # the next pass looks again
            out["skipped"] += 1
        except Exception:
            _log.exception("away: couldn't return task %s", d.operaton_task_id)
            out["failed"] += 1
    return out


async def _hand_to_cover(
    ctx: ClientContext, user_id: UUID, cover: UUID, by: UUID, out: Counter[str]
) -> None:
    held = await ctx.operaton.all_tasks({"assignee": str(user_id)})
    items = await tasks._items(ctx, held, None)
    for item, case, _ in items:
        try:
            async with ctx.db.connect() as conn:
                seen = (
                    await conn.execute(
                        text("select 1 from app.task_delegations where operaton_task_id = :t"),
                        {"t": item.id},
                    )
                ).first()
            if seen is not None:
                continue
            task = next(t for t in held if t["id"] == item.id)
            # separation of duties (#217): a cover who submitted what this step approves can't
            # hold it; it stays with the absent person (there is one cover per window)
            release = await releases.release_for_task(ctx, task["processDefinitionId"])
            if cover in await tasks._barred(ctx, release.workflow, task["taskDefinitionKey"], case):
                out["skipped"] += 1
                continue
            view = _Row(case, task)
            async with handovers.handing(ctx, case.id, [item.id]) as conn:
                await handovers.refuse_if_moved(ctx, task)
                await ctx.operaton.delegate(item.id, str(cover))
                async with conn.begin():
                    await _insert(conn, view, user_id, cover, by, "away", None)  # type: ignore[arg-type]
            out["delegated"] += 1
        except Conflict:  # submitted, handed on, or the case is busy: the next pass looks again
            out["skipped"] += 1
        except Exception:
            _log.exception("away: couldn't delegate task %s", item.id)
            out["failed"] += 1


@dataclass(frozen=True)
class _Row:
    """What `_insert` reads of a view: the case and the engine's task."""

    case: Any
    task: Mapping[str, Any]


# --- a leaver's steps --------------------------------------------------------------------------


async def _kept(
    ctx: ClientContext, task: Mapping[str, Any], case: tasks.Case, leaver: UUID
) -> set[UUID]:
    """Who can't do the leaver's step: `reassign.kept_from`, and the leaver."""
    release = await releases.release_for_task(ctx, task["processDefinitionId"])
    key = task["taskDefinitionKey"]
    barred = await tasks._barred(ctx, release.workflow, key, case)
    return {leaver, *barred, *await tasks._deciders(ctx, release.workflow, key, case)}


async def hand_over(
    ctx: ClientContext,
    leaver: UUID,
    to: UUID | None,
    by: UUID,
    only: Callable[[set[str]], bool] | None = None,
    *,
    returned: list[str] | None = None,
) -> int:
    """Each open step personally assigned to `leaver` goes back to its group (`to` None) or to
    `to` (`kind='leave'`); returns how many moved. So does one a colleague or an away cover has
    for them, whose question is closed: answered, it would come back to someone who has left.
    Called as the person is deactivated; `only`: just the steps whose candidate groups it takes.
    A case someone else is changing doesn't hold up the others: 409 once they moved, and sent
    again it moves what is left. `returned` gets the id of each step that went back to its group
    though a person was chosen: separation of duties keeps them from it."""
    held = await ctx.operaton.all_tasks({"assignee": str(leaver)})
    lent = await ctx.operaton.all_tasks({"owner": str(leaver)})
    mine = {t["id"] for t in held}
    held += [t for t in lent if reassign._asked(t) and t["id"] not in mine]
    moved, busy = 0, None
    for item, case, _ in await tasks._items(ctx, held, None):
        task = next(t for t in held if t["id"] == item.id)
        group, new, as_before = None, to, False
        if only is not None and not only(set(await reassign.own_groups(ctx, item.id))):
            continue
        try:
            async with handovers.handing(ctx, case.id, [item.id]) as conn:
                await handovers.refuse_if_moved(ctx, task)
                within = handovers.on(ctx, conn)
                # separation of duties (#217, issue 504): not to someone kept from it
                if to is not None:
                    release = await releases.release_for_task(within, task["processDefinitionId"])
                    key = task["taskDefinitionKey"]
                    if to in await tasks._barred(within, release.workflow, key, case):
                        new = None
                if new is None:
                    kept = partial(_kept, within, task, case, leaver)
                    back = await reassign.goes_back_to(within, item.id, kept)
                    if back is None:  # it has none to go back to: Needs attention lists it
                        new = to
                    else:
                        group, as_before = back
                if new is not None:
                    await handovers.hand_to_one(ctx, item.id, str(new))
                else:
                    if as_before:
                        await handovers.offer_as_before(ctx, item.id)
                    await ctx.operaton.hand(item.id, None)
                async with conn.begin():
                    await reassign.record(
                        conn,
                        _Row(case, task),  # type: ignore[arg-type]
                        task["taskDefinitionKey"],
                        item.id,
                        by,
                        from_user=leaver,
                        to_user=new,
                        kind="leave",
                        to_group=group,
                    )
        except reassign.Busy as e:
            busy = e
            continue
        except Conflict:  # they submitted it, or it was handed on, before leaving: it stays so
            continue
        moved += 1
        if returned is not None and to is not None and new is None:
            returned.append(item.id)
    if busy is not None:
        raise busy
    return moved


# --- the team's open steps ---------------------------------------------------------------------


@dataclass(frozen=True)
class TeamTask:
    item: tasks.TaskItem
    age_hours: int
    can_take: bool = False
    """Nobody holds it, and the flow's policy names the user to take it (issue 501)."""
    offered_to: tuple[str, ...] = ()
    """Nobody holds it: the names of the several people it was given to (issue 712)."""


async def team_tasks(ctx: ClientContext, user_id: UUID) -> list[TeamTask]:
    """Exactly the open steps the flows' policies let the user reassign (issue 501), on the
    cases they see, most urgent first, with the holder and how long each has been open."""
    found = await team.find(ctx, user_id)
    if found is None:
        raise Forbidden(tasks.NO_TEAM)
    mine = await team.in_scope(ctx, found.me, [s for s in found.steps if s.may])
    takes = {s.item.id for s in mine if s.takes}
    now = datetime.now().astimezone()
    free = [s.item.id for s in mine if s.item.assignee is None]
    given = await handovers.given_to(ctx, free)
    return [
        TeamTask(
            i,
            max(0, int((now - i.created).total_seconds() // 3600)),
            i.id in takes,
            tuple(given.get(i.id, ())),
        )
        for i in tasks.by_urgency(s.item for s in mine)
    ]
