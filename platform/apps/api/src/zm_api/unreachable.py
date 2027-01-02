"""Steps no one can take (#423): open steps no active person can reach, by cause (Needs attention).

A step is out of reach when it is unassigned and offered only to groups no active person holds and
to people who aren't active (a level nobody holds, everyone in it deactivated, a role without a
holder, a department retired without a move, a named candidate who left), when it is assigned to
someone deactivated, or when it is an approval everyone who could take it is barred from (issue
503, `zm_api.barred`). Held groups are read from our database as `users.sync_user` mirrors them, so
the engine is asked only for the unassigned steps, those of them a held group reaches, the
identity links of the rest, and the steps of deactivated people.

Steps are grouped by cause, so the client admin acts once per cause: Fix in People (give someone the
level: every step of it is reachable at once), give the steps to a person, or offer them to a team
of the live release. Each action is a reassignment row of kind `admin` in the case's activity.
The worker tells the client admins once a day per cause (`announce`).
"""

import logging
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict
from sqlalchemy import text
from sqlalchemy.exc import TimeoutError as PoolTimeout
from sqlalchemy.ext.asyncio import AsyncConnection

from zm_api import (
    approvals,
    barred,
    escalate,
    handovers,
    notifications,
    org_moves,
    reassign,
    releases,
    tasks,
    users,
)
from zm_api.context import ClientContext
from zm_api.errors import BUSY, Conflict, FieldError, UnprocessableContent
from zm_api.operaton import Json
from zm_schema import group_id

_log = logging.getLogger(__name__)

ByKind = Literal["client", "owner"]


class UnreachableStep(BaseModel):
    model_config = ConfigDict(use_attribute_docstrings=True)

    task_id: str
    case_code: str
    flow: str
    stage: str | None
    """The stage's name."""
    step: str
    since: datetime
    """When the step opened."""


class UnreachableCause(BaseModel):
    model_config = ConfigDict(use_attribute_docstrings=True)

    key: str
    """`group:<groups>`, `candidate:<people>`, `assignee:<person>`, `barred:<groups or person>` or
    `none`."""
    label: str
    """In words: "Audit · L1", "Role: Store manager", "Asha, who has left"."""
    kind: Literal["group", "candidate", "assignee", "barred", "none"]
    """`barred` (issue 503): an approval everyone who could take it did the work of, or has decided
    part of, or a step all of them did one it is `not_done_by` (issue 504)."""
    department: str | None = None
    """Fix in People: the department and level to give someone; null for any other cause."""
    level: int | None = None
    sites: int
    since: datetime
    """The oldest step's wait."""
    steps: list[UnreachableStep]


@dataclass(frozen=True)
class _Out:
    """A step out of reach: the engine's task, its cause's key, and the groups to drop when it
    is offered to a team."""

    task: Json
    key: str
    dead: tuple[str, ...]
    offered: frozenset[tuple[str | None, str | None]] | None = None
    """Who it was offered to, when nobody holds it."""


async def held(conn: AsyncConnection) -> tuple[set[str], set[str], set[str]]:
    """The groups active people hold (as `users.sync_user` mirrors them), the active people's ids
    and the deactivated people's ids. The automatic user (issue 246) is nobody."""
    rows = await conn.execute(
        text(
            "select u.id, u.status, m.department, m.level, m.region from app.users u"
            " left join app.memberships m on m.user_id = u.id where not u.is_system"
        )
    )
    levels: dict[str, list[tuple[str, int, str | None]]] = defaultdict(list)
    status: dict[str, str] = {}
    for uid, state, department, level, region in rows:
        status[str(uid)] = state
        if department is not None:
            levels[str(uid)].append((department, level, region))
    roles: dict[str, list[str]] = defaultdict(list)
    for uid, role in await conn.execute(text("select user_id, role from app.role_holders")):
        roles[str(uid)].append(role)
    active = {u for u, s in status.items() if s == "active"}
    groups = set().union(*(users.groups_for(levels[u], roles[u]) for u in active))
    return groups, active, {u for u, s in status.items() if s == "deactivated"}


def _links(links: Iterable[Mapping[str, Any]]) -> tuple[list[str], list[str]]:
    candidates = [x for x in links if x.get("type") == "candidate"]
    groups = sorted({x["groupId"] for x in candidates if x.get("groupId")})
    return groups, sorted({x["userId"] for x in candidates if x.get("userId")})


async def _out_of_reach(ctx: ClientContext) -> list[_Out]:
    async with ctx.db.connect() as conn:
        groups, active, gone = await held(conn)
    free = await ctx.operaton.all_tasks({"unassigned": True})
    reached = (
        {
            t["id"]
            for t in await ctx.operaton.all_tasks(
                {"unassigned": True, "candidateGroups": sorted(groups)}
            )
        }
        if groups and free
        else set()
    )
    out = []
    for task in free:
        if task["id"] in reached:
            continue
        links = await ctx.operaton.identity_links(task["id"])
        dead, people = _links(links)
        if active & set(people):
            continue
        if dead:
            key = "group:" + ",".join(dead)
        else:
            key = "candidate:" + ",".join(people) if people else "none"
        out.append(_Out(task, key, tuple(dead), tasks.offered_to(links)))
    if gone:
        for task in await ctx.operaton.all_tasks({"assigneeIn": sorted(gone)}):
            out.append(_Out(task, f"assignee:{task['assignee']}", ()))
    return out


async def _found(ctx: ClientContext) -> tuple[list[UnreachableCause], dict[str, tuple[_Out, Any]]]:
    """The causes, the longest wait first, and each listed step's (`_Out`, case) by task id."""
    out = await _out_of_reach(ctx)
    listed_already = {o.task["id"] for o in out}
    out += [
        _Out(s.task, s.cause, ())
        for s in await barred.stuck(ctx)
        if s.task["id"] not in listed_already
    ]
    if not out:
        return [], {}
    by_id = {o.task["id"]: o for o in out}
    found = await tasks._items(ctx, [o.task for o in out], None)  # steps of no case are left out
    people = {
        u
        for o in out
        if o.key.startswith(("candidate:", "assignee:", "barred:"))
        for p in o.key.partition(":")[2].split(",")
        if (u := tasks._person_uuid(p)) is not None
    }
    async with ctx.db.connect() as conn:
        workflows = await tasks._workflows(conn, {c.release_version for _, c, _ in found})
        names = await tasks.names_of(conn, people)
    grouped: dict[str, list[tuple[tasks.TaskItem, Any, Any]]] = defaultdict(list)
    for item, case, stage in found:
        grouped[by_id[item.id].key].append((item, case, stage))
    causes = []
    for key, rows in grouped.items():
        workflow = workflows[rows[0][1].release_version]
        kind, _, rest = key.partition(":")
        department = level = None
        if kind == "barred" and rest.split(",")[0] in names:  # issue 503: it names people
            label = f"{', '.join(names.get(p, 'someone') for p in rest.split(','))} {BARRED}"
        elif kind in ("group", "barred"):
            label = " or ".join(escalate.group_label(workflow, g) for g in rest.split(","))
            label += f" {BARRED}" if kind == "barred" else ""
            first = escalate.LEVEL_GROUP.fullmatch(rest.split(",")[0].partition("__r_")[0])
            if first:
                department, level = first["department"], int(first["level"])
        elif kind == "candidate":
            label = ", ".join(names.get(p, "someone") for p in rest.split(",")) + " (not active)"
        elif kind == "assignee":
            label = f"{names.get(rest, 'Someone')}, who has left"
        else:
            label = "Nobody is named"
        steps = sorted(
            (
                UnreachableStep(
                    task_id=item.id,
                    case_code=case.code,
                    flow=case.flow,
                    stage=(stage or {}).get("name"),
                    step=item.name,
                    since=item.created,
                )
                for item, case, stage in rows
            ),
            key=lambda s: s.since,
        )
        causes.append(
            UnreachableCause(
                key=key,
                label=label,
                kind=kind if kind in ("group", "candidate", "assignee", "barred") else "none",
                department=department,
                level=level,
                sites=len({s.case_code for s in steps}),
                since=steps[0].since,
                steps=steps,
            )
        )
    listed = {item.id: (by_id[item.id], case) for item, case, _ in found}
    return sorted(causes, key=lambda c: c.since), listed


BARRED = "(did the work or has decided part of it)"


async def causes(ctx: ClientContext) -> list[UnreachableCause]:
    """Every step no one can take, by cause, the longest wait first."""
    return (await _found(ctx))[0]


class UnreachableRefusal(BaseModel):
    task_id: str
    reason: str


class UnreachableDone(BaseModel):
    done: list[str]
    """The steps given or offered."""
    refused: list[UnreachableRefusal]
    """The steps left as they were, and why."""


NOT_LISTED = "Someone can take this step now"


def _unprocessable(message: str, path: str) -> UnprocessableContent:
    return UnprocessableContent(message, errors=[FieldError(path=path, message=message)])


async def _listed(
    ctx: ClientContext, task_ids: Sequence[str]
) -> tuple[dict[str, tuple[_Out, Any]], list[UnreachableRefusal]]:
    """The given steps still out of reach; any other is refused, after checking it is one of the
    client's open steps (another client's id isn't, here: 404)."""
    listed = (await _found(ctx))[1]
    refused = []
    for task_id in dict.fromkeys(task_ids):
        if task_id not in listed:
            await ctx.operaton.get_task(task_id)  # NotFound: 404
            refused.append(UnreachableRefusal(task_id=task_id, reason=NOT_LISTED))
    return {t: listed[t] for t in dict.fromkeys(task_ids) if t in listed}, refused


async def give(
    ctx: ClientContext, task_ids: Sequence[str], to: UUID, reason: str, by: UUID, by_kind: ByKind
) -> UnreachableDone:
    """Assign each step to `to`, an active person, with a reason. A step they may not do is refused
    and named: an approval of what they submitted or approved before (#217), or an N-of-M step
    they already decided (issue 218)."""
    reason = reason.strip()
    if not reason:
        raise _unprocessable("Say why these steps go to this person", "/reason")
    async with ctx.db.connect() as conn:
        name = (
            await conn.execute(
                text(
                    "select name from app.users"
                    " where id = :id and status = 'active' and not is_system"
                ),
                {"id": to},
            )
        ).scalar_one_or_none()
    if name is None:
        raise _unprocessable("Choose someone active", "/user_id")
    listed, refused = await _listed(ctx, task_ids)
    done = []
    todo = iter(listed.items())
    for task_id, (out, case) in todo:
        try:
            key = out.task["taskDefinitionKey"]
            release = await releases.release_for_task(ctx, out.task["processDefinitionId"])
            workflow = release.workflow
            if to in await tasks._barred(ctx, workflow, key, case):
                why = (
                    f"{name} filled in, helped with or corrected this, or approved an earlier step;"
                    " someone else must approve"
                )
                if approvals.kept_apart(workflow, key) or approvals.standing_on(
                    workflow, case.flow, key
                ):  # issue 504
                    why = tasks.bar_reason(workflow, key)
                refused.append(UnreachableRefusal(task_id=task_id, reason=why))
                continue
            if (await tasks._deciders(ctx, workflow, key, case))[to]:
                refused.append(
                    UnreachableRefusal(task_id=task_id, reason=f"{name} already decided this step")
                )
                continue
            async with handovers.handing(ctx, case.id, [task_id]) as conn:
                await handovers.refuse_if_moved(ctx, out.task, out.offered)
                await handovers.hand_to_one(ctx, task_id, str(to))
                async with conn.begin():
                    await reassign.record(
                        conn,
                        _Case(case),  # type: ignore[arg-type]
                        key,
                        task_id,
                        by,
                        from_user=tasks._person_uuid(out.task.get("assignee")),
                        to_user=to,
                        kind="admin",
                        reason=reason,
                        by_kind=by_kind,
                    )
        except Conflict as e:  # submitted, or handed on, meanwhile
            refused.append(UnreachableRefusal(task_id=task_id, reason=e.detail or NOT_LISTED))
            continue
        except PoolTimeout:  # the rest would wait as long; what is done counts
            left = [task_id, *(t for t, _ in todo)]
            refused += [UnreachableRefusal(task_id=t, reason=BUSY) for t in left]
            break
        done.append(task_id)
    _log.info(
        "%d steps given, %d refused", len(done), len(refused), extra={"client": ctx.client.slug}
    )
    return UnreachableDone(done=done, refused=refused)


async def offer(
    ctx: ClientContext,
    task_ids: Sequence[str],
    department: str,
    level: int,
    by: UUID,
    by_kind: ByKind,
) -> UnreachableDone:
    """Offer each step to a team of the live release that someone holds: add its group, drop the
    groups no one holds (`org_moves.move_task`) and an assignee who left."""
    group = group_id(department, level)
    async with ctx.db.connect() as conn:
        live = await releases.active_release(conn)
        groups, _, _ = await held(conn)
    ladders = org_moves._ladders(
        org_moves._org(live.workflow if live else {}).get("departments") or []
    )
    if level not in ladders.get(department, set()):
        raise _unprocessable("Choose a department and level of the live release", "/department")
    if group not in groups:
        raise _unprocessable(
            "Nobody active has this level: give it to someone in People first", "/level"
        )
    listed, refused = await _listed(ctx, task_ids)
    done = []
    todo = iter(listed.items())
    for task_id, (out, case) in todo:
        holder = tasks._person_uuid(out.task.get("assignee"))
        try:
            async with handovers.handing(ctx, case.id, [task_id]) as conn:
                await handovers.refuse_if_moved(ctx, out.task, out.offered)
                await org_moves.move_task(ctx, task_id, [group], out.dead)
                if holder is not None:
                    await ctx.operaton.hand(task_id, None)
                async with conn.begin():
                    await reassign.record(
                        conn,
                        _Case(case),  # type: ignore[arg-type]
                        out.task["taskDefinitionKey"],
                        task_id,
                        by,
                        from_user=holder,
                        kind="admin",
                        to_group=group,
                        by_kind=by_kind,
                    )
        except Conflict as e:  # submitted, or handed on, meanwhile
            refused.append(UnreachableRefusal(task_id=task_id, reason=e.detail or NOT_LISTED))
            continue
        except PoolTimeout:  # the rest would wait as long; what is done counts
            left = [task_id, *(t for t, _ in todo)]
            refused += [UnreachableRefusal(task_id=t, reason=BUSY) for t in left]
            break
        done.append(task_id)
    return UnreachableDone(done=done, refused=refused)


@dataclass(frozen=True)
class _Case:
    """What `reassign.record` reads of a view: the case."""

    case: Any


async def announce(ctx: ClientContext) -> Counter[str]:
    """The worker's pass: one event per cause a day (`nobody_can_take`), on its longest-waiting
    step's case, for the client admins' bell and mail. Counts `nobody_can_take`."""
    # ponytail: reads the open steps each pass like the reminders do; once a day if it shows up
    found = await causes(ctx)
    counts: Counter[str] = Counter()
    if not found:
        return counts
    day = datetime.now(UTC).date().isoformat()
    async with ctx.db.connect() as conn:
        codes = await tasks._cases_by_code(conn, {c.steps[0].case_code for c in found})
    async with ctx.db.begin() as conn:
        for c in found:
            case = codes.get(c.steps[0].case_code)
            if case is None:
                continue
            payload = {"label": c.label, "steps": len(c.steps), "sites": c.sites}
            if await notifications.emit(
                conn, KIND, case.id, f"{KIND}:{c.key}:{day}", payload=payload
            ):
                counts[KIND] += 1
    return counts


KIND = "nobody_can_take"
