"""The "Taken by <name>" status (issue 500): the open steps someone else has now that a person held
before, or that are offered to them, for the inbox and the case page.

A status and nothing more: the step's name, its case's code and who has it. It carries no value of
the case and changes no access: opening, taking or submitting the step answers as `tasks.open_task`
and the flow's `reassign` policy say, 404 included. The flow's `taken_visible_to` says who sees it:

- `previous_holder`: whoever held the step and lost it. They knew the step, so neither the policy
  nor their scope hides who has it now (a level that sees only its `own` cases loses the case with
  the step). The policy refuses the step itself all the same.
- `group`: its candidates, only when a case is asked for and it is in their scope: exactly those
  `open_task` lets read the step. Someone who is neither learns nothing.

Who holds a step assigned from a person field is that field's value: not named to someone the field
is hidden from.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from sqlalchemy import text

from zm_api import cases, holders, reassign, releases, tasks
from zm_api.context import ClientContext

EVERYONE = ("previous_holder", "group")
"""What `Flow.taken_visible_to` unset means."""
PAGE = 200
"""The most lost steps the engine is asked for at once."""


@dataclass(frozen=True)
class Taken:
    task_id: str
    name: str
    item: str | None
    case_code: str
    flow: str
    stage: str | None
    by_name: str | None
    """Who has it; None when the user may not know."""


def visible_to(flow: Mapping[str, Any] | None) -> tuple[str, ...]:
    found = (flow or {}).get("taken_visible_to")
    return EVERYONE if found is None else tuple(found)


async def find(ctx: ClientContext, user_id: UUID, case: str | None = None) -> list[Taken]:
    """The steps the user sees as taken, oldest first; with `case`, that case's, its group's too."""
    async with ctx.db.connect() as conn:
        me = await tasks.person(conn, user_id)
        # the outbox, not `task_reassignments`: a row there may be a field's change only, whose
        # `from_user` never held the step. Written whatever the flow's `notify` says
        on = (await tasks._cases_by_code(conn, [case])).get(case) if case is not None else None
        if case is not None and on is None:
            return []
        lost = (
            await conn.execute(
                text(
                    "select distinct e.task_id from app.events e where e.kind in"
                    " ('step_taken', 'step_released', 'step_reassigned')"
                    " and e.payload ->> 'user' = :u"
                    " and (cast(:c as uuid) is null or e.case_id = cast(:c as uuid))"
                    # most were submitted long ago: no need to ask the engine about those
                    " and not exists (select 1 from app.submissions s where"
                    " s.case_id = e.case_id and s.operaton_task_id = e.task_id"
                    " and s.status = 'committed')"
                ),
                {"u": str(user_id), "c": on.id if on is not None else None},
            )
        ).scalars()
        mine = {t for t in lost if t}
    raw: dict[str, tasks.Json] = {}
    only = {} if case is None else {"processInstanceBusinessKey": case}
    ids = sorted(mine)
    for n in range(0, len(ids), PAGE):
        for t in await ctx.operaton.all_tasks({"taskIdIn": ids[n : n + PAGE], **only}):
            raw[t["id"]] = t
    offered: set[str] = set()
    if on is not None and await cases.visible(ctx, user_id, on, me.levels):
        queries: list[dict[str, Any]] = [{"candidateUser": str(user_id)}]
        if me.groups:  # an empty candidateGroups list is an error in Operaton
            queries.append({"candidateGroups": sorted(me.groups)})
        for q in queries:
            for t in await ctx.operaton.all_tasks({**q, "includeAssignedTasks": True, **only}):
                raw[t["id"]] = t
                offered.add(t["id"])
    # whose step it is: its owner while a colleague helps. Not one that is mine, or that I help with
    held_by = {
        k: h
        for k, t in raw.items()
        if (h := reassign._holder(t)) and str(user_id) not in (h, t.get("assignee"))
    }
    if not held_by:
        return []
    found = await tasks._items(ctx, [raw[k] for k in held_by], None)
    async with ctx.db.connect() as conn:
        workflows = await tasks._workflows(conn, {c.release_version for _, c, _ in found})
        starts = await cases._start_forms(conn, workflows)
        active = await releases.active_release(conn)
        people = {u for h in held_by.values() if (u := tasks._person_uuid(h)) is not None}
        names = await tasks.names_of(conn, people)
    unseen = {
        (v, key): cases.unseen_fields(key, starts.get((v, key)), workflows[v], active, me.levels)
        for v, key in {(c.release_version, c.flow) for _, c, _ in found}
    }
    seen: dict[str, holders.Viewed] = {}
    steps: dict[str, holders.OpenStep] = {}
    for item, on_case, _ in found:
        workflow = workflows[on_case.release_version]
        if (flow := tasks._flow(workflow, on_case.flow)) is not None:
            hidden = unseen[on_case.release_version, on_case.flow]
            seen[on_case.code] = holders.Viewed(on_case.id, workflow, flow, hidden)
            key = raw[item.id]["taskDefinitionKey"]
            steps[item.id] = holders.OpenStep(on_case.code, key, held_by[item.id])
    known = await holders.supervised(ctx, me, seen, steps.values())
    out = []
    for item, on_case, _ in sorted(found, key=lambda f: (f[0].created, f[0].id)):
        workflow = workflows[on_case.release_version]
        flow = tasks._flow(workflow, on_case.flow)
        seen_by = visible_to(flow)
        if not (
            ("previous_holder" in seen_by and item.id in mine)
            or ("group" in seen_by and item.id in offered)
        ):
            continue
        hidden = unseen[on_case.release_version, on_case.flow]
        key = raw[item.id]["taskDefinitionKey"]
        secret = flow is None or (
            steps[item.id] not in known and holders.is_secret(workflow, flow, key, hidden)
        )
        out.append(
            Taken(
                item.id,
                item.name,
                None if tasks.for_each_field(workflow, key) in hidden else item.item,
                item.case_code,
                item.flow,
                item.stage,
                None if secret else names.get(held_by[item.id], tasks.UNKNOWN_PERSON),
            )
        )
    return out
