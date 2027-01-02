"""An approval nobody may do (issue 503).

Separation of duties (#217) keeps whoever did the work, or decided another step of the chain, from
an approval; whoever decided one instance of an N-of-M step is kept from its others (issue 218).
When that is everyone who could take an open step, its own people and whoever the flow's
`reassign` policy lets take it (issue 501), the approval's `if_all_barred` says what then:

- A role or a level: the worker offers the step to it too (`fall_back`, once a minute), and takes
  it from a barred person it was assigned to. The step's own people stay candidates, so someone who
  joins them may take it.
- `allow_with_reason`: whoever did the work decides, and the form asks why (`refusal`).
- Nothing, or the fallback is barred too: the step says why nobody can act, and it is under Needs
  attention (`zm_api.unreachable`), where a client admin gives it to someone.

Another step says itself whose doers are kept from it (`not_done_by`, issue 504). It has no
fallback: when that is everyone who could take it, it is under Needs attention too.

Someone can also become barred while they hold the step, by correcting a value of the work (issue
692). While others could do it, the worker gives an approval back to them (`_give_back`).

It is read as things stand, not kept: once someone else can do the step, the bar holds again.
"""

import logging
from collections import Counter, defaultdict
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from zm_api import (
    approvals,
    comments,
    escalate,
    handovers,
    hooks,
    notifications,
    org_moves,
    reassign,
    takeover,
    tasks,
)
from zm_api.context import ClientContext
from zm_api.errors import ApiError, Conflict
from zm_api.operaton import Json
from zm_schema import group_id, role_group
from zm_schema.approvals import approver
from zm_schema.blocks import stage_steps, tasks_in

_log = logging.getLogger(__name__)

ALLOW = "allow_with_reason"
ASK_ADMIN = "A client admin can give it to someone else, under Needs attention"
WHY = "Everyone who could approve this did the work or has decided part of it"
WHY_BACK = "Whoever held it did part of the work, so someone else must approve"
WHY_STEP = "Everyone who could do this step did one it is kept apart from"


def _fallback(approval: Mapping[str, Any]) -> str | None:
    """The candidate group of `if_all_barred`; None when it names nobody."""
    to = approval.get("if_all_barred")
    if not isinstance(to, Mapping):
        return None
    return role_group(to["role"]) if "role" in to else group_id(to["department"], to["level"])


def _groups_of(everyone: reassign.Everyone) -> dict[UUID, set[str]]:
    return {
        uid: tasks.Person(uid, levels, frozenset(roles), regions).groups
        for uid, (_, levels, roles, regions) in everyone.items()
    }


def _could(task: Json, links: list[Json], held: Mapping[UUID, set[str]]) -> set[UUID]:
    """The active people who hold the step or are among its candidates."""
    offered = {x["groupId"] for x in links if x.get("groupId")}
    named = {x["userId"] for x in links if x.get("userId")} | {task.get("assignee")}
    return {uid for uid, groups in held.items() if groups & offered or str(uid) in named}


async def _takers(
    ctx: ClientContext, workflow: Mapping[str, Any], task: Json, case: tasks.Case
) -> set[UUID]:
    """The active people the flow's `reassign` policy lets take the step, as `tasks.open_task`
    does: while nobody holds it, whoever a list of the policy names on this case, if they see the
    case. A few reads, whatever the number of people."""
    flow = tasks._flow(workflow, case.flow)
    if task.get("assignee") is not None or not (flow or {}).get("reassign"):
        return set()
    key, fields = task["taskDefinitionKey"], takeover.reads(workflow, flow)
    values = await comments._latest(ctx, case, fields) if fields else {}
    named = {
        uid
        for uid, p in (await comments._directory(ctx, case)).people.items()
        if reassign.standing(
            workflow, flow, key, p.levels, p.roles, facts=takeover.Facts(values, p.holdings)
        )
        == "takes"
    }
    return named & (await comments._mentionable_ids(ctx, case)).keys() if named else set()


async def refusal(
    ctx: ClientContext,
    user_id: UUID,
    workflow: Mapping[str, Any],
    task: Json,
    case: tasks.Case,
    editable: bool,
) -> tuple[str | None, bool]:
    """(why the step isn't theirs to do, whether it is theirs with a reason) for someone opening
    it. `editable`: it would be, by who they are; someone who only reads it is told when nobody can
    act on it."""
    key = task["taskDefinitionKey"]
    kept = await tasks._barred(ctx, workflow, key, case)
    decided = (await tasks._deciders(ctx, workflow, key, case)).keys()
    out = kept | decided
    if not out or (editable and user_id not in out):
        return None, False
    links = await ctx.operaton.identity_links(task["id"])
    could = _could(task, links, _groups_of(await reassign.people(ctx)))
    step = approvals.step_of(workflow, key)
    if could and could <= out:
        could |= await _takers(ctx, workflow, task, case)
    if step is None and could and could <= out:
        return f"{WHY_STEP}. {ASK_ADMIN}", False
    if step is not None and could and could <= out:
        if step.approval.get("if_all_barred") != ALLOW or not (could & kept) - decided:
            # given to several people, it stays with them (`_kept_from`)
            free = not task.get("assignee")
            given = free and await handovers.given_to(ctx, [task["id"]])
            to = None if given else _fallback(step.approval)
            if to is None or any(x.get("groupId") == to for x in links):
                then = ASK_ADMIN
            else:
                then = f"It goes to {escalate.group_label(workflow, to)} within a minute"
            return f"{WHY}. {then}", False
        if editable and user_id in kept and user_id not in decided:
            return None, True
    if not editable:
        return None, False
    why = tasks.bar_reason(workflow, key) if user_id in kept else tasks.ALREADY_DECIDED
    return why, False


def with_reason(form: Mapping[str, Any], key: str) -> dict[str, Any]:
    """The approval's form with its comment required, as the reason."""
    schema, comment = form["schema"], f"{key}_comment"
    asked = {
        **schema["properties"][comment],
        "title": "Reason",
        "description": "You did this work and nobody else can approve it: say why you may",
        "minLength": 1,
        "pattern": r"\S",  # not only spaces
    }
    return {
        **form,
        "schema": {
            **schema,
            "properties": {**schema["properties"], comment: asked},
            "required": [*schema.get("required", []), comment],
        },
    }


@dataclass(frozen=True)
class Stuck:
    """An open step everyone who could take it is kept from, or (`free`) only its holder is."""

    task: Json
    name: str
    case: tasks.Case
    groups: tuple[str, ...]
    """Its candidate groups."""
    people: tuple[str, ...]
    """The people it names: its holder or candidates."""
    to: str | None
    """The group its approval falls back to; None for any other step."""
    free: bool = False
    """Someone else could do it, were it not held."""

    @property
    def cause(self) -> str:
        """Its cause on Needs attention: its groups, else the people it names."""
        return "barred:" + ",".join(self.groups or self.people)


async def _apart_keys(conn: AsyncConnection) -> list[str]:
    """Every step of a release some open case runs on that is `not_done_by` another's doers, and
    those others: reopened, one is kept from the doers of the first."""
    from zm_api.lookups import CASE_STATUS_SQL, ENDING_SQL  # it reads this module's own

    rows = await conn.execute(
        text(
            # by its text first: most clients have none, and a workflow is large
            "select r.workflow from app.releases r where r.workflow::text like '%\"not_done_by\"%'"
            f" and exists (select 1 from app.cases c {CASE_STATUS_SQL}"
            # or its cleanup still runs: that has steps too
            f" where c.release_version = r.version and ({ENDING_SQL} = 'open'"
            " or cs.v like 'closing%' or cs.v like 'rejecting%'))"
        )
    )
    return sorted({key for (workflow,) in rows for f in _holders(workflow) for key in _apart_in(f)})


PEOPLE = {"from_field", "people_from_field", "manager_of", "initiator"}
"""What an approver or a performer names people by, rather than a level or a role."""


def _performer(workflow: Mapping[str, Any], key: str) -> Mapping[str, Any]:
    """Who does an ordinary step; empty for one that isn't in the workflow."""
    return next((t.get("performer") or {} for f in _holders(workflow) for t in _steps(f)
                 if t["id"] == key), {})  # fmt: skip


def _holders(workflow: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    return [*workflow["flows"], *(workflow.get("subflows") or {}).values()]


def _steps(holder: Mapping[str, Any]) -> Iterator[dict[str, Any]]:
    """The steps of a flow or sub-flow that people do, its broadcasts' too."""
    for s in holder["stages"]:
        yield from tasks_in(stage_steps(s))
    for b in holder.get("broadcasts") or []:
        yield b["step"]


def _apart_in(holder: Mapping[str, Any]) -> Iterator[str]:
    for t in _steps(holder):
        if apart := t.get("not_done_by"):
            yield t["id"]
            yield from apart


async def stuck(ctx: ClientContext, *, approvals_only: bool = False) -> list[Stuck]:
    """Every step nobody may do, but one its approval lets them decide with a reason."""
    return [s for s in await _kept_from(ctx, approvals_only) if not s.free]


async def _kept_from(ctx: ClientContext, approvals_only: bool) -> list[Stuck]:
    """`stuck`, and the steps only their holder is kept from."""
    apart: list[str] = []
    if not approvals_only:
        async with ctx.db.connect() as conn:
            apart = await _apart_keys(conn)
    found = await ctx.operaton.all_tasks({"taskDefinitionKeyLike": "%appr%"})
    found = [t for t in found if "__appr_" in t["taskDefinitionKey"]]
    if apart:
        found += await ctx.operaton.all_tasks({"taskDefinitionKeyIn": apart})
    by_id = {t["id"]: t for t in found}
    if not by_id:
        return []
    rows = await tasks._items(ctx, list(by_id.values()), None)  # steps of no case are left out
    async with ctx.db.connect() as conn:
        workflows = await tasks._workflows(conn, {c.release_version for _, c, _ in rows})
        seen = await tasks.decisions_of(conn, {c.id for _, c, _ in rows})
    held = _groups_of(await reassign.people(ctx))
    holders: dict[str, set[UUID]] = defaultdict(set)
    for uid, groups in held.items():
        for group in groups:
            holders[group].add(uid)
    out = []
    # issue 712: given to several, who may all be kept from it while others of its group aren't
    several = await handovers.given_to(ctx, [i for i, t in by_id.items() if not t.get("assignee")])
    for item, case, _ in rows:
        task, workflow = by_id[item.id], workflows[case.release_version]
        key = task["taskDefinitionKey"]
        step = approvals.step_of(workflow, key)
        if step is None and not (
            approvals.kept_apart(workflow, key) or approvals.standing_on(workflow, case.flow, key)
        ):
            continue
        kept = await tasks._barred(ctx, workflow, key, case, seen[case.id])
        decided = (await tasks._deciders(ctx, workflow, key, case, seen[case.id])).keys()
        barred = kept | decided
        holder = tasks._person_uuid(task.get("assignee"))
        # the engine is asked who it is offered to only when that could be nobody else: a level or
        # role wholly barred, or a step or chain that names people (a field or a manager)
        offers = (
            [approver(x) for x in step.approval["chain"]] if step else [_performer(workflow, key)]
        )
        picks = item.id in several or any(PEOPLE & a.keys() for a in offers)
        if not picks and holder not in barred and not any(w <= barred for w in holders.values()):
            continue
        links = await ctx.operaton.identity_links(item.id)
        could = _could(task, links, held)
        if could and could <= barred:
            could |= await _takers(ctx, workflow, task, case)
        # offered to someone else too, so it can go back to them
        free = holder in barred and bool(_could({**task, "assignee": None}, links, held) - barred)
        if not free and (not could or not could <= barred):
            continue
        approval = step.approval if step else {}
        if not free and approval.get("if_all_barred") == ALLOW and (could & kept) - decided:
            continue
        offered = tuple(sorted({x["groupId"] for x in links if x.get("groupId")}))
        named = tuple(sorted({x["userId"] for x in links if x.get("userId")}))
        # its supervisor opens it to its group again, so no fallback
        to = None if item.id in several else _fallback(approval)
        out.append(Stuck(task, item.name, case, offered, named, to, free))
    return out


async def fall_back(ctx: ClientContext) -> Counter[str]:
    """The worker's pass: offer each stuck step to its approval's fallback, and give one
    only its holder is kept from back to the others. Counts `fell_back` and `given_back`."""
    out: Counter[str] = Counter()
    for s in await _kept_from(ctx, approvals_only=True):  # no other step has a fallback
        if s.free:
            out["given_back"] += await _give_back(ctx, s)
            continue
        holder = tasks._person_uuid(s.task.get("assignee"))
        # there already, and barred too; a held case (issue 220) waits for its resume
        if s.to is None or (s.to in s.groups and holder is None) or s.task.get("suspended"):
            continue
        try:
            async with ctx.db.begin() as conn:
                await reassign.record(
                    conn,
                    s,  # type: ignore[arg-type]  # its case is all it reads
                    s.task["taskDefinitionKey"],
                    s.task["id"],
                    await hooks._system_user(conn),
                    from_user=holder,
                    kind="admin",
                    reason=WHY,
                    to_group=s.to,
                )
                await _tell(conn, s, s.to)
                # the engine last: once the step has moved, no pass comes back to write this
                now = await ctx.operaton.get_task(s.task["id"])
                if now.get("assignee") != s.task.get("assignee"):
                    raise Conflict("someone else has the step now")
                if holder is not None:
                    await ctx.operaton.hand(s.task["id"], None)
                await org_moves.move_task(ctx, s.task["id"], [s.to], [])
        except ApiError as e:  # done or taken meanwhile; the next pass reads it again
            _log.warning("a step didn't fall back: %r", e, extra={"client": ctx.client.slug})
            continue
        out["fell_back"] += 1
    return out


async def _give_back(ctx: ClientContext, s: Stuck) -> bool:
    """Release the step as its holder would (`delegation.unclaim`): they are told, and what they
    typed stays with it."""
    if s.task.get("suspended"):  # a held case (issue 220) waits for its resume
        return False
    task_id = s.task["id"]
    try:
        async with handovers.handing(ctx, s.case.id, [task_id]) as conn:
            await handovers.refuse_if_moved(ctx, s.task)
            try:
                await ctx.operaton.hand(task_id, None)
                async with conn.begin():
                    await reassign.record(
                        conn,
                        s,  # type: ignore[arg-type]  # its case is all it reads
                        s.task["taskDefinitionKey"],
                        task_id,
                        await hooks._system_user(conn),
                        from_user=tasks._person_uuid(reassign._holder(s.task)),
                        kind="unclaim",
                        reason=WHY_BACK,
                        to_group=",".join(
                            s.groups or [p for p in s.people if p != s.task.get("assignee")]
                        )
                        or None,
                    )
            except BaseException:  # theirs again, or no later pass would find it to write this
                try:
                    await ctx.operaton.restore_holder(s.task)
                except Exception:
                    _log.exception("couldn't give task %s back to its holder", task_id)
                raise
    except ApiError as e:  # submitted or handed on meanwhile; the next pass reads it again
        _log.warning("a step wasn't given back: %r", e, extra={"client": ctx.client.slug})
        return False
    return True


async def _tell(conn: AsyncConnection, s: Stuck, to: str) -> None:
    """A `task_assigned` for the fallback's people, unless the step's own is still to come: that
    one reads the candidates as they are then."""
    task_id = s.task["id"]
    told = await conn.execute(
        text("select 1 from app.events where dedupe = :d"), {"d": f"task_assigned:{task_id}"}
    )
    if told.first() is not None:
        await notifications.emit(
            conn,
            "task_assigned",
            s.case.id,
            f"task_assigned:{task_id}:{to}",
            task_id=task_id,
            task_key=s.task["taskDefinitionKey"],
            payload={"group": to, "name": s.name},
        )
