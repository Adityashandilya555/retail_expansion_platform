"""The team's open steps (#232, issue 501): others' steps the flow's `reassign` policy lets someone
see, for `GET /app/tasks?scope=team`, the Team page and the case page.

With no policy (or `level_above`) they are what they were: at level 2 and above, the steps of the
groups and named people of the departments the person leads. A list policy decides alone: its
people get exactly the steps their entries admit, whatever their department, and nobody else does.
Each case follows its own release's policy, as opening and reassigning its steps does.
"""

import asyncio
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from zm_api import approvals, reassign, releases, scope, takeover, tasks
from zm_api.context import ClientContext
from zm_schema.blocks import stage_steps, tasks_in


@dataclass(frozen=True)
class Step:
    item: tasks.TaskItem
    department: str | None
    """Its stage's."""
    may: bool
    """The person may reassign and release it."""
    takes: bool
    """Nobody holds it and the policy lets the person take it."""
    named: bool
    """A list of the policy names the person for it, whatever their department."""


@dataclass(frozen=True)
class Found:
    me: tasks.Person
    groups: set[str]
    """The level groups of the departments the person leads."""
    members: list[UUID]
    """The people of those departments."""
    steps: list[Step]
    active: Mapping[str, Any] | None = None
    """The active release's workflow."""


def of_details(workflow: Mapping[str, Any] | None, item: tasks.TaskItem) -> Step:
    """A request for missing details (#424) beside the steps: no policy covers it."""
    stages = [s for f in tasks.flat_flows(workflow or {}) for s in f["stages"]]
    department = next((s["department"] for s in stages if s["key"] == item.stage), None)
    return Step(item, department, may=False, takes=False, named=False)


async def find(
    ctx: ClientContext, user_id: UUID, flow: str | None = None, case: str | None = None
) -> Found | None:
    """Every such open step, not yet held to the cases in the person's scope (`in_scope`); None
    for someone who leads no department and whom no policy names (a 403 on the team lists)."""
    async with ctx.db.connect() as conn:
        me = await tasks.person(conn, user_id)
        active = await releases.active_release(conn)
        lead = {d for d, n in me.levels.items() if n >= 2}
        members = await tasks.team_members(conn, lead) if lead else []
        policies = await _policies(conn, case, every=bool(lead))
        groups = tasks.team_groups(active.workflow if active else None, me)
        named = await _offered_by_name(conn, members, groups, case)
    keys = {k for wf, forms in policies for k in _reach(wf, forms, me, flow)}
    # a step assigned from a person field has no candidates to be found by (issue 499)
    keys |= {k for wf, _ in policies for k in _from_fields(wf, lead, flow)}
    if not lead and not keys and not leads(active.workflow if active else None, me):
        return None
    queries: list[dict[str, Any]] = []
    if groups:
        queries.append({"candidateGroups": sorted(groups), "includeAssignedTasks": True})
    if named:  # named candidates (#250) belong to people, not groups
        queries.append({"taskIdIn": named})
    led = len(queries)
    if keys:
        queries.append({"taskDefinitionKeyIn": sorted(keys)})
    for q in queries:
        if case is not None:
            q["processInstanceBusinessKey"] = case
        q["sorting"] = [{"sortBy": "created", "sortOrder": "asc"}]
    raw: dict[str, tasks.Json] = {}
    by_department: set[str] = set()
    answers = await asyncio.gather(*(ctx.operaton.all_tasks(q) for q in queries))
    for i, answer in enumerate(answers):
        for t in answer:
            raw.setdefault(t["id"], t)
            if i < led:
                by_department.add(t["id"])
    ordered = sorted(raw.values(), key=lambda t: (t["created"], t["id"]))
    now = active.workflow if active else None
    hidden = tasks.hidden_fields(now, me.levels) if now else set()
    found = await tasks._items(ctx, ordered, flow)
    steps = await _judged(ctx, me, raw, found, by_department, hidden)
    return Found(me, groups, members, steps, now)


async def _offered_by_name(
    conn: AsyncConnection, people: Iterable[UUID], groups: Iterable[str], case: str | None
) -> list[str]:
    """The open tasks (of `case`) offered to any of these people by name or through another group
    of theirs than `groups`, whose tasks the engine is asked for anyway: what its `candidateUser`
    finds, which takes one person a query, in one read."""
    found = await conn.execute(
        text(
            "select distinct l.task_id_ from operaton.act_ru_identitylink l"
            " join operaton.act_ru_task t on t.id_ = l.task_id_"
            " where l.type_ = 'candidate' and (l.user_id_ = any(:people)"
            " or l.group_id_ in (select group_id_ from operaton.act_id_membership"
            " where user_id_ = any(:people)))"
            " and not exists (select 1 from operaton.act_ru_identitylink g"
            " where g.task_id_ = l.task_id_ and g.type_ = 'candidate'"
            " and g.group_id_ = any(:groups))"
            " and (cast(:case as text) is null or t.proc_inst_id_ in"
            " (select id_ from operaton.act_ru_execution where business_key_ = :case))"
        ),
        {"people": [str(p) for p in people], "groups": sorted(groups), "case": case},
    )
    return sorted(found.scalars())


def leads(workflow: Mapping[str, Any] | None, me: tasks.Person) -> bool:
    """Whether the person has a team list on this release: level 2 or above somewhere, or named
    by a flow's policy."""
    return any(n >= 2 for n in me.levels.values()) or any(
        takeover.may_name(workflow or {}, f, me.levels, me.roles)
        for f in tasks.flat_flows(workflow or {})
        if f.get("reassign")
    )


async def _policies(
    conn: AsyncConnection, case: str | None, every: bool = False
) -> list[tuple[dict[str, Any], list[str]]]:
    """(workflow, form keys) of each release a case runs on (`case`'s only, when given) in which a
    flow sets a policy; `every`: of each release a case runs on."""
    rows = await conn.execute(
        text(
            "select r.workflow, array(select jsonb_object_keys(r.forms)) as forms"
            " from app.releases r"
            " where (:every or jsonb_path_exists(r.workflow, '$.flows[*].reassign'))"
            " and exists (select 1"
            " from app.cases c where c.release_version = r.version"
            " and (cast(:case as text) is null or c.code = :case))"
        ),
        {"case": case, "every": every},
    )
    return [(r.workflow, r.forms) for r in rows]


def _reach(
    workflow: Mapping[str, Any], forms: Iterable[str], me: tasks.Person, only: str | None
) -> set[str]:
    """The task definition keys of the steps a policy may let the person act on, whatever their
    condition: each step's form is keyed by it."""
    out: set[str] = set()
    for flow in tasks.flat_flows(workflow):
        if only not in (None, flow["key"]) or not flow.get("reassign"):
            continue
        if not takeover.may_name(workflow, flow, me.levels, me.roles):
            continue
        ids = {t["id"] for s in flow["stages"] for t in tasks_in(stage_steps(s))}
        ids |= {b["step"]["id"] for b in flow.get("broadcasts") or []}
        out |= {k for k in forms if k.partition("__appr_")[0] in ids}
    return out


def _from_fields(workflow: Mapping[str, Any], lead: set[str], only: str | None) -> set[str]:
    """The steps assigned from a person field in the stages of the departments the person leads."""
    return {
        t["id"]
        for flow in tasks.flat_flows(workflow)
        if only in (None, flow["key"])
        for s in flow["stages"]
        if s["department"] in lead
        for t in tasks_in(stage_steps(s))
        if t["performer"].get("from_field")
    }


async def _judged(
    ctx: ClientContext,
    me: tasks.Person,
    raw: Mapping[str, tasks.Json],
    found: list[tuple[tasks.TaskItem, tasks.Case, dict[str, Any] | None]],
    by_department: set[str],
    newly: set[str],
) -> list[Step]:
    """The steps of `found` the person may see, each with what they may do to it. A step assigned
    from a field hidden from them (`newly`: by the active release) isn't theirs to reassign, as
    on the case page; only whom the policy lets reassign the step is told who has it. One read of
    the releases, the holders' levels, their regions and the values the policies read, whatever
    the count."""
    from zm_api.holders import decided_by  # `holders` there is a local name

    if not found:
        return []
    holders = {u for i, _, _ in found if (u := tasks._person_uuid(i.assignee)) is not None}
    async with ctx.db.connect() as conn:
        workflows = await tasks._workflows(conn, {c.release_version for _, c, _ in found})
        levels = await _levels(conn, holders)
        flows = {
            (c.release_version, c.flow): tasks._flow(workflows[c.release_version], c.flow)
            for _, c, _ in found
        }
        fields = {k: takeover.reads(workflows[k[0]], f) for k, f in flows.items()}
        values: dict[UUID, dict[str, Any]] = {}
        holdings: scope.Holdings = {}
        if wanted := set().union(*fields.values()):
            ids = {c.id for _, c, _ in found if fields[c.release_version, c.flow]}
            values = await _values(conn, ids, wanted)
            holdings = await scope.holdings(conn, me.id)
    out = []
    for item, case, stage in found:
        workflow, flow = workflows[case.release_version], flows[case.release_version, case.flow]
        holder = tasks._person_uuid(item.assignee)
        rule = (
            workflow,
            flow,
            raw[item.id]["taskDefinitionKey"],
            me.levels,
            me.roles,
            None if holder is None else levels.get(holder, {}),
            takeover.Facts(values[case.id], holdings) if case.id in values else takeover.NOTHING,
        )
        standing = reassign.standing(*rule)
        source = reassign.assigned_from(flow, rule[2]) if flow else None
        led = item.id in by_department or (
            source is not None and stage and me.levels.get(stage["department"], 0) >= 2
        )
        if standing == "refused" or (standing is None and not led):
            continue
        hidden = newly | tasks.hidden_fields(workflow, me.levels)
        secret = source in hidden
        takes = not secret and standing == "takes" and item.assignee is None
        # never offered where the claim would be refused: separation of duties
        if takes and ("__appr_" in rule[2] or approvals.kept_apart(workflow, rule[2])):
            # shortcut: one read of the case's decisions per free such step the policy gives them
            takes = me.id not in await tasks._barred(ctx, workflow, rule[2], case)
            takes = takes and me.id not in await tasks._deciders(ctx, workflow, rule[2], case)
        supervises = reassign.may_reassign(*rule)
        unnamed = not supervises and (
            secret
            or (
                flow is not None and holder != me.id and decided_by(workflow, flow, rule[2], hidden)
            )
        )
        out.append(
            Step(
                item.unnamed() if unnamed else item,
                stage["department"] if stage else None,
                not secret and supervises,
                takes,
                standing == "takes",
            )
        )
    return out


async def _levels(conn: AsyncConnection, people: Iterable[UUID]) -> dict[UUID, dict[str, int]]:
    out: dict[UUID, dict[str, int]] = {}
    if ids := sorted(people):
        rows = await conn.execute(
            text(
                "select user_id, department, level from app.memberships where user_id = any(:ids)"
            ),
            {"ids": ids},
        )
        for r in rows:
            out.setdefault(r.user_id, {})[r.department] = r.level
    return out


async def _values(
    conn: AsyncConnection, cases: Iterable[UUID], fields: Iterable[str]
) -> dict[UUID, dict[str, Any]]:
    """Each case's latest value of each field, as `tasks.latest_values` for one."""
    ids = sorted(cases)
    out: dict[UUID, dict[str, Any]] = {c: {} for c in ids}
    rows = await conn.execute(
        text(
            "select distinct on (case_id, field) case_id, field, value from app.case_values"
            " where case_id = any(:c) and field = any(:f) order by case_id, field, at desc, id desc"
        ),
        {"c": ids, "f": sorted(fields)},
    )
    for r in rows:
        out[r.case_id][r.field] = r.value
    return out


async def in_scope(
    ctx: ClientContext,
    me: tasks.Person,
    steps: list[Step],
    flow: str | None = None,
    case: str | None = None,
    mine: list[tasks.TaskItem] | None = None,
) -> list[Step]:
    """`steps` without those of cases outside the person's scope (#56): opening one is 404. A
    step's stage is open, so its department counts as reached: kept where their level there
    reaches department-wide (a mixed-level lead: Ops L2 `department` but Legal L2 `own` sees Ops'
    team tasks, and only their own cases' in Legal). A role's reach (#510) counts too. `mine`:
    their own open tasks, when they are read already."""
    async with ctx.db.connect() as conn:
        who = await scope.viewer(conn, me.id, me.levels, ())
    if who.scope == "all":
        return steps
    if mine is None:
        mine = await tasks.list_tasks(ctx, me.id, "mine", flow, case)
    who = replace(who, own=who.own | {t.case_code for t in mine})

    def near(s: Step) -> bool:
        return s.item.case_code in who.own | who.granted or s.department in who.departments

    if who.departments and any(s.named and not near(s) for s in steps):
        # a policy may name them for another department's step, on a case that reached theirs
        from zm_api import cases  # it reads this module

        full = await cases.viewer(ctx, me.id, me.levels, mine, flow=flow)
        return [s for s in steps if near(s) or (s.named and full.admits(s.item.case_code))]
    return [s for s in steps if near(s)]
