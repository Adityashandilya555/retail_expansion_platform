"""Reassign a step assigned from a `user` field (#186): a wrong pick, or a person deactivated since.

A step with `performer: {from_field: <field>}` goes to whoever the field holds (the compiled
`operaton:assignee="${<field>}"`). Whoever the flow's policy lets may hand the open step to someone
else the field could have picked (its `pick_from`, else `tasks.pickable_department`).

Exactly the picked steps move (issue 499): the one that was opened and any `others`, of this case
or another, each checked on its own. If one of them can't move, nothing does and the answer names
it; one the person may not see is a 404 that names nothing. The holder's other steps stay, and so
does the field, unless `later_steps` is asked for: then the field also changes to that person on
every running instance of the case and in the case's values, so the steps it assigns from now on
follow. That takes level 2 in every department whose steps the field assigns, and being named by
each list that covers one of them (`changes_the_field`): a Management L2 handing off `fc_actuals`
never changes who does the Project steps.

The case's activity records each moved step: who reassigned it, from whom and to whom
(`app.task_reassignments`, vault migration 0015); its new holder gets a notice of each, and so does
whoever held it (issue 500). The field's new value is a case value without a submission, like the
start form's: a field placed on
the start form shows the person it names now. Operaton is called as the service account. A case's
steps move first (one completed meanwhile fails there, before anything else changed), then the
variables, then the rows; a failure after the first change puts the engine back as the case's rows
still have it, so the two never disagree. Several cases move one after the other, each whole or not
at all: the opened step's first, whose failure stops everything; a later one that fails is reported
(`Reassigned.not_moved`) and the cases already moved stay moved.

Who may reassign (#232) is the flow's `reassign` policy (`zm_api.takeover`: also who may see,
take and release a step, with exceptions per stage or step, issue 501), by default a member of the
stage's department above the step's level, with a reason. Whoever a list names may also hand the
step to themselves, for that step only. It covers any open step of the department, not
only one assigned from a field: a group's or role's step goes to a person who could do it
(`set_assignee`), or back to its group (`set_assignee(null)`). So does a field's step with a
`fallback` when the field was empty: the fallback's group has it (issue 488). Takes, releases and
a leaver's steps are recorded in the same table (`kind`).

A step may go to several people (issue 712): nobody holds it, only they are offered it, by name,
and the first to take it has it. Who it was offered to before is noted on the task
(`handovers.GIVEN`), so a supervisor can open it to its group again.
"""

import asyncio
import logging
import time
from collections import Counter
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Collection,
    Iterable,
    Mapping,
    Sequence,
)
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass, replace
from dataclasses import field as dataclass_field
from datetime import UTC, date, datetime
from typing import TYPE_CHECKING, Any, Literal
from uuid import UUID
from weakref import WeakKeyDictionary

from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.exc import TimeoutError as PoolTimeout
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from zm_api import approvals, notifications, scope, takeover, tasks
from zm_api.context import ClientContext
from zm_api.errors import (
    ApiError,
    Conflict,
    FieldError,
    Forbidden,
    NotFound,
    UnprocessableContent,
)
from zm_schema import approvals as policy
from zm_schema import group_id, role_group

if TYPE_CHECKING:
    from zm_api.handovers import Offer  # it reads this module

_log = logging.getLogger(__name__)
NO_GROUP = "This step is assigned from a person field, so it has no group"
NOBODY_ELSE = "Nobody else is offered this step, so releasing it would leave it with no one"
ONE_FIELD = "The later steps can go to one person only"
GONE = "One of the picked steps isn't there any more. Nothing was moved."
NOT_LATER = "You can't change who gets the later steps from this person field"
ONE_EACH = "One person can decide only one of this step's approvals"
LOCK_WAIT = 10.0
"""Seconds to wait for someone else's change of the same case: as long as one engine call may take
(`OperatonClient`'s timeout)."""
AT_ONCE = 3
"""Changes of a client's cases at the same time, in each API process (issue 747). Each keeps one of
the vault's `VAULT_POOL` connections while the engine answers: the others stay free for everyone
else. Raise it with the engine's own pool (`infra/operaton/default.yml`)."""
TURN_WAIT = 240.0
"""Seconds to wait in that line, then 503: Railway ends a request after 5 minutes without an answer,
and whoever got an error must not have their change made later.
shortcut: counted for each case, and work on many cases can outlast it; one deadline for the whole
request when that happens (issue 747, part 2)."""
SUBMIT_IN_LINE = 20.0
"""The same for a submit: the page waits 30 seconds (`ANSWER_MS`) and then sends it again with its
key, and one that nobody waits for any more only keeps the others waiting."""
_turns: WeakKeyDictionary[AsyncEngine, asyncio.Semaphore] = WeakKeyDictionary()
_saves: WeakKeyDictionary[AsyncEngine, asyncio.Semaphore] = WeakKeyDictionary()
"""One more for saving a submit, which hardly ever asks the engine: it waits for no sending."""


BUSY = "case_busy"
"""The page that gets it with a 409 sends the same again by itself (`untilAnswered.ts`)."""


class Busy(Conflict):
    """Someone else held the case's lock for all of `LOCK_WAIT`: nothing was changed."""

    def __init__(self) -> None:
        super().__init__(
            "Someone else is changing this case right now. Try again in a moment", code=BUSY
        )


def assigned_from(flow: Mapping[str, Any], task_def_key: str) -> str | None:
    """The `user` field a step of `flow` is assigned from, or None (a group's step, an approval,
    the initiator's)."""
    for t in tasks._flow_tasks(flow):
        if t["id"] == task_def_key:
            return t["performer"].get("from_field")
    return None


def _group(to: Mapping[str, Any]) -> str:
    """The candidate group of a `fallback`, as the compiler names it."""
    return role_group(to["role"]) if "role" in to else group_id(to["department"], to["level"])


def field_departments(
    workflow: Mapping[str, Any], flow: Mapping[str, Any], field: str
) -> set[str | None]:
    """The departments of the stages holding the steps `field` assigns."""
    return {
        (tasks.stage_of(workflow, t["id"]) or {}).get("department")
        for t in tasks._flow_tasks(flow)
        if t["performer"].get("from_field") == field
    }


def changes_the_field(
    workflow: Mapping[str, Any],
    flow: Mapping[str, Any],
    field: str,
    levels: Mapping[str, int],
    roles: Iterable[str] = (),
    facts: takeover.Facts = takeover.NOTHING,
) -> bool:
    """True if a user with `levels` and `roles` may change who the field names for the whole case
    (`later_steps`): they are level 2 in every department whose steps it assigns, and any list of
    the flow's policy that covers one of those steps names them (issue 499)."""
    if not all(levels.get(d or "", 0) >= 2 for d in field_departments(workflow, flow, field)):
        return False
    held = set(roles)
    for t in tasks._flow_tasks(flow):
        stage = tasks.stage_of(workflow, t["id"])
        if t["performer"].get("from_field") != field or stage is None:
            continue
        by = takeover.by_of(flow, stage, t["id"])
        if isinstance(by, list) and not takeover.named(workflow, by, levels, held, facts):
            return False
    return True


async def _may_change(ctx: ClientContext, view: tasks.TaskView, field: str) -> bool:
    """`changes_the_field` for the viewer of an open task."""
    workflow, me = view.release.workflow, view.me
    flow = tasks._flow(workflow, view.case.flow)
    if flow is None:
        return False
    known = await facts(ctx, me.id, workflow, flow, view.case.id)
    return changes_the_field(workflow, flow, field, me.levels, me.roles, known)


def _step_def(flow: Mapping[str, Any], task_def_key: str) -> dict[str, Any] | None:
    base = task_def_key.split("__appr_", 1)[0]
    return next((t for t in tasks._flow_tasks(flow) if t["id"] == base), None)


def step_settings(flow: Mapping[str, Any] | None, task_def_key: str) -> dict[str, Any]:
    """The step's definition, a broadcast's step (issue 248) included, an approval step's being
    the task it approves; {} without one."""
    if flow is None:
        return {}
    sent = (b["step"] for b in flow.get("broadcasts") or [])
    return _step_def(flow, task_def_key) or next((s for s in sent if s["id"] == task_def_key), {})


def _performer(
    workflow: Mapping[str, Any], flow: Mapping[str, Any], task_def_key: str
) -> dict[str, Any] | None:
    """The `{department, level}` a step names: its performer's, or an approval step's chain link.
    None for a field, role or initiator step."""
    step = approvals.step_of(workflow, task_def_key)
    if step is not None:  # a relative or field approver (#217) names no level: None
        return policy.dept_level(step.approval["chain"][step.ids.index(task_def_key)])
    found = _step_def(flow, task_def_key)
    performer = found["performer"] if found else {}
    return performer if "department" in performer else None


def step_level(
    workflow: Mapping[str, Any],
    flow: Mapping[str, Any],
    task_def_key: str,
    holder_levels: Mapping[str, int] | None = None,
) -> int:
    """The step's level: a level step's own; for a field, role or initiator step, the current
    assignee's level in the stage's department, or 1 when nobody holds it or they aren't a
    member."""
    performer = _performer(workflow, flow, task_def_key)
    if performer is not None:
        return int(performer["level"])
    department = (tasks.stage_of(workflow, task_def_key) or {}).get("department", "")
    return (holder_levels or {}).get(department) or 1


def policy_of(flow: Mapping[str, Any] | None) -> tuple[Any, bool]:
    """The flow's `reassign` policy as `(by, reason_required)`; unset: `level_above`, required."""
    found = (flow or {}).get("reassign") or {}
    return found.get("by", "level_above"), found.get("reason_required", True)


def reason_required(flow: Mapping[str, Any] | None) -> bool:
    return policy_of(flow)[1]


def holder_gives(
    workflow: Mapping[str, Any], flow: Mapping[str, Any] | None, task_def_key: str
) -> bool:
    """Whether the flow lets whoever holds the step give it away (issue 712). A step outside every
    stage (an escalation) has no policy."""
    policy = (flow or {}).get("reassign") or {}
    return bool(policy.get("holder")) and tasks.stage_of(workflow, task_def_key) is not None


def may_reassign(
    workflow: Mapping[str, Any],
    flow: Mapping[str, Any] | None,
    task_def_key: str,
    levels: Mapping[str, int],
    roles: Iterable[str] = (),
    holder_levels: Mapping[str, int] | None = None,
    facts: takeover.Facts = takeover.NOTHING,
) -> bool:
    """True if a user with `levels` and `roles` may reassign or release this open step of any
    kind (Decision 1 of #232): the flow's policy, or its exception for the step (issue 501).
    `level_above`: a member of the stage's department above the step's level; `same_or_above`: at
    its level or above; a list: any entry met (a level entry as `repair.may_repair`, a role entry
    by holding the role) on a case with these `facts`. Client admins and owners pass only by being
    named."""
    stage = tasks.stage_of(workflow, task_def_key)
    if flow is None or stage is None:
        return False
    by = takeover.by_of(flow, stage, task_def_key)
    if isinstance(by, list):
        return takeover.named(workflow, by, levels, set(roles), facts)
    mine = levels.get(stage["department"], 0)
    if by == "level_above":
        return mine > step_level(workflow, flow, task_def_key, holder_levels)
    if by == "same_or_above":
        return mine >= step_level(workflow, flow, task_def_key, holder_levels)
    return False


def standing(
    workflow: Mapping[str, Any],
    flow: Mapping[str, Any] | None,
    task_def_key: str,
    levels: Mapping[str, int],
    roles: Iterable[str] = (),
    holder_levels: Mapping[str, int] | None = None,
    facts: takeover.Facts = takeover.NOTHING,
) -> takeover.Standing | None:
    """What the policy gives the user on an open step that isn't theirs (issue 501); None: the
    default, level 2 and above of its department. A step outside every stage (an escalation) has
    no policy."""
    stage = tasks.stage_of(workflow, task_def_key)
    if flow is None or stage is None:
        return None
    by = takeover.by_of(flow, stage, task_def_key)
    if by == "level_above":
        return None
    may = may_reassign(workflow, flow, task_def_key, levels, roles, holder_levels, facts)
    if isinstance(by, list):
        return "takes" if may else "refused"
    return "reads" if may else None


async def facts(
    ctx: ClientContext,
    user_id: UUID,
    workflow: Mapping[str, Any],
    flow: Mapping[str, Any] | None,
    case_id: UUID,
) -> takeover.Facts:
    """What the flow's policy reads of the case and of the person: no query when it reads none."""
    fields = takeover.reads(workflow, flow)
    if not fields:
        return takeover.NOTHING
    async with ctx.db.connect() as conn:
        return takeover.Facts(
            await tasks.latest_values(conn, case_id, sorted(fields)),
            await scope.holdings(conn, user_id),
        )


async def _memberships(ctx: ClientContext, user_id: UUID) -> dict[str, int]:
    async with ctx.db.connect() as conn:
        rows = await conn.execute(
            text("select department, level from app.memberships where user_id = :id"),
            {"id": user_id},
        )
        return {r.department: r.level for r in rows}


async def _read(
    ctx: ClientContext,
    me: tasks.Person,
    workflow: Mapping[str, Any],
    flow: Mapping[str, Any] | None,
    task: Mapping[str, Any],
    case_id: UUID,
) -> tuple[dict[str, int] | None, takeover.Facts]:
    """The holder's levels, read only when the step's level depends on them, and the facts."""
    holder, held = _uuid(task.get("assignee")), None
    key = task["taskDefinitionKey"]
    if flow is not None and holder is not None and _performer(workflow, flow, key) is None:
        held = await _memberships(ctx, holder)
    if not takeover.reads(workflow, flow):
        return held, takeover.NOTHING
    return held, await facts(ctx, me.id, workflow, flow, case_id)


async def supervises(
    ctx: ClientContext, view: tasks.TaskView, me: tasks.Person | None = None
) -> bool:
    """`may_reassign` for the viewer of an open task; `me`: them, read again since."""
    workflow, me = view.release.workflow, me or view.me
    flow = tasks._flow(workflow, view.case.flow)
    held, known = await _read(ctx, me, workflow, flow, view.task, view.case.id)
    key = view.task["taskDefinitionKey"]
    return may_reassign(workflow, flow, key, me.levels, me.roles, held, known)


async def standing_on(
    ctx: ClientContext,
    me: tasks.Person,
    workflow: Mapping[str, Any],
    task: Mapping[str, Any],
    case: tasks.Case,
) -> takeover.Standing | None:
    """`standing` of `me` on an open task of `case`."""
    flow = tasks._flow(workflow, case.flow)
    if not (flow or {}).get("reassign"):
        return None
    held, known = await _read(ctx, me, workflow, flow, task, case.id)
    key = task["taskDefinitionKey"]
    return standing(workflow, flow, key, me.levels, me.roles, held, known)


async def groups_of(ctx: ClientContext, task_id: str) -> list[str]:
    """The candidate groups of an open task, sorted."""
    links = await ctx.operaton.identity_links(task_id)
    return sorted({link["groupId"] for link in links if link.get("groupId")})


async def own_groups(ctx: ClientContext, task_id: str) -> list[str]:
    """`groups_of`, with those the step had before it was given to several people (issue 712)."""
    from zm_api import handovers  # it reads this module

    links = await handovers.links_of(ctx, task_id)
    first = await handovers.first_of(ctx, task_id) if links["userId"] else None
    return sorted(links["groupId"] | (first.links["groupId"] if first else set()))


async def _named_before(ctx: ClientContext, task_id: str) -> list[str]:
    """The active people a step without a group was offered to by name, before a supervisor gave it
    to several others (issue 712)."""
    from zm_api import handovers  # it reads this module

    first = await handovers.first_of(ctx, task_id)
    if first is None:
        return []
    return sorted(first.links["userId"] & {str(uid) for uid in await people(ctx)})


async def kept_from(ctx: ClientContext, view: tasks.TaskView) -> set[UUID]:
    """Who may not do the open step: separation of duties, and whoever decided another of its
    approvals."""
    key = view.task["taskDefinitionKey"]
    decided = await tasks._deciders(ctx, view.release.workflow, key, view.case)
    return await tasks.barred_approvers(ctx, view) | set(decided)


async def goes_back_to(
    ctx: ClientContext, task_id: str, but: Callable[[], Awaitable[Collection[UUID]]]
) -> tuple[str, bool] | None:
    """Who may take the step once it is released: its groups, else the active people it is offered
    to by name (issue 712), comma-joined for `record`; None: nobody. `but`: who can't do it,
    read only for a step offered by name.
    True: none of the several it was given to can, so it is to be offered as before
    (`handovers.offer_as_before`)."""
    from zm_api import handovers  # it reads this module

    links = await handovers.links_of(ctx, task_id)
    if links["groupId"] or not links["userId"]:
        found = ",".join(sorted(links["groupId"]))
        return (found, False) if found else None
    kept = await but()
    able = {str(uid) for uid in await people(ctx) if uid not in kept}
    if named := links["userId"] & able:
        return ",".join(sorted(named)), False
    first = await handovers.first_of(ctx, task_id)
    before = first and (first.links["groupId"] or first.links["userId"] & able)
    return (",".join(sorted(before)), True) if before else None


Everyone = dict[UUID, tuple[tasks.Candidate, dict[str, int], set[str], dict[str, str]]]
"""Each active person: who, their levels, their roles and their regions by department."""


async def people(ctx: ClientContext) -> Everyone:
    """Every active person with their levels, roles (those of whoever they cover today too, as
    `tasks.person`) and regions (issue 256), by name."""
    async with ctx.db.connect() as conn:
        rows = (
            await conn.execute(
                text(
                    "select u.id, u.name, u.email, m.department, m.level, m.region, h.role"
                    " from app.users u"
                    " left join app.memberships m on m.user_id = u.id"
                    " left join app.role_holders h on h.user_id = u.id or h.user_id in"
                    " (select a.user_id from app.away a join app.users p on p.id = a.user_id"
                    " and p.status = 'active' where a.cover = u.id"
                    " and current_date between a.starts_on and a.ends_on)"
                    " where u.status = 'active' and not u.is_system order by u.name, u.email"
                )
            )
        ).all()
    found: Everyone = {}
    for r in rows:
        _, levels, roles, regions = found.setdefault(
            r.id, (tasks.Candidate(str(r.id), r.name, str(r.email)), {}, set(), {})
        )
        if r.department is not None:
            levels[r.department] = r.level
            if r.region:
                regions[r.department] = r.region
        if r.role is not None:
            roles.add(r.role)
    return found


async def eligible(
    ctx: ClientContext, task_id: str, department: str | None
) -> list[tasks.Candidate]:
    """Who could do an open step that isn't assigned from a field: the active people in one of
    its candidate groups, or, for a step with none (the initiator's), the members of its stage's
    department. By name."""
    groups = set(await own_groups(ctx, task_id))
    return [
        who
        for uid, (who, levels, roles, regions) in (await people(ctx)).items()
        if (tasks.Person(uid, levels, frozenset(roles), regions).groups & groups)
        or (not groups and department in levels)
    ]


@dataclass(frozen=True)
class Reassignable:
    view: tasks.TaskView
    field: str | None
    """The person field the step is assigned from; None for a group's, role's or initiator's."""
    pickable: tasks.Pickable
    taking: str | None = None
    """The viewer's own id, when they may be picked only because the policy names them (issue
    501): the step alone becomes theirs, never the field's value."""
    holding: bool = False
    """They may give it away only because they hold it (issue 712): to people, and it alone."""
    settled: bool = False
    """It is `to`'s already and the viewer doesn't supervise it: who else may take it stays."""


async def _with_me(
    ctx: ClientContext, view: tasks.TaskView, able: list[tasks.Candidate], barred: set[str]
) -> tuple[list[tasks.Candidate], str | None]:
    """`able` with the viewer first, and their id, when a list of the policy names them and they
    aren't among them (issue 501): taking the step over is reassigning it to oneself. Never
    someone barred from the step, or who already decided it for another of its approvers. Whoever
    holds it already stays among them, so the same request again is no error."""
    workflow, me, key = view.release.workflow, view.me, view.task["taskDefinitionKey"]
    if not (tasks._flow(workflow, view.case.flow) or {}).get("reassign"):
        return able, None
    mine = str(me.id)
    if mine in barred or any(p.id == mine for p in able):
        return able, None
    if view.task.get("assignee") != mine:
        if await standing_on(ctx, me, workflow, view.task, view.case) != "takes":
            return able, None
        if me.id in await tasks._deciders(ctx, workflow, key, view.case):
            return able, None
    found = (await people(ctx)).get(me.id)
    return ([found[0], *able], mine) if found else (able, None)


async def reassignable(
    ctx: ClientContext, user_id: UUID, task_id: str, to: UUID | None = None
) -> Reassignable:
    """The open step and who it may go to. 404 if the user can't see it (as opening it would
    be), 403 unless the flow's policy lets them reassign it, or give away what they hold. `to` is
    who it is being handed to: a step the engine already moved there (a retry of a cut-short
    reassignment) is no error, and only for a supervisor does it change anything."""
    view = await tasks.open_task(ctx, user_id, task_id)
    workflow = view.release.workflow
    flow = tasks._flow(workflow, view.case.flow)
    key = view.task["taskDefinitionKey"]
    supervising = await supervises(ctx, view)
    # `_holder`: a colleague only asked to help doesn't have it
    settled = not supervising and to is not None and _holder(view.task) == str(to)
    holding = (
        not supervising and _holder(view.task) == str(user_id) and holder_gives(workflow, flow, key)
    )
    if flow is None or not (supervising or settled or holding):
        raise Forbidden("You can't reassign this step")
    field = assigned_from(flow, key)
    stage = tasks.stage_of(workflow, key) or {}
    # separation of duties (#217): whoever may not approve the step is not offered it
    barred = {str(u) for u in await tasks.barred_approvers(ctx, view)}
    if (
        field is not None and field in view.hidden
    ):  # who holds it is that field's value (this release's rules or the active one's)
        raise Forbidden(
            "A field you can't see decides who does this step, so you can't reassign it"
        )
    if field is not None and (back := step_settings(flow, key)["performer"].get("fallback")):
        # the field was empty, so its fallback's group has the step (issue 488)
        if _group(back) in await own_groups(ctx, task_id):
            field = None
    if field is None:
        names = {d["key"]: d["name"] for d in workflow["org"]["departments"]}
        department = stage.get("department")
        able = [p for p in await eligible(ctx, task_id, department) if p.id not in barred]
        able, taking = await _with_me(ctx, view, able, barred)
        return Reassignable(
            view,
            None,
            tasks.Pickable(names.get(department or "", department), able),
            taking,
            holding,
            settled,
        )
    # by the field's own limit (issue 508): the step goes to whom the field could have named
    limit = workflow.get("fields", {}).get(field, {}).get("pick_from")
    rule = {"x-zm-pick-from": limit} if limit else {}
    form = {"schema": {"properties": {field: {"x-zm-type": "user", **rule}}}}
    listed = await tasks._people_on(ctx, workflow, flow, form, field, {}, view.case.id)
    able, taking = await _with_me(
        ctx, view, [p for p in listed.people if p.id not in barred], barred
    )
    return Reassignable(view, field, replace(listed, people=able), taking, holding, settled)


@dataclass(frozen=True)
class NotMoved:
    """A picked step whose case failed after another case's steps had moved (issue 499)."""

    task_id: str
    name: str
    case_code: str
    reason: str


@dataclass(frozen=True)
class Reassigned:
    task_id: str
    assignee: str | None
    """None: it went back to its group."""
    assignee_name: str | None
    moved: list[str] = dataclass_field(default_factory=list)
    """Every picked step that is now theirs, the opened one first."""
    not_moved: list[NotMoved] = dataclass_field(default_factory=list)
    offered_to: list[str] = dataclass_field(default_factory=list)
    """The names of the several people it was given to (issue 712)."""


@dataclass(frozen=True)
class _Move:
    """One picked step, checked: it may go to that person, or back to its group."""

    view: tasks.TaskView
    field: str | None
    """The person field it is assigned from."""
    picked: tasks.Candidate | None
    """None: it goes to its group, or to `several`."""
    several: tuple[tasks.Candidate, ...] = ()
    group: str | None = None
    """The group it goes back to (comma-joined)."""
    later: bool = False
    """The field changes too, so the later steps follow."""
    holding: bool = False
    settled: bool = False
    """Both as `Reassignable` has them."""


async def reassign(
    ctx: ClientContext,
    by: UUID,
    task_id: str,
    to: UUID | None,
    *,
    to_group: bool = False,
    reason: str | None = None,
    others: Sequence[str] = (),
    later_steps: bool = False,
    several: Sequence[UUID] = (),
) -> Reassigned:
    """Hand the open step, and the `others` picked with it, to `to`, who must be someone who could
    do each (else 422), or, with `to_group`, back to their groups (a step assigned from a field has
    none: 409). Only these steps move; `later_steps` also changes the person fields they are
    assigned from. The reason is required unless every flow's policy says otherwise (422).
    `several`, instead of `to`: whoever of them takes it first has it (issue 712)."""
    if later_steps and to_group:
        raise _invalid("/later_steps", "Later steps go to a person, not to a group")
    them = list(dict.fromkeys(several))
    if len(them) == 1:
        to, them = them[0], []
    if later_steps and them:
        raise _invalid("/later_steps", ONE_FIELD)
    moves = await _checked(
        ctx, by, list(dict.fromkeys([task_id, *others])), to, to_group, later_steps, them
    )
    why = (reason or "").strip() or None
    if why is None and any(
        reason_required(tasks._flow(m.view.release.workflow, m.view.case.flow)) for m in moves
    ):
        raise UnprocessableContent(
            "A reason is needed",
            errors=[FieldError(path="/reason", message="Say why this step is moving")],
        )
    by_case: dict[UUID, list[_Move]] = {}
    for m in moves:
        by_case.setdefault(m.view.case.id, []).append(m)
    moved: list[str] = []
    left: list[NotMoved] = []
    down = False
    for group in by_case.values():
        if down:
            left += _left(group, "Not tried, because an earlier case failed")
            continue
        try:
            await _move_case(ctx, group, to, by, why)
        except Exception as e:
            if not moved:  # the opened step's own case: nothing moved, so it is simply an error
                raise
            down = not isinstance(e, ApiError) or e.status >= 500
            if down:
                _log.exception("reassign: case %s failed after others moved", group[0].view.case.id)
            why_not = e.detail if isinstance(e, ApiError) else None
            if isinstance(e, NotFound):  # completed since it was checked
                why_not = "It isn't open any more"
            left += _left(group, why_not or "Something went wrong")
        else:
            moved += [m.view.task["id"] for m in group]
    picked = moves[0].picked
    return Reassigned(
        task_id,
        picked.id if picked else None,
        picked.name if picked else None,
        moved,
        left,
        [p.name for p in moves[0].several],
    )


def _invalid(path: str, message: str) -> UnprocessableContent:
    return UnprocessableContent(message, errors=[FieldError(path=path, message=message)])


def _named(view: tasks.TaskView) -> str:
    """The step in words, with its item inside a for-each block."""
    return f"{view.item.name} · {view.item.item}" if view.item.item else view.item.name


def _left(group: list[_Move], reason: str) -> list[NotMoved]:
    return [
        NotMoved(m.view.task["id"], _named(m.view), m.view.case.code, reason.rstrip("."))
        for m in group
    ]


async def _checked(
    ctx: ClientContext,
    by: UUID,
    ids: list[str],
    to: UUID | None,
    to_group: bool,
    later_steps: bool,
    several: Sequence[UUID] = (),
) -> list[_Move]:
    """Every picked step, each checked against its own case's release and policy before any moves
    (issue 499). One alone answers as it is refused. Of several, one the person can't see is a 404
    that doesn't say which, and the others that can't move are all named in one 422."""
    moves: list[_Move] = []
    refused: list[FieldError] = []
    once: set[tuple[UUID, str]] = set()
    for i, task_id in enumerate(ids):
        try:
            move = await _check(ctx, by, task_id, to, to_group, later_steps, several)
            key = move.view.task["taskDefinitionKey"]
            if to is not None and _counted(move.view.release.workflow, key):
                if (move.view.case.id, key) in once:
                    raise _invalid("/user_id", ONE_EACH)
                once.add((move.view.case.id, key))
            moves.append(move)
        except NotFound:
            if len(ids) == 1:
                raise
            raise NotFound(GONE) from None
        except (Forbidden, Conflict, UnprocessableContent) as e:
            if len(ids) == 1:
                raise
            try:
                view = await tasks.open_task(ctx, by, task_id)
            except NotFound:
                raise NotFound(GONE) from None
            why = (e.detail or "It can't move").rstrip(".")
            message = f"{_named(view)} on {view.case.code}: {why}"
            refused.append(FieldError(path=f"/task_ids/{i - 1}" if i else "", message=message))
    if refused:
        raise UnprocessableContent(
            "Nothing was moved. " + ". ".join(r.message for r in refused) + ".", errors=refused
        )
    if len(moves) > 1 and any(m.holding for m in moves):
        raise Forbidden("You can give away only one step at a time")
    counted = Counter(
        (m.view.case.id, key)
        for m in moves
        for key in [m.view.task["taskDefinitionKey"]]
        if m.several and _counted(m.view.release.workflow, key)
    )
    if any(n > len(several) for n in counted.values()):  # one of them would be nobody's
        raise _invalid("/user_ids", ONE_EACH)
    if later_steps and all(m.field is None for m in moves):
        raise _invalid("/later_steps", "No picked step is assigned from a person field")
    return moves


def _counted(workflow: Mapping[str, Any], key: str) -> bool:
    """Whether the step is an approval several people decide, one instance each (issue 218)."""
    step = approvals.step_of(workflow, key)
    return step is not None and policy.mode(step.approval["chain"][step.ids.index(key)]) != "one"


async def _refuse_kept(
    ctx: ClientContext, view: tasks.TaskView, chosen: Sequence[UUID], several: bool
) -> None:
    """422 when separation of duties keeps one of `chosen` from the step, or they decided another
    of its approvals."""
    workflow, key = view.release.workflow, view.task["taskDefinitionKey"]
    barred = await tasks.barred_approvers(ctx, view)
    decided = await tasks._deciders(ctx, workflow, key, view.case)
    for i, who in enumerate(chosen):
        path = f"/user_ids/{i}" if several else "/user_id"
        if who in barred:
            raise _invalid(path, tasks.bar_reason(workflow, key))
        if who in decided:
            raise _invalid(path, ONE_EACH)


async def _check(
    ctx: ClientContext,
    by: UUID,
    task_id: str,
    to: UUID | None,
    to_group: bool,
    later_steps: bool,
    several: Sequence[UUID] = (),
) -> _Move:
    """One picked step: the policy, separation of duties and whether `to`, or each of `several`,
    could do it."""
    found = await reassignable(ctx, by, task_id, None if to_group else to)
    view, name = found.view, found.field
    if to_group and found.holding:
        raise Forbidden("Only a supervisor can send this step to its group. You can release it")
    if to_group:
        if name is not None:
            raise Conflict(NO_GROUP)
        group = (
            ",".join(await own_groups(ctx, task_id) or await _named_before(ctx, task_id)) or None
        )
        if group is None:  # an approver from a field (#217) has none either
            raise Conflict(NO_GROUP)
        return _Move(view, None, None, group=group)
    able = {p.id: p for p in found.pickable.people}
    await _refuse_kept(ctx, view, several or [to] if to or several else [], bool(several))
    chosen: list[tasks.Candidate] = []
    for i, who in enumerate(several or [to]):
        path = f"/user_ids/{i}" if several else "/user_id"
        if (picked := able.get(str(who))) is None:
            raise UnprocessableContent(
                "This person can't take this step",
                errors=[FieldError(path=path, message="Not someone this step can be assigned to")],
            )
        chosen.append(picked)
    if several:
        return _Move(view, name, None, tuple(chosen), holding=found.holding)
    # someone picked only because the policy names them (issue 501) is no value of the field
    later = later_steps and name is not None
    if later and (
        found.holding or found.taking == str(to) or not await _may_change(ctx, view, name or "")
    ):
        raise Forbidden(NOT_LATER)
    return _Move(view, name, chosen[0], later=later, holding=found.holding, settled=found.settled)


async def _move_case(
    ctx: ClientContext, moves: list[_Move], to: UUID | None, by: UUID, reason: str | None
) -> None:
    """Move the picked steps of one case, all of them or, undone, none."""
    from zm_api import handovers  # it reads this module

    ids = [m.view.task["id"] for m in moves]
    async with handovers.handing(ctx, moves[0].view.case.id, ids) as held:
        done = _Done()
        try:
            await _reassign(ctx, held, moves, to, by, done, reason)
        except BaseException:
            await _undo(ctx, done)
            raise


@asynccontextmanager
async def moving(
    ctx: ClientContext,
    case_id: UUID,
    up_to: float | None = None,
    *,
    on: AsyncConnection | None = None,
    in_line: float | None = None,
    saving: bool = False,
) -> AsyncIterator[AsyncConnection]:
    """One change of who holds a case's steps, or submission of one, at a time: two at once would
    split its steps between people, or submit one just handed on (issue 506). Whoever waits holds no
    connection meanwhile, or a few on one slow case would starve the client's pool. A session-level
    lock on a connection of its own, which also reads and writes the rows (a second
    pooled connection could starve the pool), so no transaction is open while the engine is called
    (a transaction-scoped lock would hold one across every HTTP call). `Busy` (409) after
    `LOCK_WAIT`, or `up_to` seconds: the lock is held across engine calls, and an engine that hangs
    would hang everyone else on the case too. `on`: the connection the caller holds already, for
    another lock: this one is taken on it too, and not on a second (#749), and its open transaction
    goes on. Without it, `AT_ONCE` of a client's run at once and the others wait in line, up to
    `TURN_WAIT`, or `in_line` seconds: that is no wait for the case. `saving`: in the line of those
    that only save (`_saves`)."""
    lock = f"zm_reassign:{case_id}"
    wait, until = 0.02, time.monotonic() + (LOCK_WAIT if up_to is None else up_to)
    while on is not None:
        if await _try_lock(on, lock):
            try:
                async with on.begin_nested():  # a statement that fails leaves the unlock possible
                    yield on
            finally:
                await _unlock(on, lock)
            return
        if time.monotonic() >= until:
            raise Busy
        await asyncio.sleep(wait)
        wait = min(wait * 2, 0.25)
    last = time.monotonic() + (TURN_WAIT if in_line is None else in_line)
    while True:
        asked = time.monotonic()
        # given back between two tries, so those waiting for one busy case hold up no other
        async with _turn(ctx.db, last - asked, saving), ctx.db.connect() as held:
            until += time.monotonic() - asked
            got = await _try_lock(held, lock)
            await held.commit()  # the lock outlives the transaction that took it
            if got:
                try:
                    yield held
                finally:
                    await held.rollback()  # whatever a failed statement left open first
                    await _unlock(held, lock)
                    await held.commit()
                return
        if time.monotonic() >= until:
            raise Busy
        await asyncio.sleep(wait)
        wait = min(wait * 2, 0.25)


def _line(db: AsyncEngine, saving: bool = False) -> asyncio.Semaphore:
    if saving:
        return _saves.setdefault(db, asyncio.Semaphore(1))
    return _turns.setdefault(db, asyncio.Semaphore(AT_ONCE))


def full(ctx: ClientContext) -> bool:
    """Whether a change of a case would wait in line now."""
    return _line(ctx.db).locked()


def turn(ctx: ClientContext) -> AbstractAsyncContextManager[None]:
    """A turn for a change of a case that takes another lock than `moving`'s."""
    return _turn(ctx.db, TURN_WAIT, False)


@asynccontextmanager
async def _turn(db: AsyncEngine, up_to: float, saving: bool) -> AsyncIterator[None]:
    """One of the client's `AT_ONCE` turns; no turn in time is answered as no connection is."""
    turns = _line(db, saving)
    try:
        async with asyncio.timeout(up_to):
            await turns.acquire()
    except TimeoutError:
        raise PoolTimeout("no turn to change a case came free") from None
    try:
        yield
    finally:
        turns.release()


async def _try_lock(conn: AsyncConnection, lock: str) -> bool:
    found = await conn.execute(text("select pg_try_advisory_lock(hashtext(:k))"), {"k": lock})
    return bool(found.scalar_one())


async def _unlock(conn: AsyncConnection, lock: str) -> None:
    await conn.execute(text("select pg_advisory_unlock(hashtext(:k))"), {"k": lock})


async def hold(conn: AsyncConnection, case_ids: Collection[UUID]) -> None:
    """`moving` for many cases at once, until the transaction of `conn` ends: for one that is
    nearly over, as everyone at those cases waits for it."""
    # ponytail: an entry each in Postgres' lock table, which has room for some thousands
    left, until = list(case_ids), time.monotonic() + LOCK_WAIT
    while left:
        rows = await conn.execute(
            text(
                "select id from unnest(cast(:ids as uuid[])) as id"
                " where not pg_try_advisory_xact_lock(hashtext('zm_reassign:' || id))"
            ),
            {"ids": left},
        )
        if (left := list(rows.scalars())) and time.monotonic() >= until:
            raise Busy
        await asyncio.sleep(0.05 if left else 0)


async def take(ctx: ClientContext, view: tasks.TaskView, user_id: UUID) -> None:
    """Claim the step nobody held when `view` was read, within `moving`: 409 when it was handed on
    since (issue 506), so it is offered to others now."""
    await refuse_if_offered_anew(ctx, view)
    await ctx.operaton.claim(view.task["id"], str(user_id))


async def refuse_if_offered_anew(ctx: ClientContext, view: tasks.TaskView) -> None:
    from zm_api import handovers  # it reads this module

    if tasks.offered_to(await ctx.operaton.identity_links(view.task["id"])) != view.offered:
        raise handovers.HandedOn(handovers.CHANGED)


@dataclass
class _Done:
    """What the engine took so far, put back if a later call or the commit fails."""

    moved: list[Mapping[str, Any]] = dataclass_field(default_factory=list)
    """Each task handed on, as it was read before."""
    offers: list[tuple[str, "Offer"]] = dataclass_field(default_factory=list)
    """Each task whose offer changes, and who was offered it before."""
    changed: list[tuple[str, str, Any]] = dataclass_field(default_factory=list)
    """Each instance and field set, with the instance's own value before (the root's can be null
    while a stage's names someone)."""


def _asked(task: Mapping[str, Any]) -> bool:
    """Someone else is helping with it for now: a colleague asked, or an away cover."""
    return task.get("delegationState") == "PENDING"


def _holder(task: Mapping[str, Any]) -> str | None:
    """Whose step it is: its owner while a colleague helps (#553), else its assignee."""
    return task.get("owner") if _asked(task) else task.get("assignee")


async def _undo(ctx: ClientContext, done: _Done) -> None:
    """Put the engine back as the case's rows have it; a call that fails here is logged."""
    from zm_api import handovers  # it reads this module

    for task in done.moved:
        try:
            await ctx.operaton.restore_holder(task)
        except Exception:
            _log.exception("reassign: couldn't give task %s back", task["id"])
    for task_id, offer in done.offers:
        try:
            now = await handovers.offer_of(ctx, task_id)
            await handovers.change_offer(ctx, task_id, now, offer)
        except Exception:
            _log.exception("reassign: couldn't offer task %s as before", task_id)
    for instance_id, name, before in done.changed:
        try:
            await ctx.operaton.set_variables(instance_id, {name: before})
        except Exception:
            _log.exception("reassign: couldn't restore %s on %s", name, instance_id)


async def _reassign(
    ctx: ClientContext,
    conn: AsyncConnection,
    moves: list[_Move],
    to: UUID | None,
    by: UUID,
    done: _Done,
    reason: str | None,
) -> None:
    """The picked steps of one case, with its lock held by the caller on `conn`; `done` records
    each change the engine takes. A short transaction reads the value of each field to change;
    every Operaton call runs with no transaction open (steps first: one completed meanwhile fails
    there, before anything changed; then the fields' variables); one short transaction then writes
    the rows. An engine failure writes nothing."""
    from zm_api import handovers, migration  # they read this module

    case, new = moves[0].view.case, str(to) if to else None
    latest: dict[str, Any] = {}
    for name in dict.fromkeys(m.field for m in moves if m.later and m.field is not None):
        latest[name] = (
            await conn.execute(
                text(
                    "select value from app.case_values where case_id = :c and field = :f"
                    " order by at desc, id desc limit 1"
                ),
                {"c": case.id, "f": name},
            )
        ).scalar_one_or_none()
    await conn.rollback()  # nothing stays open across the engine calls
    open_now = {
        t["id"]: t for t in await ctx.operaton.all_tasks({"processInstanceBusinessKey": case.code})
    }
    if gone := [m for m in moves if m.view.task["id"] not in open_now]:
        if len(moves) == 1:
            raise Conflict("This step isn't open any more")
        names = ", ".join(_named(m.view) for m in gone)
        raise Conflict(f"No longer open: {names}. Nothing on {case.code} was moved.")
    # each step as it is now; one that is theirs already is done, except that a colleague who was
    # only asked, handed the step, makes it theirs: the question ends (#553)
    held: list[tuple[_Move, dict[str, Any]]] = []
    offers: dict[str, tuple[Offer, Offer]] = {}  # each step's now and as it is to be
    theirs: set[str] = set()  # held by `new` already: only who else may take it changes
    for m in moves:
        t = open_now[m.view.task["id"]]
        if m.settled and _holder(t) == new:
            continue
        moving_on = t.get("assignee") != new or _asked(t)
        now = await handovers.offer_of(ctx, t["id"])
        want = now.to_several(p.id for p in m.several) if m.several else now.back()
        if new is not None and (moving_on or now.first is not None):
            want = replace(want, granted=None)
        if new is not None and not moving_on:
            theirs.add(t["id"])
        if moving_on or want != now:
            held.append((m, t))
            offers[t["id"]] = now, want
    them = {p.id for p in moves[0].several} | ({new} if new else set())
    if them and any(
        _counted(m.view.release.workflow, t["taskDefinitionKey"])
        and any(
            o["taskDefinitionKey"] == t["taskDefinitionKey"]
            and o["id"] != t["id"]
            and not (m.several and o["id"] in offers)  # let go with this one
            and them & {_holder(o), o.get("assignee")}
            for o in open_now.values()
        )
        for m, t in held
    ):
        path = "/user_ids" if moves[0].several else "/user_id"
        raise _invalid(path, ONE_EACH)  # they hold another of its approvals, undecided
    fields = [name for name, value in latest.items() if value != new]
    if not held and not fields:
        return  # done already
    within = handovers.on(ctx, conn)
    for m, t in held:
        await handovers.refuse_if_moved(ctx, m.view.task, m.view.offered, t)
        # again: one of them may have decided another of its approvals while this waited
        if chosen := [UUID(p.id) for p in m.several] or ([to] if to else []):
            await _refuse_kept(within, m.view, chosen, bool(m.several))
    if fields:  # these steps' own unsettled submissions are cancelled with the hand-over
        await tasks.refuse_if_on_the_way(conn, case.id, fields, [t["id"] for _, t in held])
        await conn.rollback()
    for _, t in held:
        now, want = offers[t["id"]]
        if now != want and new is None:  # before it is let go: nobody else can take it then
            done.offers.append((t["id"], now))
            await handovers.change_offer(ctx, t["id"], now, want)
        await ctx.operaton.hand(t["id"], new)
        done.moved.append(t)
        if now != want and new is not None:  # after: whoever has it keeps the others off it
            done.offers.append((t["id"], now))
            await handovers.change_offer(ctx, t["id"], now, want)
    if fields:
        # every running instance of the case holds its own copy of a field (`operaton:in
        # variables="all"`), and a stage copies all of its variables back to the root when it
        # ends: each one gets the new value, or a parallel stage ending later would bring the
        # old person back; so do their groups, for the rule tables that read them (issue 498)
        workflow = moves[0].view.release.workflow
        given = dict.fromkeys(fields, new)
        sent = {
            **await tasks.groups_too(within, workflow, given),
            **await migration.read_ahead(within, case.id, case.release_version, given),
        }
        for instance in await ctx.operaton.find_instances({"businessKey": case.code}):
            for name, value in sent.items():
                before = await ctx.operaton.variable(instance["id"], name)
                await ctx.operaton.set_variables(instance["id"], {name: value})
                done.changed.append((instance["id"], name, before))
    # the rows, in one short transaction once the engine has everything
    async with conn.begin():
        for name in fields:
            # the field's value from now on (the case's values show the person it names now)
            await conn.execute(
                text(
                    "insert into app.case_values (case_id, field, value, release_version)"
                    " values (:c, :f, :v, :r)"
                ).bindparams(bindparam("v", type_=JSONB)),
                {"c": case.id, "f": name, "v": new, "r": case.release_version},
            )
        # the activity says who did it, from whom and to whom, for each step: from its holder, or,
        # when only the field changed (its holder already the new person), whom the field named
        rows = [(m, t, _holder(t)) for m, t in held]
        for name in fields:
            if all(m.field != name for m, _ in held):
                m = next(m for m in moves if m.field == name)
                rows.append((m, open_now[m.view.task["id"]], latest[name]))
        moved = {t["id"] for _, t in held} - theirs
        for m, t, was in rows:
            await record(
                conn,
                m.view,
                t["taskDefinitionKey"],
                t["id"],
                by,
                field=m.field,
                from_user=_uuid(was),
                to_user=to,
                reason=reason,
                to_group=m.group,
                moved=t["id"] in moved,
                several=[p.id for p in m.several],
            )


async def record(
    conn: AsyncConnection,
    view: tasks.TaskView,
    task_def_key: str,
    task_id: str,
    by: UUID,
    *,
    field: str | None = None,
    from_user: UUID | None = None,
    to_user: UUID | None = None,
    kind: Literal["reassign", "claim", "unclaim", "leave", "admin"] = "reassign",
    reason: str | None = None,
    to_group: str | None = None,
    by_kind: Literal["client", "owner"] = "client",
    moved: bool = True,
    several: Sequence[str] = (),
) -> None:
    """One row of `app.task_reassignments`, in the caller's transaction, after the engine took
    the change. `field` is empty for a step not assigned from a field. `moved` False: only the
    field changed, the step was already theirs, so nobody lost it. `to_group` holds whoever may take
    it now, comma-joined: groups, or the ids of the people it is offered to (`several`)."""
    await conn.execute(
        text(
            "insert into app.task_reassignments (case_id, task_def_key, operaton_task_id, field,"
            " from_user, to_user, by_user, kind, reason, to_group, by_kind)"
            " values (:c, :t, :o, :f, :fr, :to, :by, :k, :r, :g, :bk)"
        ),
        {
            "c": view.case.id,
            "t": task_def_key,
            "o": task_id,
            "f": field or "",
            "fr": from_user,
            "to": to_user,
            "by": by,
            "k": kind,
            "r": reason,
            "g": ",".join(several) or to_group,
            "bk": by_kind,
        },
    )
    if kind != "claim":  # #553: a step that changes hands takes no open question with it
        await end_questions(conn, view.case.id, [task_id], by, to_user)
    if moved and kind != "claim":  # issue 506: nor does a submission nobody settled yet
        from zm_api import handovers  # it reads this module

        await handovers.cancel(conn, [task_id])
    if moved:  # issue 500: a leaver has no one to tell
        lost = None if kind == "leave" or str(from_user) in several else from_user
        await _tell_moved(conn, view, task_def_key, task_id, by, lost, to_user, bool(several))
    if several:  # issue 712: one event for all of them, so each is told once
        await notifications.emit(
            conn,
            "task_assigned",
            view.case.id,
            f"task_assigned:{task_id}:several:{int(datetime.now(UTC).timestamp() * 1000)}",
            task_id=task_id,
            task_key=task_def_key,
            actor=by,
            payload={"users": list(several)},
        )
    # #231; #423: a step the client admin gave someone, or a leaver's, is news to them too
    if kind in ("reassign", "admin", "leave") and to_user is not None and to_user != by:
        await notifications.emit(
            conn,
            "task_assigned",
            view.case.id,
            f"task_assigned:{task_id}:{to_user}:{int(datetime.now(UTC).timestamp() * 1000)}",
            task_id=task_id,
            task_key=task_def_key,
            actor=by,
            payload={"user": str(to_user)},
        )


async def _tell_moved(
    conn: AsyncConnection,
    view: tasks.TaskView,
    task_def_key: str,
    task_id: str,
    by: UUID,
    lost: UUID | None,
    to: UUID | None,
    several: bool = False,
) -> None:
    """The one event of a step changing hands (issue 500): released when nobody has it now, taken
    when `by` has it, else reassigned, also to `several`. Its new holder hears by
    `task_assigned`."""
    kind = (
        "step_reassigned"
        if several
        else "step_released"
        if to is None
        else "step_taken"
        if to == by
        else "step_reassigned"
    )
    await notifications.emit(
        conn,
        kind,
        view.case.id,
        f"{kind}:{task_id}:{int(datetime.now(UTC).timestamp() * 1000)}",
        task_id=task_id,
        task_key=task_def_key,
        actor=by,
        payload={"user": str(lost) if lost else None, "to": str(to) if to else None},
    )


HELP_CANCELLED = "help_cancelled"
"""The event telling a colleague their question was withdrawn (#553): the step changed hands."""


async def end_questions(
    conn: AsyncConnection,
    case_id: UUID,
    task_ids: Iterable[str],
    by: UUID | None,
    to: UUID | None = None,
) -> None:
    """Close the open Ask a colleague and away delegations of `task_ids`, in the caller's
    transaction, once the engine handed the steps on (#553): the new holder may ask again, the
    worker's away sweep never hands them back, and whatever the colleague answered stays in
    `values`, without the key it was sent with: it did not go back to whoever asked. Each
    colleague asked is told, unless they did it themselves or the step is now theirs (`to`)."""
    ids = list(task_ids)
    if not ids:
        return
    ended = (
        await conn.execute(
            text(
                "update app.task_delegations set resolved_at = now(), answer_key = null"
                " where operaton_task_id = any(:ids) and resolved_at is null"
                " returning operaton_task_id, task_def_key, delegate, kind"
            ),
            {"ids": ids},
        )
    ).all()
    for row in ended:
        if row.kind != "ask" or row.delegate in (by, to):
            continue
        await notifications.emit(
            conn,
            HELP_CANCELLED,
            case_id,
            f"{HELP_CANCELLED}:{row.operaton_task_id}:{row.delegate}"
            f":{int(datetime.now(UTC).timestamp() * 1000)}",
            task_id=row.operaton_task_id,
            task_key=row.task_def_key,
            actor=by,
            payload={"user": str(row.delegate)},
        )


def _uuid(value: Any) -> UUID | None:
    try:
        return UUID(str(value)) if value else None
    except ValueError:
        return None


@dataclass(frozen=True)
class Candidates:
    pickable: tasks.Pickable
    holder_name: str | None
    """Who holds the step now, by name, whatever their status (a deactivated holder is the usual
    reason to reassign); None if nobody does."""
    moves_field: bool
    """True if the user may also change who gets the later steps (`later_steps`): the field for
    the whole case (`changes_the_field`)."""
    reason_required: bool = True
    """The flow's policy asks for a reason."""
    has_group: bool = False
    """True for a step not assigned from a field: it can go back to its group."""
    away: dict[str, date] = dataclass_field(default_factory=dict)
    """Whoever of them is away today, and their last day (issue 712)."""
    offered_to: list[str] = dataclass_field(default_factory=list)
    """Nobody holds it: the names of the several people it was given to (issue 712)."""
    holding: bool = False
    """The viewer may give it away only because they hold it."""


async def candidates(ctx: ClientContext, user_id: UUID, task_id: str) -> Candidates:
    from zm_api import handovers  # it reads this module

    found = await reassignable(ctx, user_id, task_id)  # so they know who has it (issue 712)
    view = found.view
    workflow = view.release.workflow
    flow = tasks._flow(workflow, view.case.flow) or {"stages": []}
    holder = _uuid(view.task.get("assignee"))
    given = {} if holder else await handovers.given_to(ctx, [task_id])
    async with ctx.db.connect() as conn:
        names = await tasks.names_of(conn, [holder] if holder else [])
        away = await conn.execute(
            text(
                "select user_id::text, max(ends_on) from app.away where user_id::text = any(:ids)"
                " and current_date between starts_on and ends_on group by user_id"
            ),
            {"ids": [p.id for p in found.pickable.people]},
        )
        until = {uid: last for uid, last in away.all()}
    return Candidates(
        found.pickable,
        names.get(str(holder), tasks.UNKNOWN_PERSON) if holder else None,
        found.field is not None and not found.holding and await _may_change(ctx, view, found.field),
        reason_required(flow),
        found.field is None and not found.holding,
        until,
        given.get(task_id, []),
        found.holding,
    )
