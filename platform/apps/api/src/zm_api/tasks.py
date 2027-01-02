"""Cases and tasks (#26, S1-10): start a case of any flow, list and open tasks, submit them.

Who may do what comes from the user's memberships, read on every call, mapped to the level groups
the compiler put on the tasks (`<dept>__L<n>`). Only routing variables reach Operaton (D5); every
value a person enters is stored in the client's database, so a long text never meets Operaton's
4000-character `TEXT_` column.

A submission is recorded `pending` before Operaton is called, `completed` once Operaton took it and
`committed` once its values are written. `failed` means Operaton refused it (the task is still
open, nothing changed there). If the process dies between completing and committing, the worker's
reconciler (`reconcile`) finishes the submission from Operaton's history, without completing the
task a second time.
"""

import asyncio
import contextlib
import hashlib
import json
import logging
import re
import time
from collections import Counter
from collections.abc import (
    Awaitable,
    Callable,
    Collection,
    Container,
    Iterable,
    Iterator,
    Mapping,
)
from dataclasses import dataclass, replace
from dataclasses import field as dc_field
from datetime import UTC, datetime
from functools import partial
from types import SimpleNamespace
from typing import Any, Literal, NamedTuple, cast
from uuid import UUID

from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection

from zm_api import approvals, limits, lookups, pauses, releases, takeover, uniques
from zm_api.context import ClientContext
from zm_api.errors import (
    ApiError,
    ChangedValue,
    Conflict,
    FieldError,
    Forbidden,
    FormInvalid,
    NotFound,
    ServiceUnavailable,
    Unauthorized,
    UnprocessableContent,
)
from zm_api.operaton import Json, OperatonError, time_of, time_or_none
from zm_api.releases import ReleaseRow
from zm_compiler import level_groups
from zm_schema import approvals as policy
from zm_schema import (
    audience,
    flat_stages,
    formula,
    group_id,
    picks,
    role_group,
    submission_errors,
)
from zm_schema import forms as form_rules
from zm_schema.blocks import (
    ASK,
    asked_field,
    asked_in,
    blocks_in,
    count_var,
    for_each_items,
    stage_steps,
    steps_in,
    tasks_in,
)
from zm_schema.conditions import MAX_ENGINE_TEXT, engine_value, rows_value, rows_vars
from zm_schema.forms import limits_from
from zm_schema.groups import REGION_SEP, did_var, region_group
from zm_schema.models import PriorityLevel
from zm_schema.rules import (
    INITIATOR,
    asks_role,
    collected,
    doers_read,
    found_var,
    person_inputs,
    person_var,
)
from zm_schema.rules import var as rule_var
from zm_schema.uniques import Rule, rules_for

_log = logging.getLogger("zm_api.tasks")

_SEQ = re.compile(r"\{seq:([1-9])\}")
UNFINISHED = ("pending", "completed")


# --- who is asking -------------------------------------------------------------------------


@dataclass(frozen=True)
class Person:
    id: UUID
    levels: dict[str, int]
    """Department → the user's level in it."""
    roles: frozenset[str] = frozenset()
    """The `org.roles` keys the user holds."""
    regions: Mapping[str, str] = dc_field(default_factory=dict)
    """Department → the membership's region (issue 256, opt-in): empty unless regions are set."""

    @property
    def groups(self) -> set[str]:
        return (
            {group_id(d, n) for d, n in self.levels.items()}
            | {
                region_group(d, self.levels[d], r)
                for d, r in self.regions.items()
                if d in self.levels
            }
            | {role_group(r) for r in self.roles}
        )


async def person(conn: AsyncConnection, user_id: UUID) -> Person:
    """The signed-in user's levels and roles; 401 once they're deactivated or gone."""
    rows = (
        await conn.execute(
            text(
                "select u.status, m.department, m.level, m.region from app.users u"
                " left join app.memberships m on m.user_id = u.id where u.id = :id"
            ),
            {"id": user_id},
        )
    ).all()
    if not rows or rows[0].status != "active":
        raise Unauthorized()
    # the roles of everyone active they cover today are theirs too (an out-of-office window, #232;
    # someone who left passes none on, issue 674): read here, so a role step reaches the cover with
    # no role_holders row
    held = (
        await conn.execute(
            text(
                "select role from app.role_holders where user_id = :id or user_id in"
                " (select a.user_id from app.away a join app.users p on p.id = a.user_id"
                " and p.status = 'active' where a.cover = :id"
                " and current_date between a.starts_on and a.ends_on)"
            ),
            {"id": user_id},
        )
    ).scalars()
    return Person(
        user_id,
        {r.department: r.level for r in rows if r.department is not None},
        frozenset(held.all()),
        {r.department: r.region for r in rows if r.department is not None and r.region},
    )


def initiator_up(
    workflow: Mapping[str, Any], flow: Mapping[str, Any], groups: Iterable[str]
) -> dict[str, str]:
    """`initiator_up_<n>`: the group n levels above the initiator, for each relative approver of
    the flow (#217). 422 when there's no such level for a step that will certainly run (see
    `policy.relative_ups`): the case would wait for nobody. One that may be skipped goes to the
    department's top level instead, and `barred_approvers` keeps the initiator, who may be in it,
    from approving their own case."""
    ups = policy.relative_ups(workflow, flow)
    if not ups:
        return {}
    sure = set(policy.relative_ups(workflow, flow, sure=True))
    key = policy.start_department(flow)
    found = [d for d in workflow["org"]["departments"] if d["key"] == key]
    out: dict[str, str] = {}
    for up in ups:
        try:
            if not found:
                raise ValueError("this flow's starters aren't in one department")
            out |= policy.initiator_ups(found[0], groups, [up])
        except ValueError as e:
            if up in sure or not found:
                raise UnprocessableContent(f"This case needs an approver above you: {e}") from None
            out[policy.up_var(up)] = policy.top_group(found[0])  # the initiator is barred (#217)
    return out


def manager_steps(flow: Mapping[str, Any]) -> dict[str, dict[int, bool]]:
    """Issue 256: whose managers the flow's `manager_of` approvers name (`initiator` or a user
    field), each `up` → whether a fallback covers a missing one (every such step has one)."""
    out: dict[str, dict[int, bool]] = {}
    for t in _flow_tasks(flow):
        for link in (t.get("approval") or {}).get("chain", []):
            a = policy.approver(link)
            if "manager_of" in a:
                ups = out.setdefault(str(a["manager_of"]), {})
                up = int(a.get("up") or 1)
                ups[up] = ups.get(up, True) and a.get("fallback") is not None
    return out


NO_MANAGER = "{name} has no manager set; ask your client admin"


async def managers(
    ctx: ClientContext, flow: Mapping[str, Any], who: str, person_id: UUID | str | None
) -> dict[str, str]:
    """Issue 256: `<who>_manager_<n>` → the user id of `person_id`'s manager n levels up, for
    each `up` the flow's `manager_of: who` steps name; `''` when there's none and a fallback
    takes the step; 422 "<name> has no manager set" when none does. Empty when the flow names
    no such step, so a flow without them starts and submits as before. A deactivated manager is
    no manager. Resolved now: a later change on People doesn't move the case's open tasks."""
    ups = manager_steps(flow).get(who)
    if not ups:
        return {}
    chain: list[tuple[str, str | None]] = []  # (name, their manager's id) going up
    async with ctx.db.connect() as conn:
        at = str(person_id) if person_id else None
        for _ in range(max(ups)):
            row = (
                (
                    await conn.execute(
                        text(
                            "select u.name, m.id::text as manager from app.users u left join"
                            " app.users m on m.id = u.reports_to and m.status = 'active'"
                            " where u.id::text = :id"
                        ),
                        {"id": at},
                    )
                )
                .mappings()
                .one_or_none()
                if at
                else None
            )
            if row is None:
                break
            chain.append((row["name"], row["manager"]))
            at = row["manager"]
            if at is None:
                break
    out: dict[str, str] = {}
    for up, covered in sorted(ups.items()):
        found = chain[up - 1][1] if len(chain) >= up else None
        if found is None and not covered:
            lacking = chain[-1][0] if chain else "This person"
            message = NO_MANAGER.format(name=lacking)
            path = "" if who == "initiator" else f"/{who}"
            raise UnprocessableContent(
                message, errors=[FieldError(path=path, message=message)] if path else None
            )
        out[policy.manager_var(who, up)] = found or ""
    return out


async def field_managers(
    ctx: ClientContext, flow: Mapping[str, Any], values: Mapping[str, Any]
) -> dict[str, str]:
    """Issue 256: the manager variables of every `manager_of` user field in `values`."""
    out: dict[str, str] = {}
    for who in manager_steps(flow):
        if who != "initiator" and values.get(who):
            out |= await managers(ctx, flow, who, values[who])
    return out


def initiator_groups(groups: Iterable[str]) -> str:
    """`,g1,g2,`: the compiled `initiator_at_least` rules test `contains(',<group>,')`."""
    return "," + ",".join(sorted(groups)) + ","


# --- the release's workflow (as published, plain JSON) -----------------------------------------


def _org_levels(workflow: Mapping[str, Any]) -> dict[str, list[int]]:
    return {d["key"]: sorted(lv["n"] for lv in d["levels"]) for d in workflow["org"]["departments"]}


def starter_groups(workflow: Mapping[str, Any], flow: Mapping[str, Any]) -> set[str]:
    """The groups that may start `flow`: the compiler's own `candidateStarterGroups` rule."""
    levels = _org_levels(workflow)
    out: set[str] = set()
    for p in flow["start"]["performers"]:
        if "department" in p:
            out |= set(level_groups(levels, p["department"], p["level"], p.get("or_above", False)))
        elif "role" in p:
            out.add(role_group(p["role"]))
    return out


def flat_flow(workflow: Mapping[str, Any], flow: Mapping[str, Any]) -> dict[str, Any]:
    """The flow with its stages flattened: each sub-flow use replaced by the sub-flow's stages,
    every stage carrying `via` and `via_name` (S3-54). The one view every reader walks."""
    return {**flow, "stages": flat_stages(workflow, flow)}


def flat_flows(workflow: Mapping[str, Any]) -> list[dict[str, Any]]:
    return [flat_flow(workflow, f) for f in workflow.get("flows", [])]


def _flow(workflow: Mapping[str, Any], flow_key: str) -> dict[str, Any] | None:
    """The flow (stages flattened, see `flat_flow`), or None."""
    flow = next((f for f in workflow["flows"] if f["key"] == flow_key), None)
    return None if flow is None else flat_flow(workflow, flow)


def startable_flow(
    release: ReleaseRow, flow_key: str, groups: set[str], *, check_starter: bool = True
) -> dict[str, Any]:
    """The flow a user in `groups` may start on `release`: 404 when the release has no such flow
    or never deployed it, 403 when the groups aren't among its starter groups. `GET /app/ui`
    offers a start form by the same rule (#170). `check_starter=False`: a linked start (#223)."""
    flow = _flow(release.workflow, flow_key)
    if flow is None or flow_key not in release.process_keys:
        raise NotFound("No such flow")
    if check_starter and not starter_groups(release.workflow, flow) & groups:
        raise Forbidden("You can't start this flow")
    return flow


def _flow_tasks(flow: Mapping[str, Any]) -> Iterator[dict[str, Any]]:
    """Every task of the flow; a start-case step (#223) has no performer and isn't one."""
    for stage in flow["stages"]:
        yield from tasks_in(stage_steps(stage))


def flow_routing_names(routing_vars: Mapping[str, list[str]], flow: Mapping[str, Any]) -> set[str]:
    """Every routing variable the start form or a step of `flow` passes to Operaton. A case starts
    with each of them set to null, so a rule reading one that no form has filled yet sees null
    instead of failing, and a later form that leaves it out doesn't overwrite it. Not who started
    the case: each start sets that, never null."""
    ids = {f"start:{flow['key']}"} | {t["id"] for t in _flow_tasks(flow)}
    ids |= {
        i["id"]
        for st in flow["stages"]
        for i in steps_in(st["tasks"])
        # #245: a connector fills fields; issue 557: so does a rule table that collects
        if "start_case" in i or "integration" in i or "rule" in i
    }
    # issue 244: a wait's event fills fields as a form would
    ids |= {
        f"event:{e}"
        for st in flow["stages"]
        for i in steps_in(st["tasks"])
        if (e := (i.get("wait") or {}).get("event"))
    }
    # issue 498: who a rule step asks gives its table's outputs
    ids |= {
        f"{i['id']}__ask" for st in flow["stages"] for i in steps_in(st["tasks"]) if "rule" in i
    }
    names: set[str] = set()
    for key, found in routing_vars.items():
        if key.split("__appr_", 1)[0] in ids:
            names |= set(found)
    return names - {"initiator", "initiator_groups"}


def assignee_fields(flow: Mapping[str, Any]) -> set[str]:
    """`user` fields that assign a later step (`performer: {from_field}`): a form that shows one
    must fill it, or that step would have nobody. Not for a step with a `fallback`, nor an
    approval asked for only when the field is set (issue 488): those do without."""
    performers = {
        t["performer"][key]
        for t in _flow_tasks(flow)
        for key in ("from_field", "people_from_field")
        if key in t["performer"] and not t["performer"].get("fallback")
    }
    # and the approvers named by a field (#217), and issue 256's manager and region fields
    return (
        performers
        | {
            a[key]
            for t in _flow_tasks(flow)
            for link in (t.get("approval") or {}).get("chain", [])
            for key in ("from_field", "region_from")
            if key in (a := policy.approver(link)) and not _only_when_set(link, a[key])
        }
        | {who for who in manager_steps(flow) if who != "initiator"}
    )


def _only_when_set(link: Mapping[str, Any], field: str) -> bool:
    """Whether an approval step's `when` is just that `field` is set."""
    return link.get("when") == {"field": field, "op": "is_set"}


SELF_APPROVER = "You can't approve your own task: pick someone else"


def refuse_naming_self(
    workflow: Mapping[str, Any], task_def_key: str, values: Mapping[str, Any], user_id: UUID
) -> None:
    """422 when a submission names its own sender as the approver of the task (#217): that step
    would wait on someone its separation of duties refuses.
    shortcut: only the values sent now; a field filled at an earlier task isn't looked up."""
    for t, _ in approvals._tasks(workflow):
        if t["id"] != task_def_key or not t.get("approval"):
            continue
        if policy.allows_self(t["approval"], workflow.get("schema_version")):
            return
        for link in t["approval"]["chain"]:
            a = policy.approver(link)
            if "from_field" in a and str(values.get(a["from_field"])) == str(user_id):
                raise FormInvalid([FieldError(path=f"/{a['from_field']}", message=SELF_APPROVER)])
        return


def pickable_department(flow: Mapping[str, Any], field: str) -> str | None:
    """Whose members a `user` field may pick: the department of the earliest stage, in the
    flow's order, holding a step it assigns (`performer: {from_field}` or `{people_from_field}`).
    `project_exec` is Project's, though `fc_actuals` (also its) sits in the later Management
    stage. None when it assigns no step: anyone active."""
    # ponytail: one department per field, from its first stage; add a per-field constraint if a
    # client needs another list
    for stage in flow["stages"]:
        if any(
            field in (t["performer"].get("from_field"), t["performer"].get("people_from_field"))
            for t in tasks_in(stage_steps(stage))
        ):
            return stage["department"]
    return None


def user_fields(form: Mapping[str, Any]) -> list[str]:
    """The `user` fields of a form (`{schema, layout}`), in schema order."""
    props = form["schema"].get("properties", {})
    return [k for k, s in props.items() if s.get("x-zm-type") == "user"]


@dataclass(frozen=True)
class Candidate:
    """Someone a `user` field may pick."""

    id: str
    name: str
    email: str
    """Tells two people of the same name apart."""


class Active(NamedTuple):
    """An active person, as `pickable` reads them."""

    id: UUID
    name: str
    email: str
    memberships: Iterable[str]
    """Each `<department>:<level>`, `<department>:<level>:<region>` or a bare department."""
    roles: Iterable[str] = ()
    """The `org.roles` keys they hold."""


def pickable(
    flow: Mapping[str, Any],
    fields: Iterable[str],
    people: Iterable[tuple[Any, ...]],
    pick_from: Mapping[str, Any] | None = None,
    values: Mapping[str, Any] | None = None,
) -> dict[str, dict[str, Candidate]]:
    """Each of `fields` → who may be picked for it, by id: those who fit any entry of its
    `pick_from` (a department's level, a role, the case's region in `values`: issues 221, 508),
    else the members of its `pickable_department`, else everyone. `people` are the `Active`
    ones, by name; each list keeps their order."""
    found = [
        (Candidate(str(p.id), p.name, p.email), [m.split(":") for m in p.memberships], p.roles)
        for p in (Active(*x) for x in people)
    ]
    out: dict[str, dict[str, Candidate]] = {}
    for field in fields:
        if entries := picks.entries((pick_from or {}).get(field)):
            out[field] = {
                c.id: c
                for c, ms, roles in found
                if any(picks.matches(e, ms, frozenset(roles), values or {}) for e in entries)
            }
            continue
        department = pickable_department(flow, field)
        out[field] = {
            c.id: c for c, ms, _ in found if department is None or department in {m[0] for m in ms}
        }
    return out


async def case_regions(
    ctx: ClientContext,
    form: Mapping[str, Any],
    values: Mapping[str, Any],
    case_id: UUID | None,
) -> dict[str, Any]:
    """The value of each region field the form's person fields are limited by (issue 508), as the
    case will hold it once `values` are written: theirs (None clears one), else the case's."""
    props = form["schema"].get("properties", {})
    read = {f for p in props.values() for f in picks.region_fields(p.get("x-zm-pick-from"))}
    out = {f: values[f] for f in read if f in values}
    if case_id is not None and (rest := sorted(read - out.keys())):
        async with ctx.db.connect() as conn:
            out |= await latest_values(conn, case_id, rest)
    return out


async def active_people(conn: AsyncConnection, *, rehearsal: bool = False) -> list[Active]:
    """Who a `user` field may pick from, by name. `rehearsal`: only the test people."""
    rows = await conn.execute(
        text(
            "select u.id, u.name, u.email,"
            " array_remove(array_agg(m.department || ':' || m.level"
            " || coalesce(':' || m.region, '')), null) as departments,"
            " array(select h.role from app.role_holders h where h.user_id = u.id) as roles"
            " from app.users u left join app.memberships m on m.user_id = u.id"
            " where u.status = 'active' and not u.is_system and (u.rehearsal or not :rehearsal)"
            " group by u.id order by u.name, u.email"
        ),
        {"rehearsal": rehearsal},
    )
    return [Active(r.id, r.name, str(r.email), r.departments, r.roles) for r in rows]


async def people_for(
    ctx: ClientContext,
    flow: Mapping[str, Any],
    form: Mapping[str, Any],
    values: Mapping[str, Any],
    case_id: UUID | None = None,
) -> dict[str, dict[str, Candidate]]:
    """`pickable` for the `user` fields of `form`, from one query; a form without one asks
    nothing. `values` are those being written, over what the case `case_id` holds: they say its
    region."""
    fields = user_fields(form)
    if not fields:
        return {}
    regions = await case_regions(ctx, form, values, case_id)
    async with ctx.db.connect() as conn:
        people = await active_people(conn)
    props = form["schema"].get("properties", {})
    rules = {k: props[k]["x-zm-pick-from"] for k in fields if "x-zm-pick-from" in props[k]}
    return pickable(flow, fields, people, rules, regions)


def step_id(task_def_key: str) -> str:
    """The step a task the compiler adds belongs to: a wait's follow-up (issue 244), who a rule
    step asks (issue 498) or what fills its field (issue 557), or who fills an empty field first
    (issue 492: a step's, or a decision's by its key); any other key as it is."""
    own = task_def_key.removesuffix("__remind").removesuffix("__fill")
    return ASK.split(own, maxsplit=1)[0]


def stage_of(workflow: Mapping[str, Any], task_def_key: str) -> dict[str, Any] | None:
    """The stage holding a task (or one of its approval steps, `<task>__appr_<dept>_L<n>`)."""
    task_id = task_def_key.split("__appr_", 1)[0]
    wait = step_id(task_def_key)
    if (named := asked_in(task_def_key)) is not None:  # issue 492: two stages have such a decision
        for flow in workflow.get("flows", []):
            subs = {e["key"]: f"sub__{e['use']}" for e in flow["stages"] if "use" in e}
            for stage in flat_flow(workflow, flow)["stages"]:
                if (subs.get(stage["via"], flow["key"]), stage["key"]) == named:
                    return stage
        return None
    for flow in flat_flows(workflow):
        for stage in flow["stages"]:
            if any(t["id"] == task_id for t in tasks_in(stage_steps(stage))):
                return stage
            if any(
                i.get("id") == task_id and ("integration" in i or "rule" in i)
                for i in steps_in(stage["tasks"])
            ):
                return stage  # #245: a connector's submission; issue 557: a rule table's
            if wait != task_def_key and any(
                wait in (i.get("id"), i.get("key"))
                for i in (*steps_in(stage_steps(stage)), *blocks_in(stage["tasks"]))
            ):
                return stage
        for b in flow.get("broadcasts") or []:  # issue 248: its step, in the first listed stage
            if b["step"]["id"] == task_id:
                return next((s for s in flow["stages"] if s["key"] in b["stages"]), None)
    return None


def _for_each_block(workflow: Mapping[str, Any], task_def_key: str) -> dict[str, Any] | None:
    """The for-each block holding the task (or its approval step, or one the compiler adds to a
    step or a decision), issue 218; None outside one."""
    task_id = task_def_key.split("__appr_", 1)[0]
    ids = {task_id, step_id(task_id)}  # a step's own id may end in `__ask`
    # its own stage's: a decision's key is unique only there
    for block in blocks_in((stage_of(workflow, task_def_key) or {}).get("tasks", [])):
        if "for_each" in block and any(
            not ids.isdisjoint((i.get("id"), i.get("key")))
            for i in (*steps_in(block["steps"]), *blocks_in(block["steps"]))
        ):
            return dict(block)
    return None


def for_each_field(workflow: Mapping[str, Any], task_def_key: str) -> str | None:
    """The field a for-each block holding the task (or its approval step) runs over (issue 218);
    None outside one."""
    block = _for_each_block(workflow, task_def_key)
    return None if block is None else str(block["for_each"])


def each_filled(workflow: Mapping[str, Any], task_def_key: str) -> set[str]:
    """Issue 218: the fields the forms of the for-each holding the task (or its approval step)
    fill; empty outside one. Every item writes them to the one case, so the case's latest value
    of one may be another item's: a panel inside the block must not show it."""
    block = _for_each_block(workflow, task_def_key)
    return _filled_in(workflow, block["steps"] if block else [])


def _filled_in(workflow: Mapping[str, Any], steps: Iterable[Any]) -> set[str]:
    """The fields the forms of `steps` fill."""
    forms = workflow.get("forms", {})
    return {
        cell["field"]
        for t in tasks_in(steps)
        for form in policy.forms_of(t)
        for section in forms.get(form, {}).get("sections", [])
        for row in section["rows"]
        for cell in row
    }


def _items_fields(workflow: Mapping[str, Any]) -> set[str]:
    """The fields any for-each of the release fills (issue 218)."""
    return {
        f
        for flow in flat_flows(workflow)
        for stage in flow["stages"]
        for block in blocks_in(stage.get("tasks", []))
        if "for_each" in block
        for f in _filled_in(workflow, block["steps"])
    }


def counter_key(pattern: str) -> str:
    """`MX-{seq:4}` → `MX-{seq}`: widening a pattern keeps its sequence, so codes stay unique."""
    return _SEQ.sub("{seq}", pattern)


def case_code(pattern: str, seq: int) -> str:
    """`MX-{seq:4}` and 1 → `MX-0001`."""
    return _SEQ.sub(lambda m: str(seq).zfill(int(m.group(1))), pattern)


def visible_form(
    form: Mapping[str, Any], levels: Mapping[str, int], also_hidden: Iterable[str] = ()
) -> dict[str, Any]:
    """The form without the sections hidden below the user's level in their department, removed
    from both the layout and the schema; a value for a removed field is then "Not a field of this
    form" (422). A field also placed in a visible section stays. `also_hidden`: fields to drop as
    well, e.g. those a newer release hides from the user (`hidden_now`)."""
    layout = form["layout"]
    extra = set(also_hidden) & set(form["schema"].get("properties", {}))

    def hidden(section: Mapping[str, Any]) -> bool:
        return _hidden(section, levels)

    shown = [s for s in layout if not hidden(s)]
    if len(shown) == len(layout) and not extra:
        return {"schema": form["schema"], "layout": layout}

    def fields(sections: list[Mapping[str, Any]]) -> set[str]:
        return {cell["field"] for s in sections for row in s["rows"] for cell in row}

    drop = fields([s for s in layout if hidden(s)]) - fields(shown) | extra
    schema = dict(form["schema"])
    schema["properties"] = {k: v for k, v in schema["properties"].items() if k not in drop}
    schema["required"] = [k for k in schema.get("required", []) if k not in drop]
    schema["x-zm-layout"] = shown
    return {"schema": schema, "layout": shown}


def with_documents(form: Mapping[str, Any], named: Any) -> dict[str, Any]:
    """The form asking only for the documents `named`, the value of the field its step takes them
    from (`documents_from`, issue 557): each of those is shown and needs a file, whatever hides it
    otherwise. As drawn while that field was never filled."""
    schema = dict(form["schema"])
    asks = schema.get("x-zm-documents-from")
    if asks is None or named is None:
        return dict(form)
    drop = set(asks["of"]) - set(named)
    if "properties" in schema:
        schema["properties"] = {k: v for k, v in schema["properties"].items() if k not in drop}
        kept = [k for k in schema.get("required", []) if k not in drop]
        more = [k for k in named if k in schema["properties"] and k not in kept]
        schema["required"] = kept + more
        for k in schema["properties"].keys() & named:
            p = {x: v for x, v in schema["properties"][k].items() if x != "x-zm-visible-if"}
            if p.get("type") == "array":  # one with several files
                p["minItems"] = max(1, p.get("minItems", 0))
            schema["properties"][k] = p
    if "x-zm-show" in schema:
        schema["x-zm-show"] = [k for k in schema["x-zm-show"] if k not in drop]
    layout = []
    for s in form["layout"]:
        rows = [[c for c in row if c["field"] not in drop] for row in s["rows"]]
        if "visible_if" in s:  # those asked for are shown without it, in a section of their own
            asked = [[c for c in row if c["field"] in named] for row in rows]
            if any(asked):
                shown = {k: v for k, v in s.items() if k != "visible_if"}
                key = f"{s['key']}__asked"
                layout.append({**shown, "key": key, "rows": [row for row in asked if row]})
                rows = [[c for c in row if c["field"] not in named] for row in rows]
        if any(rows):
            layout.append({**s, "rows": [row for row in rows if row]})
    schema["x-zm-layout"] = layout
    return {**form, "schema": schema, "layout": layout}


async def documents_asked(
    ctx: ClientContext, form: Mapping[str, Any], case_id: UUID
) -> dict[str, Any]:
    """`with_documents` on what the case holds now."""
    asks = form["schema"].get("x-zm-documents-from")
    if asks is None:
        return dict(form)
    async with ctx.db.connect() as conn:
        held = await latest_values(conn, case_id, [asks["field"]])
    return with_documents(form, held.get(asks["field"]))


async def hidden_now(
    conn: AsyncConnection, workflow: Mapping[str, Any] | None, levels: Mapping[str, int]
) -> set[str]:
    """Fields hidden from the user by a case's own release or by the active one (#56): a rule a
    newer release adds protects the cases already running on older ones too."""
    out = hidden_fields(workflow, levels) if workflow else set()
    active = await releases.active_release(conn)
    if active is not None:
        out |= hidden_fields(active.workflow, levels)
    return out


def _hidden(section: Mapping[str, Any], levels: Mapping[str, int]) -> bool:
    """Hidden below a level (`hidden_below_level`), or not for this user (`visible_to`, #56)."""
    rule = section.get("hidden_below_level")
    if rule and levels.get(rule["department"], 0) < rule["level"]:
        return True
    return not audience.admits(section.get("visible_to"), levels)


def hidden_fields(workflow: Mapping[str, Any], levels: Mapping[str, int]) -> set[str]:
    """Fields the user never sees in any form (every section placing them is hidden from their
    level): kept out of a task's `show` too."""
    placed: set[str] = set()
    shown: set[str] = set()
    for form in workflow.get("forms", {}).values():
        for section in form["sections"]:
            fields = {cell["field"] for row in section["rows"] for cell in row}
            placed |= fields
            if not _hidden(section, levels):
                shown |= fields
    return placed - shown


def field_labels(workflow: Mapping[str, Any], fields: Iterable[str]) -> dict[str, str]:
    """Each field's label in the release (a task's `show` panel, #92), or a rule table output's
    or a person it reads (issue 498: a person may give one, seeing the other); its key when it has
    none."""
    fields = list(fields)
    known = workflow.get("fields", {})
    given = {
        rule_var(k, o["key"]): f"{t['name']}: {o['key'].replace('_', ' ')}"
        for k, t in (workflow.get("rules") or {}).items()
        for o in t.get("outputs") or []
    }
    if people := groups_shown(workflow, fields):
        given[INITIATOR] = "Started by"
        for name, key in people.items():
            whose = known.get(key, {}).get("label") or given[INITIATOR]
            given[name] = f"{whose}: department and level"
    return {f: known.get(f, {}).get("label") or given.get(f, f) for f in fields}


def field_types(workflow: Mapping[str, Any], fields: Iterable[str]) -> dict[str, str]:
    """Each field's type in the release (a task's `show` panel reads a currency with ₹, #338); a
    field the release doesn't have is left out."""
    known = workflow.get("fields", {})
    return {f: t for f in fields if (t := known.get(f, {}).get("type"))}


def field_units(workflow: Mapping[str, Any], fields: Iterable[str]) -> dict[str, str]:
    """Each field's unit in the release (the `show` panel reads "1,200 sq ft", issue 339); a field
    without one, or one the release doesn't have, is left out."""
    known = workflow.get("fields", {})
    return {f: u for f in fields if (u := known.get(f, {}).get("unit"))}


def without_computed(form: Mapping[str, Any], values: Mapping[str, Any]) -> dict[str, Any]:
    """`values` without any value sent for a computed field (read-only, #53): validation never
    sees one, and `with_computed` adds the API's own after it."""
    props = form["schema"].get("properties", {})
    return {k: v for k, v in values.items() if props.get(k, {}).get("x-zm-type") != "computed"}


def with_computed(
    form: Mapping[str, Any], values: Mapping[str, Any], shown: Iterable[str] | None = None
) -> dict[str, Any]:
    """`values` with each computed field of `form` computed from its formula (#53), whatever was
    sent for it. `shown`: the fields the sender's form shows (all of `form`'s when None). A
    computed field is the sender's to compute only when they could send everything it reads; one
    that reads a field hidden from them keeps its stored value. One that is theirs but can't be
    computed (an input blank or unknown) is null, so a rework that blanks an input doesn't leave
    an older value standing as the latest. Computed fields that read others are computed after
    them (validation refuses loops)."""
    props = form["schema"].get("properties", {})
    computed = {k: p["x-zm-formula"] for k, p in props.items() if p.get("x-zm-formula")}
    # read-only: a value sent for any computed field is never taken, formula or not
    read_only = {k for k, p in props.items() if p.get("x-zm-type") == "computed"}
    out = {k: v for k, v in values.items() if k not in read_only}
    sendable = set(props if shown is None else shown) - read_only
    reads = {k: set().union(*formula.references(formula.parse(e))) for k, e in computed.items()}
    theirs: set[str] = set()
    for _ in range(len(computed)):  # a computed field reading another follows it
        theirs |= {k for k in computed if reads[k] <= sendable | theirs}
    for _ in range(len(computed)):  # enough passes for any chain of computed fields
        for k in sorted(theirs):
            out[k] = formula.compute(computed[k], out)
    return out


def _reads(p: Mapping[str, Any]) -> set[str]:
    """The fields the property's formula reads; none without one."""
    if not p.get("x-zm-formula"):
        return set()
    return set().union(*formula.references(formula.parse(p["x-zm-formula"])))


def as_one_form(forms: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """Every form of a release as one, for a formula that reads another step's field (issue 475):
    with those a formula reads that no form has, which only a connector or an event fills."""
    props = {k: p for f in forms for k, p in f["schema"].get("properties", {}).items()}
    read = {x for p in props.values() for x in _reads(p)}
    return {"schema": {"properties": {x: {} for x in read} | props}}


def recomputed(
    workflow: Mapping[str, Any],
    forms: Mapping[str, Mapping[str, Any]],
    key: str,
    values: Mapping[str, Any],
    current: Mapping[str, Any],
    blank: Collection[str] = (),
    sent_at: Mapping[str, datetime] = {},  # noqa: B006
) -> dict[str, Any]:
    """The computed fields that follow `values`, what step `key` submits, over the case's latest
    ones (`current`), issue 475: those on its own form that read what an earlier step filled,
    which `with_computed` leaves out, and those another step has recorded that read one of
    `values`, itself or through another. One that a form's rule hides by now is cleared. `blank`:
    the fields the sender's form showed without an answer: its own computed fields read them as
    empty, as it showed them, whatever another step recorded. Inside a for-each `current` may be
    another item's (issue 218), so nothing is read from it or written there. `sent_at`: when each
    form was last sent (none: now), for a rule on today that says whether it shows a field (issue
    497): days going by hide nothing that was filled."""
    props = as_one_form(forms.values())["schema"]["properties"]
    reads = {k: _reads(p) for k, p in props.items() if p.get("x-zm-formula")}
    if not reads:
        return {}
    taken = {k: set(r) for k, r in reads.items()}
    for _ in reads:  # enough passes for any chain
        for r in taken.values():
            r |= set().union(*(taken.get(x, ()) for x in r))
    own = reads.keys() & forms.get(key, {}).get("schema", {}).get("properties", {}).keys()
    mine, items = each_filled(workflow, key), _items_fields(workflow)

    def after(
        now: Mapping[str, Any], changed: Collection[str], known: Container[str] = ()
    ) -> dict[str, Any]:
        """The computed fields some form shows, over `now`; `known`: those `now` already has. One
        that reads a `changed` field and no form shows any more is empty, for what reads it too;
        one that can't be worked out (it reads one without a formula) is left out."""
        shown: set[str] = set()
        placed: set[str] = set()
        for name, f in forms.items():
            if on := reads.keys() & f["schema"].get("properties", {}).keys():
                placed |= on
                shown |= on - form_rules.hidden_fields(f["schema"], now, sent_at.get(name))
        gone = {k for k in placed - shown if k not in known and taken[k] & set(changed)}
        cleared = {k: None for k in sorted(gone) if current.get(k) is not None}
        live = {
            k: p if k not in reads or (k in shown and k not in known) else {}
            for k, p in props.items()
        }
        found = with_computed({"schema": {"properties": live}}, {**now, **cleared})
        return cleared | {k: found[k] for k in sorted(shown) if k not in known and k in found}

    sent = {**values, **dict.fromkeys(blank)}
    first = after({**current, **sent}, sent)
    ours = {
        k: v
        for k, v in first.items()
        if k in own and k not in values and not (taken[k] - sent.keys()) & mine
    }
    # the other steps' go by what the case has now: these, and what a blank field left there
    done = {**values, **ours}
    theirs = {
        k: v
        for k, v in after({**current, **done}, done, known=own).items()
        if k in current and k not in items and taken[k] & done.keys() and v != current[k]
    }
    return ours | theirs


async def follow(
    conn: AsyncConnection,
    case: "Case",
    key: str,
    values: Mapping[str, Any],
    release: Any = None,
    asked: Iterable[str] = (),
    at: datetime | None = None,
) -> dict[str, Any]:
    """`values` with the case's computed fields that follow them (`recomputed`). `release`: the
    case's own (`workflow`, `forms`), read here when the caller doesn't hold it. `asked`: the
    fields of the form as the sender saw it. One left out of `values` was blank; when this step
    had answered it before and a formula reads it, that answer is cleared (null), so that no
    formula, here or on a later submit, reads what the form no longer shows.
    Two steps of one case submitted in the same instant don't miss each other's value: a submission
    holds the case's lock (`reassign.moving`) from here until it is saved, so what the engine gets
    is what is saved. `_followed` works it out again at commit, for one the reconciler settles
    later, and for an event's or a connector's value, which doesn't wait for that lock. `at`: when
    `values` were sent, if not now."""
    if release is None:
        release = (
            await conn.execute(
                text("select workflow, forms from app.releases where version = :v"),
                {"v": case.release_version},
            )
        ).one()
    props = as_one_form(release.forms.values())["schema"]["properties"]
    read = {x for p in props.values() for x in _reads(p)}
    if not read:
        return dict(values)
    current = await latest_values(conn, case.id, sorted(props))
    computed = {k for k, p in props.items() if p.get("x-zm-type") == "computed"}
    blank = set(asked) - values.keys() - computed
    # inside a for-each the case's latest value may be another item's: nothing to clear
    if had := {k for k in blank & read if current.get(k) is not None} - each_filled(
        release.workflow, key
    ):
        rows = await conn.execute(
            text(
                "select distinct v.field from app.case_values v"
                " join app.submissions s on s.id = v.submission_id"
                " where v.case_id = :c and s.form_key = :k and v.field = any(:f)"
            ),
            {"c": case.id, "k": key, "f": sorted(had)},
        )
        values = {**values, **{r.field: None for r in rows}}
    sent = await _sent_at(conn, case, release.forms)
    if at is not None:
        sent[key] = at
    else:
        sent.pop(key, None)
    more = recomputed(release.workflow, release.forms, key, values, current, blank, sent)
    return {**values, **more}


async def _sent_at(
    conn: AsyncConnection, case: "Case", forms: Mapping[str, Mapping[str, Any]]
) -> dict[str, datetime]:
    """When the case last sent each of its forms; only read when one has a rule on today."""
    if not any(form_rules.reads_today(f["schema"]) for f in forms.values()):
        return {}
    rows = await conn.execute(
        text(
            "select form_key, max(created_at) as at from app.submissions"
            " where case_id = :c and status in ('completed', 'committed') group by form_key"
        ),
        {"c": case.id},
    )
    return {f"start:{case.flow}": case.created_at} | {r.form_key: r.at for r in rows}


def starts_from(form: Mapping[str, Any]) -> set[str]:
    """The fields of the form that start from another (`default_from`, issue 475), and those they
    start from: what `starting` reads."""
    props = form["schema"].get("properties", {})
    return {
        x
        for k, p in props.items()
        if "x-zm-default-from" in p
        for x in (k, p["x-zm-default-from"]["field"])
    }


def starting(
    form: Mapping[str, Any], found: Mapping[str, Any], unsure: Container[str] = ()
) -> tuple[dict[str, Any], dict[str, Any]]:
    """What the form's `default_from` fields start with (issue 475), from the case's latest
    values `found`, as `(editable, locked)`: the other field's value, or an editable field's own
    once the case has one. `unsure`: the fields hidden from the user, and those whose latest value
    may be another item's; nothing is read from them. A value the field doesn't take is left out:
    it is filled in by hand."""
    props = form["schema"].get("properties", {})
    out: tuple[dict[str, Any], dict[str, Any]] = ({}, {})
    for k, p in props.items():
        if (start := p.get("x-zm-default-from")) is None:
            continue
        locked = start["edit"] == "locked"
        order = [start["field"]] if locked else [k, start["field"]]
        values = [found.get(x) for x in order if x not in unsure]
        value = next((v for v in values if v is not None), None)
        if value is not None and not form_rules.misfits(form["schema"], {k: value}):
            out[locked][k] = value
    return out


def with_locked(form: Mapping[str, Any], locked: Mapping[str, Any]) -> dict[str, Any]:
    """The form with the fields that have a locked value (`starting`) read-only."""
    if not locked:
        return dict(form)
    props = form["schema"]["properties"]
    marked = {k: {**p, "readOnly": True} if k in locked else p for k, p in props.items()}
    return {**form, "schema": {**form["schema"], "properties": marked}}


def read_elsewhere(form: Mapping[str, Any]) -> set[str]:
    """The fields the form's formulas (issue 475) and limits (issue 480) read that it doesn't
    have: an earlier step's."""
    props = form["schema"].get("properties", {})
    limits = {x for p in props.values() for x in limits_from(p.get("x-zm-validate", {})).values()}
    return ({x for p in props.values() for x in _reads(p)} | limits) - props.keys()


UNSEEN_LIMIT = "Not allowed: a limit comes from a value you can't see"


async def asked_limits(ctx: ClientContext, view: "TaskView") -> dict[str, Any]:
    """The case's values that limit the field a rule asks for (issue 492): the step's form has only
    that field. Those hidden from the user (`view.hidden`) too: they hold, but are never told.
    Inside a for-each, not another item's answers (issue 218)."""
    if asked_field(view.form_key) is None or not (reads := read_elsewhere(view.form)):
        return {}
    items = reads & each_filled(view.release.workflow, view.form_key)
    async with ctx.db.connect() as conn:
        found = await latest_values(conn, view.case.id, sorted(reads - items))
        if items:
            rows = await conn.execute(
                text(
                    "select distinct on (v.field) v.field, v.value from app.case_values v"
                    " left join app.submissions s on s.id = v.submission_id"
                    " where v.case_id = :c and v.field = any(:f)"
                    " and (s.item is null or s.item = cast(:i as text))"
                    " order by v.field, v.at desc, v.id desc"
                ),
                {"c": view.case.id, "f": sorted(items), "i": view.item.item_key},
            )
            found |= {r.field: r.value for r in rows}
    return found


def _validate(
    form: Mapping[str, Any],
    values: Mapping[str, Any],
    assignees: Iterable[str] = (),
    *,
    documents: Mapping[str, list[dict[str, Any]]] | None = None,
    people: Mapping[str, Container[str]] | None = None,
    only: Container[str] | None = None,
    given: Mapping[str, Any] | None = None,
) -> None:
    """422 for what the schema refuses, an empty field that assigns a later step, a `user` field
    naming someone outside `people` (field → the ids it may hold, `people_for`), and a document
    value that isn't in `documents`: each document field's confirmed uploads for this slot (#51),
    as form values `{key, sha256, name}`, so a key of another case, task or field, or one never
    confirmed, is refused. `only` (issue 554): a partial answer's fields; what is wrong with any
    other, or with a field left empty, is for whoever submits the step. `given`: the case's
    latest values, for the limits that read them (issue 480)."""
    # a limit may read a field this form computes, which `values` never holds
    known = {**(given or {}), **values}
    known = with_computed(form, known, {*form["schema"].get("properties", {}), *known})
    errors = submission_errors(form["schema"], dict(values), given=known)
    paths = {e["path"] for e in errors}
    for field in sorted(assignees):
        empty = values.get(field) in (None, "", [])
        if field in form["schema"].get("properties", {}) and empty and f"/{field}" not in paths:
            errors.append({"path": f"/{field}", "message": "Required: it assigns a later step"})
    for field in document_fields(form):
        value = values.get(field)
        failed = any(p == f"/{field}" or p.startswith(f"/{field}/") for p in paths)
        mine = (documents or {}).get(field, [])
        if not failed and any(f not in mine for f in _files(value)):
            errors.append({"path": f"/{field}", "message": "Not a file uploaded to this field"})
    for field, allowed in (people or {}).items():
        value = values.get(field)  # a string or a list of strings, or the schema has said so
        if f"/{field}" in paths or value in (None, "", []):
            continue
        # a `multiple` field holds a list: each id is checked as a single one is (#250)
        for i, one in enumerate(value if isinstance(value, list) else [value]):
            if one not in allowed:
                where = f"/{field}/{i}" if isinstance(value, list) else f"/{field}"
                errors.append({"path": where, "message": "Pick someone from the list"})
    if only is not None:
        errors = [e for e in errors if (f := _field_of(e)) in only and not blank(values.get(f))]
    if errors:
        errors.sort(key=lambda e: e["path"])
        raise FormInvalid([FieldError(**e) for e in errors])


def _field_of(error: Mapping[str, str]) -> str:
    """The form's field an error's JSON Pointer is in."""
    return error["path"].split("/")[1].replace("~1", "/").replace("~0", "~")


def blank(value: Any) -> bool:
    return value is None or value in ("", [], {})


def still_missing(form: Mapping[str, Any], values: Mapping[str, Any]) -> list[str]:
    """The labels of the fields the step's submit would still refuse as empty (issue 554), in form
    order. Not the decision and its comment, nor what a lookup's pick fills in."""
    props = form["schema"].get("properties", {})
    errors = submission_errors(
        form["schema"], {k: v for k, v in values.items() if k in props and not blank(v)}
    )
    empty = {f for e in errors if blank(values.get(f := _field_of(e)))}
    filled_in = {t for p in props.values() for t in (p.get("x-zm-lookup") or {}).get("fills", [])}
    decided = {k for k, p in props.items() if p.get("x-zm-type") == "outcome"}
    decided |= {f"{k.removesuffix('_outcome')}_comment" for k in decided}
    return [
        str(p.get("title") or k)
        for k, p in props.items()
        if k in empty and k not in filled_in | decided
    ]


def _shown(form: Mapping[str, Any], values: Mapping[str, Any]) -> dict[str, Any]:
    """`values` without the fields the form's visible_if rules hide (issue 221)."""
    return form_rules.visible_values(form["schema"], values)


async def filled(
    ctx: ClientContext,
    workflow: Mapping[str, Any],
    form: Mapping[str, Any],
    values: Mapping[str, Any],
    case_id: UUID | None = None,
) -> dict[str, Any]:
    """`values` with each lookup's pick checked and its fills copied (`lookups.apply`, S3-56),
    before the form's visible_if rules run over them (S3-56 review). A pick that a rule then
    hides fills nothing: it is dropped and the rest filled again."""
    props = form["schema"].get("properties", {})
    out = await lookups.apply(ctx, workflow, props, values, case_id)
    shown = _shown(form, out)
    dropped = {k for k in values if k in out and k not in shown and lookups.source_of(workflow, k)}
    if dropped:
        rest = {k: v for k, v in values.items() if k not in dropped}
        out = await lookups.apply(ctx, workflow, props, rest, case_id)
    return out


def _files(value: Any) -> list[Any]:
    """A document field's value as its files: a list (a slot with file counts), or one."""
    return value if isinstance(value, list) else [] if value is None else [value]


def document_fields(form: Mapping[str, Any]) -> list[str]:
    """The form's `document` fields (#51)."""
    props = form["schema"].get("properties", {})
    return [f for f, p in props.items() if p.get("x-zm-type") == "document"]


def _document_keys(form: Mapping[str, Any], values: Mapping[str, Any]) -> list[str]:
    """The storage keys the document values in `values` name."""
    out = []
    for field in document_fields(form):
        for value in _files(values.get(field)):
            if isinstance(value, dict) and isinstance(value.get("key"), str):
                out.append(value["key"])
    return out


async def _documents(
    ctx: ClientContext, keys: list[str], slot: str, params: Mapping[str, Any]
) -> dict[str, list[dict[str, Any]]]:
    """The confirmed uploads among `keys` that belong to the slot (`slot`: the fixed condition
    of `submit` or of `start_case`), by field, as form values."""
    if not keys:
        return {}
    async with ctx.db.connect() as conn:
        rows = await conn.execute(
            text(
                "select field, key, sha256, name from app.files"
                f" where status = 'confirmed' and key = any(:keys) and {slot}"
            ),
            {"keys": keys, **params},
        )
        out: dict[str, list[dict[str, Any]]] = {}
        for r in rows:
            out.setdefault(r.field, []).append({"key": r.key, "sha256": r.sha256, "name": r.name})
        return out


def _joined_ids(value: Any) -> str | None:
    """A non-empty list of user ids as `id,id` (within the text column); None for anything
    else."""
    if not isinstance(value, list) or not value:
        return None
    if not all(isinstance(v, str) and _person_uuid(v) is not None for v in value):
        return None
    joined = ",".join(value)
    return joined if len(joined) <= MAX_ENGINE_TEXT else None


def encodes_lists(workflow: Mapping[str, Any]) -> bool:
    """Whether a release's cases send lists, checklists and documents to the engine (#214):
    a release published at schema v2 or later. A v1 release's rules (legacy) were written for
    null there, and a published release never changes what it does."""
    version = workflow.get("schema_version", 1)
    return isinstance(version, int) and version >= 2


def count_names(workflow: Mapping[str, Any]) -> set[str]:
    """The routing names sent from a list field's value: every for-each's item count, and what
    the flows' `{count}` and `{sum}` rules (#214) read, `<field>_count` and `<field>_sum`."""
    return for_each_names(workflow) | rows_vars(list(flat_flows(workflow)))


def for_each_names(workflow: Mapping[str, Any]) -> set[str]:
    """Issue 218: the routing names that are a for-each's item count (`<field>_count`), sent
    from the list field's value; never a field of that name (semantics refuses one)."""
    return {
        count_var(str(block["for_each"]))
        for flow in flat_flows(workflow)
        for stage in flow["stages"]
        for block in blocks_in(stage.get("tasks", []))
        if "for_each" in block
    }


async def with_groups(
    conn: AsyncConnection,
    workflow: Mapping[str, Any],
    values: Mapping[str, Any],
    did: tuple[str, UUID] | None = None,
) -> Mapping[str, Any]:
    """`values` with `<field>_groups` for each user field in it that a rule table or a rule reads
    (issue 498): the groups of the person it names, now. `did`: a step and who submits it, whose
    groups go too when a rule reads them (issue 493)."""
    people = {person_var(k): values[k] for k in sorted(person_inputs(workflow) & values.keys())}
    if did is not None and did[0] in doers_read(workflow):
        people[did_var(did[0])] = did[1]
    if not people:
        return values
    held = await held_groups(conn, workflow, [str(p) for p in people.values() if p])
    return {
        **values,
        **{k: initiator_groups(held.get(str(p), ())) if p else None for k, p in people.items()},
    }


async def held_groups(
    conn: AsyncConnection, workflow: Mapping[str, Any], people: Collection[str]
) -> dict[str, set[str]]:
    """The groups each person holds now, as `Person.groups` has them; the roles, theirs and those
    of whoever they cover today, only for a release with a rule on where a person is (issue 493)."""
    rows = await conn.execute(
        text(
            "select user_id::text as id, department, level, region from app.memberships"
            " where user_id::text = any(:ids)"
        ),
        {"ids": list(people)},
    )
    held: dict[str, set[str]] = {}
    for r in rows:
        held.setdefault(r.id, set()).add(group_id(r.department, r.level))
        if r.region:
            held[r.id].add(region_group(r.department, r.level, r.region))
    if not asks_role(workflow):
        return held
    roles = await conn.execute(
        text(
            "select h.user_id::text as id, h.role from app.role_holders h"
            " where h.user_id::text = any(:ids) union select a.cover::text, h.role"
            " from app.away a join app.role_holders h on h.user_id = a.user_id"
            " join app.users p on p.id = a.user_id and p.status = 'active'"
            " where a.cover::text = any(:ids) and current_date between a.starts_on and a.ends_on"
        ),
        {"ids": list(people)},
    )
    for r in roles:
        held.setdefault(r.id, set()).add(role_group(r.role))
    return held


async def groups_too(
    ctx: ClientContext,
    workflow: Mapping[str, Any],
    values: Mapping[str, Any],
    did: tuple[str, UUID] | None = None,
) -> Mapping[str, Any]:
    """`with_groups` on a connection of its own, when there is anything to read."""
    if not person_inputs(workflow) & values.keys() and (
        did is None or did[0] not in doers_read(workflow)
    ):
        return values
    async with ctx.db.connect() as conn:
        return await with_groups(conn, workflow, values, did)


async def case_counts(
    conn: AsyncConnection, case_ids: list[UUID], workflow: Mapping[str, Any]
) -> dict[UUID, dict[str, float | str | None]]:
    """Each case's value of every `count_names` of `workflow`, from its field's latest value (a
    field never filled counts 0 and has no sum), and the `with_groups` of its people. A form sends
    it as it fills the field; a case that got the field before the for-each or the rule (a move to
    a newer release, a reopen) gets it from here instead."""
    names, people = sorted(count_names(workflow)), sorted(person_inputs(workflow))
    steps = sorted(doers_read(workflow))  # issue 493: who did them last, as they are now
    none = {n: rows_value(n, None) for n in names} | {person_var(k): None for k in people}
    none |= {did_var(s): None for s in steps}
    none |= await limits.current(conn, workflow)  # issue 494: for a case that holds none yet
    out: dict[UUID, dict[str, float | str | None]] = {c: dict(none) for c in case_ids}
    if not none or not case_ids:
        return out
    rows = await conn.execute(
        text(
            "select distinct on (case_id, field) case_id, field, value from app.case_values"
            " where case_id = any(:c) and field = any(:f) order by case_id, field, at desc, id desc"
        ),
        {"c": case_ids, "f": [n.rpartition("_")[0] for n in names] + people},
    )
    for r in list(rows):
        value = await with_groups(conn, workflow, {r.field: r.value})
        out[r.case_id] |= routing_values([*names, *map(person_var, people)], value, counts=names)
    if steps:
        done = await conn.execute(
            text(
                "select distinct on (case_id, task_def_key) case_id, task_def_key, submitted_by"
                " from app.submissions where case_id = any(:c) and task_def_key = any(:t)"
                " and status = 'committed' order by case_id, task_def_key, created_at desc, id desc"
            ),
            {"c": case_ids, "t": steps},
        )
        for r in list(done):
            out[r.case_id] |= await with_groups(  # type: ignore[arg-type]
                conn, workflow, {}, (r.task_def_key, r.submitted_by)
            )
    return out


def routing_values(
    names: Iterable[str],
    values: Mapping[str, Any],
    *,
    encode: bool = True,
    counts: Collection[str] = (),
) -> dict[str, Any]:
    """The routing variables (D5) present in `values`; a name left out is not sent, so it keeps
    what an earlier form set (every one starts as null with the case). With `encode` (a v2
    release, `encodes_lists`), options and checklists go comma-wrapped and a document as its key
    (`engine_value`, #214); other objects and lists, and a string longer than Operaton's text
    column, go as null: the full value stays with us. A list of user ids (a `multiple` user
    field, #250) goes comma-joined, as `operaton:candidateUsers` reads it. A name in `counts`
    (`count_names`) goes as its list field's item count (a Long) or its rows' total, when that
    field is present."""
    out: dict[str, Any] = {}
    for name in names:
        if name in counts:
            base = name.rpartition("_")[0]
            if base in values:
                out[name] = rows_value(name, values[base])
            continue
        if name not in values:
            continue
        value = values[name]
        if (ids := _joined_ids(value)) is not None:
            value = ids
        else:
            value = (
                engine_value(value) if encode else None if isinstance(value, dict | list) else value
            )
        if isinstance(value, str) and len(value) > MAX_ENGINE_TEXT:
            # shortcut: the engine reads such a value as unset; anything evaluating rules on our
            # side (`evaluate`, once something calls it) must drop it the same way
            value = None
        out[name] = value
    return out


# --- cases -----------------------------------------------------------------------------------


@dataclass(frozen=True)
class Case:
    id: UUID
    code: str
    flow: str
    release_version: int
    process_instance_id: str
    created_at: datetime
    started_version: int | None = None
    """The release the case started on (0018); `release_version` moves when it is migrated (#66).
    None where a caller built the case itself (preview)."""
    status_key: str | None = None
    status_label: str | None = None
    """The business status (#231, 0026): what `sets_status` last set, as the release labelled it."""
    archived_at: datetime | None = None
    """Archived then (issue 555): in no list or queue until it is restored."""
    junked_at: datetime | None = None
    """Moved to Junk then (issue 556); still archived."""
    priority: PriorityLevel | None = None
    """The level someone set by hand (issue 558); None: its flow's `priority` says
    (`zm_api.case_priority`)."""


def at_least(case: Case, version: int) -> Case:
    """The case for a step of release `version`: a move has it there before it is recorded."""
    return replace(case, release_version=max(case.release_version, version))


ARCHIVED = "The case is archived: restore it first"


def refuse_archived(case: Case) -> None:
    """Nothing of an archived case (issue 555) changes: 409."""
    if case.archived_at is not None:
        raise Conflict(ARCHIVED)


async def hold_unarchived(conn: AsyncConnection, case_id: UUID) -> None:
    """409 on an archived case, else nobody archives it until `conn`'s transaction ends. The lock
    `uniques` takes later in one, or two writes on a case could wait for each other."""
    found = await conn.execute(
        text("select archived_at from app.cases where id = :c for no key update"), {"c": case_id}
    )
    if (case := found.one_or_none()) is None:
        raise NotFound("No such case")
    if case.archived_at is not None:
        raise Conflict(ARCHIVED)


_CASE_COLUMNS = (
    "id, code, flow_key as flow, release_version, process_instance_id, created_at, started_version,"
    " status_key, status_label, archived_at, junked_at, priority"
)


async def _next_seq(ctx: ClientContext, pattern: str) -> int:
    """Next number for a case-code pattern; per pattern, so flows sharing one never collide."""
    async with ctx.db.begin() as conn:
        return (
            await conn.execute(
                text(
                    "insert into app.case_counters (pattern, last) values (:p, 1)"
                    " on conflict (pattern) do update set last = app.case_counters.last + 1"
                    " returning last"
                ),
                {"p": pattern},
            )
        ).scalar_one()


async def _active(conn: AsyncConnection) -> ReleaseRow:
    release = await releases.active_release(conn)
    if release is None:
        raise Conflict("Nothing has been published for this workspace yet")
    return release


async def _insert_values(
    conn: AsyncConnection,
    case_id: UUID,
    values: Mapping[str, Any],
    release_version: int,
    submission_id: UUID | None,
) -> None:
    if not values:
        return
    # `now()` is when the transaction began: one that waited for the case's lock would write its
    # values as older than those it waited for. A start's are the case's first, made with it.
    at = "now()" if submission_id is None else "clock_timestamp()"
    await conn.execute(
        text(
            "insert into app.case_values (case_id, field, value, release_version, submission_id,"
            f" at) values (:c, :f, :v, :r, :s, {at}) on conflict (submission_id, field) do nothing"
        ).bindparams(bindparam("v", type_=JSONB)),
        [
            {"c": case_id, "f": f, "v": v, "r": release_version, "s": submission_id}
            for f, v in values.items()
        ],
    )


async def save_step(
    conn: AsyncConnection,
    case: "Case",
    *,
    key: str,
    source: str,
    form_key: str,
    values: Mapping[str, Any],
    by: UUID,
    outcome: str | None = None,
    comment: str | None = None,
) -> UUID | None:
    """A committed submission no form made: an event's (issue 244) or a connector's (#245).
    `source` names the run; None when that run already left one."""
    saved = (
        await conn.execute(
            text(
                "insert into app.submissions (case_id, task_def_key, operaton_task_id, form_key,"
                ' release_version, "values", status, submitted_by, idempotency_key, outcome,'
                " comment) values (:c, :k, :src, :f, :rv, :vals, 'committed', :by, :src, :o, :m)"
                " on conflict do nothing returning id"
            ).bindparams(bindparam("vals", type_=JSONB)),
            {
                "c": case.id,
                "k": key,
                "src": source,
                "f": form_key,
                "rv": case.release_version,
                "vals": dict(values),
                "by": by,
                "o": outcome,
                "m": comment,
            },
        )
    ).scalar_one_or_none()
    if saved is not None:
        # refused before the engine hears of it (#481); `settle` once the values are in
        await uniques.claim(conn, case.id, values)
        await _insert_values(conn, case.id, values, case.release_version, saved)
        await uniques.settle(conn, case.id)
        await _version_files(conn, case.id, values)
    return saved


def rule_result(workflow: Mapping[str, Any], task: Mapping[str, Any]) -> tuple[str, str, Any]:
    """Of the external task after a rule step that collects (issue 557): the step's id, the field
    its table fills and what the rows it matched give."""
    step = step_id(str(task["activityId"]))
    rule = next(
        i["rule"]
        for flow in flat_flows(workflow)
        for stage in flow["stages"]
        for i in steps_in(stage["tasks"])
        if i.get("id") == step and "rule" in i
    )
    table = workflow["rules"][rule]
    rows = json.loads(task["variables"][found_var(step)]["value"])
    return step, table["into"], collected(table, rows)


async def step_routing(
    conn: AsyncConnection, case: "Case", key: str, values: Mapping[str, Any]
) -> dict[str, Any]:
    """The values a rule of the case's release reads (D5) of what `key` fills (a connector step's
    id, or `event:<key>`): only those reach the engine."""
    row = (
        await conn.execute(
            text("select workflow, routing_vars from app.releases where version = :v"),
            {"v": case.release_version},
        )
    ).one()
    values = await with_groups(conn, row.workflow, values)
    if key.startswith("event:"):
        return event_routing(row.workflow, row.routing_vars, key[6:], values)
    return _routing(row.workflow, row.routing_vars, key, values)


def _routing(
    workflow: Mapping[str, Any],
    routing_vars: Mapping[str, Any],
    key: str,
    values: Mapping[str, Any],
) -> dict[str, Any]:
    names = set(routing_vars.get(key, []))
    counts = count_names(workflow)
    return routing_values(names, values, encode=encodes_lists(workflow), counts=counts)


def event_routing(
    workflow: Mapping[str, Any],
    routing_vars: Mapping[str, Any],
    key: str,
    values: Mapping[str, Any],
) -> dict[str, Any]:
    """The values of event `key` a rule of the release reads (issue 391): what the webhook, a
    person marking it received and the sandbox send the engine."""
    return _routing(workflow, routing_vars, f"event:{key}", values)


def file_in(values: str, file: str) -> str:
    """SQL: the jsonb `values` hold the upload `file` (a row of `app.files`) as the value of its own
    document field, one file or a list of them. Its key anywhere else is only text."""
    return (
        f"jsonb_path_exists({values} -> {file}.field, '$.key ? (@ == $k)',"
        f" jsonb_build_object('k', {file}.key))"
    )


FILES_LOCK = "zm_files_cleanup"
"""The advisory lock between submits and the storage cleanup (#178). A submit holds it shared
while it records the submission, or the colleague's answer, that holds its uploads. The cleanup
holds it exclusively while it deletes uncommitted uploads, so it never deletes one that either has
just taken."""
FILE_GONE = "A file on this form is no longer available; upload it again"


class FileTaken(Exception):
    """An upload on the form went away first: a start upload another case claimed (the same start
    form sent twice at once), or an old one the storage cleanup (#178) removed."""


async def _hold(conn: AsyncConnection, keys: list[str]) -> None:
    """In the transaction that records a submission holding `keys`, before it does: wait for a
    running storage cleanup to finish, then check each upload is still there. Validation read
    them earlier, outside this transaction."""
    if not keys:
        return
    await conn.execute(text("select pg_advisory_xact_lock_shared(hashtext(:k))"), {"k": FILES_LOCK})
    found = (
        await conn.execute(
            text("select count(*) from app.files where key = any(:k) and status = 'confirmed'"),
            {"k": keys},
        )
    ).scalar_one()
    if found != len(set(keys)):
        raise FileTaken


async def _claim(conn: AsyncConnection, case_id: UUID, keys: list[str], user_id: UUID) -> None:
    """Give the user's start uploads to the new case, in its transaction (S3-D3), each as version
    1 of its field; keys never move."""
    if not keys:
        return
    claimed = await conn.execute(
        text(
            "update app.files set case_id = :c, version = 1 where key = any(:k)"
            " and case_id is null and uploaded_by = :u and status = 'confirmed'"
        ),
        {"c": case_id, "k": keys, "u": user_id},
    )
    if claimed.rowcount != len(set(keys)):
        raise FileTaken


def start_hash(flow_key: str, values: Mapping[str, Any]) -> str:
    """What a start request asked for, to tell a retry from a new request under an old key."""
    body = json.dumps({"flow": flow_key, "values": values}, sort_keys=True, default=str)
    return hashlib.sha256(body.encode()).hexdigest()


async def _started_with(
    conn: AsyncConnection, user_id: UUID, start_key: str
) -> tuple[Case, str | None] | None:
    row = await conn.execute(
        text(
            f"select {_CASE_COLUMNS}, start_hash from app.cases"
            " where created_by = :u and start_key = :k"
        ),
        {"u": user_id, "k": start_key},
    )
    found = row.mappings().one_or_none()
    if found is None:
        return None
    found = dict(found)
    return Case(**{k: v for k, v in found.items() if k != "start_hash"}), found["start_hash"]


def _same_start(first: tuple[Case, str | None], flow_key: str, values: Mapping[str, Any]) -> Case:
    """The first request's case, if this one is its retry: the same flow and values."""
    case, asked = first
    if case.flow != flow_key:
        raise Conflict("This Idempotency-Key started another flow's case; send a new key")
    if asked is not None and asked != start_hash(flow_key, values):
        raise Conflict(
            f"This Idempotency-Key already started {case.code} with other values; send a new key"
        )
    return case


async def start_case(
    ctx: ClientContext,
    user_id: UUID,
    flow_key: str,
    values: Mapping[str, Any],
    start_key: str | None = None,
    *,
    check_starter: bool = True,
    record: Callable[[AsyncConnection, UUID], Awaitable[None]] | None = None,
) -> tuple[Case, bool]:
    """Start a case of `flow_key` on the active release, as its initiator. `check_starter=False`
    skips the starter-group check: a linked start (#223), where the parent flow's step is the
    permission. With `start_key` (the
    request's Idempotency-Key, #184), a repeat by the same user with the same values returns the
    case the first one started (other values: 409); the bool says whether this call started it.
    Requests with one key run one at a time: a retry sent while the first is still running (a
    server slower than the browser's wait) waits for it, so it never starts a second process.
    `record` writes what else says of a new case, with its id, in the transaction that saves it."""
    if start_key is None:
        return await _start_case(ctx, user_id, flow_key, values, None, check_starter, record=record)
    async with ctx.db.begin() as conn:
        # held until the first request's case is committed (its own transaction, below)
        await conn.execute(
            text("select pg_advisory_xact_lock(hashtext(:k))"),
            {"k": f"zm_start:{user_id}:{start_key}"},
        )
        return await _start_case(
            ctx, user_id, flow_key, values, start_key, check_starter, conn, record
        )


async def _start_case(
    ctx: ClientContext,
    user_id: UUID,
    flow_key: str,
    values: Mapping[str, Any],
    start_key: str | None,
    check_starter: bool = True,
    held: AsyncConnection | None = None,
    record: Callable[[AsyncConnection, UUID], Awaitable[None]] | None = None,
) -> tuple[Case, bool]:
    async with ctx.db.connect() as conn:
        # before validation: the first request claimed the form's uploads, so a retry's values
        # would no longer pass
        if start_key is not None and (first := await _started_with(conn, user_id, start_key)):
            return _same_start(first, flow_key, values), False
        me = await person(conn, user_id)
        release = await _active(conn)
    flow = startable_flow(release, flow_key, me.groups, check_starter=check_starter)
    ups = initiator_up(release.workflow, flow, me.groups)
    key = f"start:{flow_key}"
    form = visible_form(release.forms[key], me.levels)
    values = without_computed(release.forms[key], values)
    # a lookup's pick is checked and its fills copied first, so the visible_if rules and the
    # validation see the filled values (S3-56 review); a field its rule hides is then cleared
    values = _shown(form, await filled(ctx, release.workflow, form, values))
    uploads = _document_keys(form, values)
    documents = await _documents(
        ctx,
        uploads,
        "case_id is null and flow_key = :f and task_def_key = 'start' and uploaded_by = :u",
        {"f": flow_key, "u": user_id},
    )
    _validate(
        form,
        values,
        assignee_fields(flow),
        documents=documents,
        people=await people_for(ctx, flow, form, values),
    )
    # computed after validation, over the release's whole form: a computed field in a section
    # hidden from this user is still the case's when its inputs are what they sent (#53)
    values = with_computed(release.forms[key], values, form["schema"].get("properties", {}))
    # issue 256: before the case number is taken, a missing manager refuses the start
    bosses = await managers(ctx, flow, "initiator", user_id)
    bosses |= await field_managers(ctx, flow, values)
    told = await groups_too(ctx, release.workflow, values)

    # #481: refused before a number is taken or the engine starts anything; nobody else can take
    # the values until the case is recorded
    async with uniques.guard(ctx, flow_key, values, user_id, held):
        pattern = flow["case_code"]["pattern"]
        code = case_code(pattern, await _next_seq(ctx, counter_key(pattern)))
        engine_values = {
            **dict.fromkeys(flow_routing_names(release.routing_vars, flow)),
            **routing_values(
                release.routing_vars.get(key, []),
                told,
                encode=encodes_lists(release.workflow),
                counts=count_names(release.workflow),
            ),
            # set after Operaton's own `initiator` (the service account): ours wins (#26 plan)
            "initiator": str(user_id),
            "initiator_groups": initiator_groups(me.groups),
            **await limits.at_start(ctx, release.workflow),
            **ups,
            **bosses,
        }
        # the active release's own definition, not the latest by key: a deploy whose release
        # wasn't recorded (a publish that failed halfway) must not get cases
        definition = await ctx.operaton.definition_in(
            release.deployment_id, release.process_keys[flow_key]
        )
        try:
            instance = await ctx.operaton.start(
                definition["id"], business_key=code, values=engine_values
            )
        except OperatonError as e:
            if refused(e):
                raise
            # no clear answer: the engine may have started it anyway; find it by its code
            found = await ctx.operaton.find_instances(
                {"businessKey": code, "processDefinitionId": definition["id"]}
            )
            if not found:
                raise ServiceUnavailable(
                    "The process engine didn't answer; start the case again"
                ) from e
            instance = found[0]
        try:
            async with ctx.db.begin() as conn:
                row = (
                    (
                        await conn.execute(
                            text(
                                "insert into app.cases (flow_key, code, release_version,"
                                " process_instance_id, created_by, start_key, start_hash)"
                                f" values (:f, :c, :r, :p, :u, :k, :h) returning {_CASE_COLUMNS}"
                            ),
                            {
                                "f": flow_key,
                                "c": code,
                                "r": release.version,
                                "p": instance["id"],
                                "u": user_id,
                                "k": start_key,
                                "h": start_hash(flow_key, values) if start_key else None,
                            },
                        )
                    )
                    .mappings()
                    .one()
                )
                await _insert_values(conn, row["id"], values, release.version, None)
                await uniques.settle(conn, row["id"], locked=True)
                await _claim(conn, row["id"], uploads, user_id)
                if record is not None:
                    await record(conn, row["id"])
        except (SQLAlchemyError, OSError, FileTaken) as e:
            try:  # don't leave a running case nobody can see
                await ctx.operaton.delete_process_instance(instance["id"])
            except ApiError:
                _log.exception(
                    "orphan process instance %s for case %s",
                    instance["id"],
                    code,
                    extra={"client": ctx.client.slug},
                )
            if start_key is not None and isinstance(e, IntegrityError):
                # the same key raced us in (cases_start_key): theirs is the case
                async with ctx.db.connect() as conn:
                    first = await _started_with(conn, user_id, start_key)
                if first is not None:
                    return _same_start(first, flow_key, values), False
            if isinstance(e, FileTaken):
                raise Conflict(FILE_GONE) from e
            raise ServiceUnavailable("Couldn't record the case; start it again") from e
    return Case(**row), True


async def _cases_by_code(conn: AsyncConnection, codes: Iterable[str]) -> dict[str, Case]:
    """The cases by code. One that is being deleted for good (issue 556) is already gone here, so
    nothing opens or changes it."""
    rows = await conn.execute(
        text(
            f"select {_CASE_COLUMNS} from app.cases"
            " where code = any(:codes) and deleting_at is null"
        ),
        {"codes": sorted(set(codes))},
    )
    return {r["code"]: Case(**r) for r in rows.mappings()}


async def _workflows(conn: AsyncConnection, versions: Iterable[int]) -> dict[int, dict[str, Any]]:
    rows = await conn.execute(
        text("select version, workflow from app.releases where version = any(:v)"),
        {"v": sorted(set(versions))},
    )
    return {r.version: r.workflow for r in rows}


# --- tasks -----------------------------------------------------------------------------------


@dataclass(frozen=True)
class TaskItem:
    id: str
    name: str
    flow: str
    case_code: str
    stage: str | None
    created: datetime
    assignee: str | None
    form_key: str | None
    due: datetime | None = None
    """When the task is due (its SLA, #219); None without one. A held case's moves on with the
    hold (issue 521), as the resume will move it."""
    assignee_name: str | None = None
    """Who holds it, by name: "With <name>" for anyone else (#232)."""
    priority: int = 50
    """25 low, 50 normal (the default), 75 high, 100 urgent: the step's own (#250), else its case's
    (issue 558)."""
    follow_up: datetime | None = None
    """Until when the holder put it aside (#250); None: no follow-up."""
    item: str | None = None
    """The item it is for, inside a for-each block (issue 218): a store, a vendor; else None."""
    kind: Literal["step", "missing_details", "missing_approval"] = "step"
    """#424: a request for missing details (`zm_api.missing_details`) has the request's id.
    Issue 844: one for a missing approval (`zm_api.approval_requests`) opens as a task does."""
    release_version: int | None = None
    """A missing-details request's: the release that asked for them."""
    item_key: str | None = None
    """Tells its item from the block's others, on a later round too (issue 474, `item_key`)."""
    business_code: str | None = None
    """Its case's, if the viewer may see it (issue 482); only the inbox fills it."""
    decision: bool = False
    """An approval step, or one with buttons to pick from (`approvals.decides`)."""
    on_hold: bool = False
    """Its case is on hold: nothing can be submitted until it resumes."""
    held: bool = False
    """Someone has it whom the viewer may not know (issue 712): no `assignee` then."""
    sending: Literal["waiting", "begun"] | None = None
    """The viewer submitted it, and it is saved but not at the next step yet (issue 747): `waiting`
    for its turn, when they can still take it back (`sending.take_back`), or `begun`."""

    def unnamed(self) -> "TaskItem":
        """Without who has it, only that someone does."""
        return replace(self, assignee=None, assignee_name=None, held=self.assignee is not None)


def priority_label(priority: int) -> str:
    """The inbox's word for a priority (#250)."""
    if priority >= 100:
        return "Urgent"
    if priority >= 75:
        return "High"
    return "Low" if priority <= 25 else "Normal"


def _form_key(task: Mapping[str, Any]) -> str:
    """The release's form key: the compiler sets `zm:<task id>` on every user task."""
    return (task.get("formKey") or "").removeprefix("zm:") or task["taskDefinitionKey"]


async def _items(
    ctx: ClientContext, tasks: list[Json], flow: str | None, *, archived: bool = False
) -> list[tuple[TaskItem, Case, dict[str, Any] | None]]:
    """Tasks → (item, case, stage), in one Operaton call and two queries whatever the count.
    `TaskDto` has no business key, so it comes from the tasks' process instances (stage processes
    get it from their call activity). Tasks of no case of ours are left out, and those of an
    archived case (issue 555) unless `archived`. A task inside a
    for-each block costs one engine call each and one query (`_for_each_items`)."""
    from zm_api import case_controls, case_priority, more_time  # they read this module

    instances = await ctx.operaton.process_instances(
        sorted({t["processInstanceId"] for t in tasks if t.get("processInstanceId")})
    )
    business = {i["id"]: i.get("businessKey") for i in instances}
    async with ctx.db.connect() as conn:
        cases = await _cases_by_code(conn, [k for k in business.values() if k])
        workflows = await _workflows(conn, [c.release_version for c in cases.values()])
        holders = await names_of(
            conn, {u for t in tasks if (u := _person_uuid(t.get("assignee"))) is not None}
        )
        levels = await case_priority.levels(conn, cases.values(), workflows)
        held = {business.get(t.get("processInstanceId")) for t in tasks if t.get("suspended")}
        ids = [c.id for c in cases.values() if c.code in held]
        on_hold = await pauses.holds(conn, ids) if ids else {}
        # issue 720: time given during the hold, which the engine takes only on the resume
        agreed = await more_time.agreed_dues(conn, ids) if ids else {}
    slas = {
        cases[code].release_version: case_controls.task_slas(
            workflows.get(cases[code].release_version) or {}
        )
        for code in on_hold
    }
    own = {v: case_priority.own_steps(wf) for v, wf in workflows.items()} if levels else {}
    out = []
    in_blocks: dict[str, str] = {}
    in_order: set[str] = set()
    for t in tasks:
        case = cases.get(business.get(t.get("processInstanceId")) or "")
        if case is None or (flow is not None and case.flow != flow):
            continue
        if case.archived_at is not None and not archived:
            continue
        workflow = workflows.get(case.release_version)
        stage = stage_of(workflow, t["taskDefinitionKey"]) if workflow else None
        due, hold = time_or_none(t.get("due")), on_hold.get(case.code)
        # shortcut: a working-day one moves by calendar time until the resume sets it exactly
        if (
            due is not None
            and hold is not None
            and not case_controls.dated(slas[case.release_version].get(t["taskDefinitionKey"], {}))
        ):
            was = (hold.dues or {}).get(t["id"])  # a resume that failed part-way moved some
            due = time_of(was) + hold.held if was else due + hold.held - hold.moved
        due = agreed.get(t["id"], due)
        item = TaskItem(
            id=t["id"],
            name=t.get("name") or t["taskDefinitionKey"],
            flow=case.flow,
            case_code=case.code,
            stage=stage["key"] if stage else None,
            created=time_of(t["created"]),
            assignee=t.get("assignee"),
            form_key=t.get("formKey"),
            due=due,
            assignee_name=holders.get(t["assignee"]) if t.get("assignee") else None,
            priority=case_priority.for_step(
                levels.get(case.id),
                t.get("priority", 50),
                sets_own=t["taskDefinitionKey"] in own.get(case.release_version, ()),
            ),
            follow_up=time_or_none(t.get("followUpDate") or t.get("followUp")),
            decision=approvals.decides(workflow or {}, t["taskDefinitionKey"]),
            on_hold=bool(t.get("suspended")),
        )
        out.append((item, case, stage))
        block = _for_each_block(workflow, t["taskDefinitionKey"]) if workflow else None
        if block is not None:
            in_blocks[t["id"]] = str(block["for_each"])
            if block.get("order") == "sequential":  # issue 262
                in_order.add(t["id"])
    return await _for_each_items(ctx, out, workflows, in_blocks, in_order) if in_blocks else out


LABEL_CALLS = 8
"""How many `loopCounter` reads one task list sends to the engine at once (issue 218)."""


def item_key(field: Mapping[str, Any], value: Any, n: int) -> str:
    """What a submission inside a for-each records as its item (issue 474): an option's id (two may
    share a label), a row's label, or the row itself where the label is only its place ("Row 2").
    Two alike are told apart by their place in this very list: once the list changes, neither is
    taken for the other."""
    # labelled by its id, an option reads as it
    options = [{"id": o["id"], "label": o["id"]} for o in field.get("options") or []]
    labels = for_each_items({**field, "options": options}, value)

    def one(i: int) -> str:
        row = value[i] if isinstance(value, list) else None
        if isinstance(row, dict) and not row.get("label"):
            return json.dumps(row, sort_keys=True)
        return labels[i]

    keys = [one(i) for i in range(len(labels))]
    if keys.count(keys[n]) == 1:
        return keys[n]
    return json.dumps([n, value], sort_keys=True)


async def _for_each_items(
    ctx: ClientContext,
    found: list[tuple[TaskItem, Case, dict[str, Any] | None]],
    workflows: Mapping[int, dict[str, Any]],
    keys: Mapping[str, str],
    in_order: Collection[str] = (),
) -> list[tuple[TaskItem, Case, dict[str, Any] | None]]:
    """Each task inside a for-each block (`keys`: task id → the block's field) named with its
    item (issue 218): the case's value of the field at the task's `loopCounter`, the engine's
    instance number; in a sequential block (`in_order`, issue 262) with its place too, "Item 2
    of 5: <item>". One engine call per such task, `LABEL_CALLS` at a time; a task whose call
    fails keeps no label rather than failing the list.
    shortcut: the label reads the field's latest value, so a correction of the list while the
    block runs shifts the labels; snapshot the items at the block's start if that happens."""
    gate = asyncio.Semaphore(LABEL_CALLS)

    async def counter(task_id: str) -> Any:
        async with gate:
            try:
                return await ctx.operaton.task_variable(task_id, "loopCounter")
            except ApiError:
                _log.warning("no item label for a for-each task: the engine call failed")
                return None

    counters = await asyncio.gather(*(counter(task_id) for task_id in keys))
    async with ctx.db.connect() as conn:
        rows = await conn.execute(
            text(
                "select distinct on (case_id, field) case_id, field, value from app.case_values"
                " where case_id = any(:c) and field = any(:f) order by case_id, field, at desc,"
                " id desc"
            ),
            {"c": sorted({c.id for _, c, _ in found}), "f": sorted(set(keys.values()))},
        )
        values = {(r.case_id, r.field): r.value for r in rows}
    at = dict(zip(keys, counters, strict=True))
    out = []
    for item, case, stage in found:
        n, field = at.get(item.id), keys.get(item.id)
        if isinstance(n, int) and field is not None:
            defs = workflows[case.release_version].get("fields", {})
            picked = values.get((case.id, field))
            labels = for_each_items(defs.get(field) or {}, picked)
            if 0 <= n < len(labels):
                key = item_key(defs.get(field) or {}, picked, n)
                label = labels[n]
                if item.id in in_order:
                    label = f"Item {n + 1} of {len(labels)}: {label}"
                item = replace(item, item=label, item_key=key)
        out.append((item, case, stage))
    return out


def team_groups(workflow: Mapping[str, Any] | None, me: Person) -> set[str]:
    """Every level group of each department where the user is level 2 or above."""
    levels = _org_levels(workflow) if workflow else {}
    out: set[str] = set()
    for dept, level in me.levels.items():
        if level >= 2:
            found = level_groups(levels, dept, 1, or_above=True)
            out |= set(found) or {group_id(dept, n) for n in range(1, level + 1)}
    return out


async def team_members(conn: AsyncConnection, departments: Iterable[str]) -> list[UUID]:
    """The active people with a membership in one of `departments`, whose named-candidate steps
    (`candidateUser`) a lead sees under `team` (#250)."""
    found = sorted(set(departments))
    if not found:
        return []
    rows = await conn.execute(
        text(
            "select distinct m.user_id from app.memberships m join app.users u on u.id = m.user_id"
            " where u.status = 'active' and m.department = any(:d)"
        ),
        {"d": found},
    )
    return sorted(r.user_id for r in rows)


NO_TEAM = "Team tasks are for level 2 and above, and for whoever a flow's policy names"


async def list_tasks(
    ctx: ClientContext,
    user_id: UUID,
    scope: Literal["mine", "team"] = "mine",
    flow: str | None = None,
    case: str | None = None,
    *,
    archived: bool = False,
) -> list[TaskItem]:
    """`mine`: assigned to the user, or unassigned and offered to one of their groups. `team`:
    the others' steps the flow's policy lets them see (`team.find`); 403 for someone below level 2
    whom no policy names. Only what opening it would show (#56): its case in their scope.
    `archived`, for `mine`: those of archived cases (issue 555) too, to tell which cases are
    theirs; no list shows them."""
    from zm_api import approval_requests, missing_details, team  # they read this module

    if scope == "team":
        led = await team.find(ctx, user_id, flow, case)
        if led is None:
            raise Forbidden(NO_TEAM)
        # #424: the missing details asked of them, beside their steps
        details = await missing_details.items(ctx, led.groups, map(str, led.members), flow, case)
        steps = led.steps + [team.of_details(led.active, d) for d in details]
        return by_urgency(s.item for s in await team.in_scope(ctx, led.me, steps, flow, case))
    async with ctx.db.connect() as conn:
        me = await person(conn, user_id)
    queries: list[dict[str, Any]] = [{"assignee": str(user_id)}]
    if me.groups:  # an empty candidateGroups list is an error in Operaton
        queries.append({"candidateGroups": sorted(me.groups), "unassigned": True})
    # named candidates (`people_from_field`, #250): offered to the person, not a group
    queries.append({"candidateUser": str(user_id), "unassigned": True})
    for q in queries:
        if case is not None:
            q["processInstanceBusinessKey"] = case
        q["sorting"] = [{"sortBy": "created", "sortOrder": "asc"}]
    found: dict[str, Json] = {}
    for result in await asyncio.gather(*(ctx.operaton.all_tasks(q) for q in queries)):
        for t in result:
            found.setdefault(t["id"], t)
    ordered = sorted(found.values(), key=lambda t: (t["created"], t["id"]))
    items = [item for item, _, _ in await _items(ctx, ordered, flow, archived=archived)]
    asked = [str(user_id)]
    items += await missing_details.items(ctx, me.groups, asked, flow, case, archived=archived)
    items += await approval_requests.items(ctx, me.groups, asked, flow, case)
    return by_urgency(items)


def by_urgency(items: Iterable[TaskItem]) -> list[TaskItem]:
    """An inbox's order."""
    # most urgent first, then the earlier due date (none last), then the oldest (#250)
    never = datetime.max.replace(tzinfo=UTC)
    return sorted(items, key=lambda i: (-i.priority, i.due or never, i.created, i.id))


@dataclass(frozen=True)
class TaskView:
    item: TaskItem
    task: Json
    case: Case
    release: ReleaseRow
    me: Person
    editable: bool
    form_key: str
    form: dict[str, Any]
    """The form as this user sees it: `{schema, layout}`."""
    hidden: frozenset[str] = frozenset()
    """Fields hidden from this user by the task's release or the active one (`hidden_now`), read
    once with the task so a route needn't fetch the active release again."""
    assignee_name: str | None = None
    """Who holds the task, by name (#232)."""
    read_only_reason: str | None = None
    """Why a task the user is a candidate for is read-only to them: separation of duties (#217)."""
    unique: tuple[Rule, ...] = ()
    """The live release's unique rules that bind the case (#481)."""
    offered: frozenset[tuple[str | None, str | None]] = frozenset()
    """Who the task was offered to (`offered_to`) when it was opened; empty for its holder."""
    own_work: bool = False
    """Issue 503: an approval of their own work, theirs to decide with a reason (the form asks for
    it) because nobody else can."""
    entries: int | None = None
    """Issue 844: of a missing approval, a number that is another once it is asked for others."""


def offered_to(links: Iterable[Mapping[str, Any]]) -> frozenset[tuple[str | None, str | None]]:
    """Identity links as (group, person) pairs, to tell whether they changed (issue 506)."""
    return frozenset((x.get("groupId"), x.get("userId")) for x in links)


def may_open(
    me: Person,
    task: Mapping[str, Any],
    candidates: set[str],
    stage_department: str | None,
    candidate_users: Container[str] = (),
    standing: takeover.Standing | None = None,
    before: Iterable[str] = (),
) -> bool:
    """True if the user can submit the task, False if they can only read it; NotFound (never
    403, so ids don't leak) if they may not see it at all. `standing`: what the flow's policy
    gives them on a step that isn't theirs (issue 501); None: level 2 and above of its department
    read it. `before`: the groups that had it before it was given to several people (issue 712)."""
    assignee = task.get("assignee")
    if assignee == str(me.id):
        return True
    if task.get("owner") == str(me.id) and task.get("delegationState") == "PENDING":
        return False  # asked a colleague: theirs to read until the answer hands it back (#553:
        # once resolved the owner is no one's claim to a step another person holds)
    if candidates & me.groups or str(me.id) in candidate_users:
        return assignee is None
    if standing == "refused":
        raise NotFound("No such task")
    if standing is not None:
        return standing == "takes" and assignee is None
    departments = {g.partition("__L")[0] for g in (*candidates, *before)}
    if stage_department:
        departments.add(stage_department)
    if any(me.levels.get(d, 0) >= 2 for d in departments):
        return False
    raise NotFound("No such task")


async def open_task(ctx: ClientContext, user_id: UUID, task_id: str) -> TaskView:
    from zm_api import approval_requests  # it reads this module

    if approval_requests.is_one(task_id):  # issue 844: a missing approval
        return await approval_requests.open_task(ctx, user_id, task_id)
    task = await ctx.operaton.get_task(task_id)  # another client's id doesn't exist here: 404
    async with ctx.db.connect() as conn:
        me = await person(conn, user_id)
        active = await releases.active_release(conn)
    newly = hidden_fields(active.workflow, me.levels) if active is not None else set()
    found = await _items(ctx, [task], None)
    if not found:
        raise NotFound("No such task")
    item, case, stage = found[0]
    candidates: set[str] = set()
    candidate_users: set[str] = set()
    links: list[Json] = []
    asking = task.get("owner") == str(user_id) and task.get("delegationState") == "PENDING"
    release: ReleaseRow | None = None
    standing = None
    before: set[str] = set()
    if task.get("assignee") != str(user_id):
        links = await ctx.operaton.identity_links(task_id)
        candidates = {link["groupId"] for link in links if link.get("groupId")}
        candidate_users = {link["userId"] for link in links if link.get("userId")}
        theirs = asking or bool(candidates & me.groups) or str(user_id) in candidate_users
        if not theirs:  # someone else's: the flow's policy says whether they see it (issue 501)
            from zm_api import reassign  # it reads this module

            release = await releases.release_for_task(ctx, task["processDefinitionId"])
            standing = await reassign.standing_on(ctx, me, release.workflow, task, case)
            if standing is None and candidate_users:
                from zm_api import handovers  # it reads this module

                first = await handovers.first_of(ctx, task_id)
                before = first.links["groupId"] if first else set()
    department = stage["department"] if stage else None
    editable = may_open(me, task, candidates, department, candidate_users, standing, before)
    if (not editable or standing is not None) and not asking:
        # one they may submit is theirs; one they may only read, or only take because the policy
        # names them, needs its case in their scope (#56), here so that every route opening a task
        # (read, files, reassign) checks it
        from zm_api import cases  # cases imports this module

        if not await cases.visible(ctx, user_id, case, me.levels):
            raise NotFound("No such task")
    if release is None:
        release = await releases.release_for_task(ctx, task["processDefinitionId"])
    key = _form_key(task)
    if key not in release.forms:
        raise NotFound("This task has no form in its release")
    from zm_api import barred  # it reads this module

    # they may read it, not claim or submit it: separation of duties, or one instance of a step each
    reason, own_work = await barred.refusal(ctx, user_id, release.workflow, task, case, editable)
    editable = editable and reason is None
    # the active release's rules hide a field from readers; whoever must do the step still fills
    # what its own release asks of them, or it could be submitted without a required value
    form = visible_form(release.forms[key], me.levels, () if editable else newly)
    # a rule needs what such a step asks for, whatever the case's age
    if asked_field(task["taskDefinitionKey"]) is None:
        form = binding(form, release.workflow.get("fields", {}), case.started_version)
    form = await documents_asked(ctx, form, case.id)
    if own_work:
        form = barred.with_reason(form, key)
    hidden = frozenset(newly | hidden_fields(release.workflow, me.levels))  # as `hidden_now`
    flow = _flow(release.workflow, case.flow)
    if flow is not None and not asking and task.get("assignee") != str(user_id):
        from zm_api import holders  # it reads this module

        if holders.decided_by(release.workflow, flow, task["taskDefinitionKey"], hidden):
            step = holders.OpenStep(case.code, task["taskDefinitionKey"], task.get("assignee"))
            on = {case.code: holders.Viewed(case.id, release.workflow, flow, hidden)}
            if not await holders.supervised(ctx, me, on, [step]):
                item = item.unnamed()
    return TaskView(
        item,
        task,
        case,
        release,
        me,
        editable,
        key,
        form,
        hidden,
        item.assignee_name,
        reason,
        tuple(rules_for(active.workflow, case.flow)) if active is not None else (),
        offered_to(links),
        own_work,
    )


def binding(
    form: Mapping[str, Any], fields: Mapping[str, Any], started: int | None
) -> dict[str, Any]:
    """The form with only the requirements that bind a case started on release `started`: a field
    required from a later release (`required_from_version`, S2-25) is optional for it. A case only
    meets such a form once it is moved to a newer release (#66); the owner's "running sites too"
    leaves the field unstamped, so it binds every case."""
    schema = form["schema"]
    later = {
        k
        for k in schema.get("required", [])
        if started is not None and (fields.get(k) or {}).get("required_from_version", 0) > started
    }
    if not later:
        return dict(form)
    kept = [k for k in schema["required"] if k not in later]
    return {**form, "schema": {**schema, "required": kept}}


@dataclass(frozen=True)
class Pickable:
    department: str | None
    """Whose members may be picked, by name: a department, or each department and role a
    `pick_from` lists ("Design or CFO"); None: anyone active, or by region alone."""
    people: list[Candidate]
    waits_for: str | None = None
    """The label of the region field the list still needs (issue 508): until it is filled, people
    who depend on it are left out."""


def _listed(
    workflow: Mapping[str, Any],
    flow: Mapping[str, Any],
    field: str,
    found: Mapping[str, dict[str, Candidate]],
    form: Mapping[str, Any] | None = None,
    regions: Mapping[str, Any] | None = None,
) -> Pickable:
    """`field`'s list from `people_for`, with whose members they are; 404 if the form hasn't it.
    `regions`: `case_regions`, for what the list still waits for."""
    if field not in found:
        raise NotFound("No such field")
    org = workflow["org"]
    departments = {d["key"]: d["name"] for d in org["departments"]}
    roles = {r["key"]: r["name"] for r in org.get("roles", [])}
    props = form["schema"].get("properties", {}) if form else {}
    rule = props.get(field, {}).get("x-zm-pick-from")
    if rule:
        named = [
            roles.get(e["role"], e["role"])
            if "role" in e
            else departments.get(e["department"], e["department"])
            for e in picks.entries(rule)
            if "role" in e or "department" in e
        ]
    else:
        key = pickable_department(flow, field)
        named = [departments.get(key, key)] if key else []
    empty = next((f for f in picks.region_fields(rule) if not (regions or {}).get(f)), None)
    return Pickable(
        " or ".join(dict.fromkeys(named)) or None,
        list(found[field].values()),
        field_labels(workflow, [empty])[empty] if empty else None,
    )


async def _people_on(
    ctx: ClientContext,
    workflow: Mapping[str, Any],
    flow: Mapping[str, Any],
    form: Mapping[str, Any],
    field: str,
    typed: Mapping[str, str],
    case_id: UUID | None = None,
) -> Pickable:
    """`field`'s list on a form being filled. `typed` is what the form holds now of the fields
    that say the case's region, over what the case holds: a region field's option (empty: none,
    also when a rule hides it, whatever a lookup would fill in), or the id a lookup that fills one
    picks. A field the form doesn't have is ignored."""
    props = form["schema"].get("properties", {})
    if field not in props:
        raise NotFound("No such field")
    alone = {"schema": {"properties": {field: props[field]}}}
    values: dict[str, Any] = {}
    for k in typed.keys() & props.keys():
        lookup = props[k].get("x-zm-type") == "lookup"
        values[k] = ({"id": typed[k]} if lookup else typed[k]) if typed[k] else None
    if picks.region_fields(props[field].get("x-zm-pick-from")):
        # a pick no longer offered fills nothing: the submit is what refuses it
        with contextlib.suppress(FormInvalid):
            filled_in = await lookups.apply(ctx, workflow, props, values, case_id)
            values = filled_in | {k: None for k, v in values.items() if v is None}
    regions = await case_regions(ctx, alone, values, case_id)
    found = await people_for(ctx, flow, alone, regions)
    return _listed(workflow, flow, field, found, alone, regions)


async def people_for_task(
    ctx: ClientContext,
    user_id: UUID,
    task_id: str,
    field: str,
    typed: Mapping[str, str] | None = None,
) -> Pickable:
    """Who may be picked for `field` on an open task the user may submit, by the task's own
    release (a running v1 case keeps v1's rules); 404 for any other task or field."""
    view = await open_task(ctx, user_id, task_id)
    flow = _flow(view.release.workflow, view.case.flow)
    if not view.editable or flow is None:
        raise NotFound("No such field")
    return await _people_on(
        ctx, view.release.workflow, flow, view.form, field, typed or {}, view.case.id
    )


async def people_for_start(
    ctx: ClientContext,
    user_id: UUID,
    flow_key: str,
    field: str,
    typed: Mapping[str, str] | None = None,
) -> Pickable:
    """Who may be picked for `field` on the start form of `flow_key` as the user sees it, on the
    active release; 404 unless they may start the flow and the form has the field."""
    async with ctx.db.connect() as conn:
        me = await person(conn, user_id)
        release = await releases.active_release(conn)
    if release is None or flow_key not in release.process_keys:
        raise NotFound("No such field")
    flow = _flow(release.workflow, flow_key)
    if flow is None or not starter_groups(release.workflow, flow) & me.groups:
        raise NotFound("No such field")
    form = visible_form(release.forms[f"start:{flow_key}"], me.levels)
    return await _people_on(ctx, release.workflow, flow, form, field, typed or {})


UNKNOWN_PERSON = "Unknown person"


def _person_id(defs: Mapping[str, Any], field: str, value: Any) -> UUID | None:
    """The id a `user` field's value holds; None for any other field, and for the free text
    such a field took before #171 (e.g. "Ravi Kumar")."""
    if defs.get(field, {}).get("type") != "user" or not isinstance(value, str):
        return None
    try:
        return UUID(value)
    except ValueError:
        return None


def person_ids(defs: Mapping[str, Any], values: Mapping[str, Any]) -> set[UUID]:
    """The ids the `user` fields of `values` hold (`defs`: the release's fields); a `multiple`
    field holds a list of them."""
    return {
        i
        for f, v in values.items()
        for one in (v if isinstance(v, list) else [v])
        if (i := _person_id(defs, f, one)) is not None
    }


def _person_uuid(value: Any) -> UUID | None:
    """A task's assignee as an id; None for nobody, or an assignee that isn't one of ours."""
    try:
        return UUID(str(value)) if value else None
    except ValueError:
        return None


async def names_of(conn: AsyncConnection, ids: Iterable[UUID]) -> dict[str, str]:
    """id → name of each of `ids` the client has, whatever their status: someone deactivated
    since is still the one who was picked."""
    found = sorted(set(ids))
    if not found:
        return {}
    rows = await conn.execute(
        text("select id, name from app.users where id = any(:ids)"), {"ids": found}
    )
    return {str(r.id): r.name for r in rows}


def named(
    defs: Mapping[str, Any], values: Mapping[str, Any], names: Mapping[str, str]
) -> dict[str, Any]:
    """`values` for a read-only response: each `user` field's id as `{id, name}` (`names`, from
    `names_of`); an id nobody has (any more) reads "Unknown person". Text that is no id stays
    as it is: it was the name."""
    out = dict(values)

    def one(f: str, v: Any) -> Any:
        if (i := _person_id(defs, f, v)) is not None:
            return {"id": v, "name": names.get(str(i), UNKNOWN_PERSON)}
        return v

    for f, v in values.items():
        out[f] = [one(f, x) for x in v] if isinstance(v, list) else one(f, v)
    return out


def groups_shown(workflow: Mapping[str, Any], fields: Iterable[str]) -> dict[str, str]:
    """Issue 498: each of `fields` holding a person's groups (`person_var`) → the rule table input
    it is for."""
    people = {person_var(k): k for k in (INITIATOR, *person_inputs(workflow))}
    return {f: people[f] for f in fields if f in people and f not in workflow.get("fields", {})}


def group_words(workflow: Mapping[str, Any], held: str) -> str:
    """The department levels in an engine `,g1,g2,` value, in words: "Finance · L3 · West". A
    region's group says its level's too."""
    from zm_api import escalate, org_moves  # they read this module

    levels = {g for g in held.split(",") if org_moves.parse_group(g)}
    whole = {g for g in levels if not any(x.startswith(f"{g}{REGION_SEP}") for x in levels)}
    said = ", ".join(escalate.group_label(workflow, g) for g in sorted(whole))
    return said or "In no department"


async def table_people(ctx: ClientContext, view: TaskView, fields: list[str]) -> dict[str, Any]:
    """What a rule table read of the people in `fields` (issue 498), for whoever answers for it:
    who started the case, and each person's groups as the engine holds them, which may not be
    their memberships now."""
    names = groups_shown(view.release.workflow, fields)
    if not names:
        return {}
    process = view.task["processInstanceId"]
    out: dict[str, Any] = {}
    if INITIATOR in fields and INITIATOR in names.values():
        out[INITIATOR] = await ctx.operaton.variable(process, INITIATOR)
        defs = {INITIATOR: {"type": "user"}}
        async with ctx.db.connect() as conn:
            out = named(defs, out, await names_of(conn, person_ids(defs, out)))
    for name in names:
        if (held := await ctx.operaton.variable(process, name)) is not None:
            out[name] = group_words(view.release.workflow, str(held))
    return out


async def latest_values(conn: AsyncConnection, case_id: UUID, fields: list[str]) -> dict[str, Any]:
    """The latest value of each of `fields` recorded for the case."""
    rows = await conn.execute(
        text(
            "select distinct on (field) field, value from app.case_values"
            " where case_id = :c and field = any(:f) order by field, at desc, id desc"
        ),
        {"c": case_id, "f": fields},
    )
    return {r.field: r.value for r in rows}


CHANGED = "Someone saved another value since you opened this step"
CHANGED_CODE = "value_changed"
CHANGED_UNSEEN = (
    "Something you can't see was saved on this case since you opened this step. Open it again, look"
    " at your answers and submit"
)
UNNAMED = "*"
"""In a form's `seen`, for all its fields hidden from the user at once: `known`."""
"""Tells this 409 from the others: the form shows both values and asks (`Problem.changed`)."""


_BLANK = (None, "", [])


def guarded_fields(view: "TaskView") -> list[str]:
    """The fields of the user's form whose value, saved since it was opened, a submit doesn't
    replace unseen (issue 477): not a computed one, one set to `last_wins`, nor one a for-each
    around the step fills, whose latest value may be another item's (issue 218)."""
    defs = view.release.workflow.get("fields", {})
    items = each_filled(view.release.workflow, view.form_key)
    return sorted(
        k
        for k, p in view.form["schema"].get("properties", {}).items()
        if k in defs
        and k not in items
        and p.get("x-zm-type") != "computed"
        and defs[k].get("on_conflict") != "last_wins"
    )


def known(view: "TaskView", rows: Iterable[Any]) -> dict[str, int]:
    """Of the form's guarded fields, what `seen` says of each one's newest row (`newest`): its id.
    Those hidden from the user share one number that says nothing of them, only that it is another
    once any of them was saved: guarded, never told."""
    secret = view.hidden.intersection(guarded_fields(view))
    out = {r.field: r.id for r in rows}
    of = f"{view.case.id} {sorted((f, i) for f, i in out.items() if f in secret)}"
    one = int(hashlib.sha256(of.encode()).hexdigest()[:12], 16)  # exact in a browser's number
    return {f: i for f, i in out.items() if f not in secret} | dict.fromkeys(secret, one)


async def newest(conn: AsyncConnection, case_id: UUID, fields: list[str]) -> list[Any]:
    """The row of each field's latest value, with who saved it."""
    if not fields:
        return []
    rows = await conn.execute(
        text(
            "select distinct on (v.field) v.field, v.id, v.value, v.at, u.name as by_name,"
            " s.submitted_by as by_user, s.form_key as by_form, s.created_at as sent_at"
            " from app.case_values v"
            " left join app.submissions s on s.id = v.submission_id"
            " left join app.value_corrections c on c.id = v.correction_id"
            " left join app.missing_details m on m.id = v.missing_details_id"
            " left join app.users u on u.id = coalesce(s.submitted_by, c.by_user, m.done_by)"
            " where v.case_id = :c and v.field = any(:f) order by v.field, v.at desc, v.id desc"
        ),
        {"c": case_id, "f": fields},
    )
    return list(rows)


async def refuse_if_replacing(
    conn: AsyncConnection,
    view: "TaskView",
    values: Mapping[str, Any],
    seen: Mapping[str, int],
    why: str | None = None,
) -> list[Any]:
    """In the transaction that records a submission, whose form was opened with the values `seen`
    (field → row): 409 `value_changed` when it would replace a newer one, both told. It holds the
    case, so of two steps submitted at once the later sees the other's values; while those are
    on their way (the engine has the step), 409 as `refuse_if_unsaved`. Of a field hidden from the
    user it says no more than that something was saved.

    Issue 644: where a rule reads what another person saved while this step was open, they also say
    `why`: 409 likewise, `needs_reason`, also when it was seen. Returns the rows `why` is about."""
    from zm_api import overwrite_reviews  # it reads this module

    if not (mine := {k: values[k] for k in guarded_fields(view) if k in values}):
        return []
    await hold_unarchived(conn, view.case.id)
    under_way = await conn.execute(
        text(
            "select values from app.submissions where case_id = :c and operaton_task_id <> :t"
            " and status in ('pending', 'completed')"
        ),
        {"c": view.case.id, "t": view.task["id"]},
    )
    if any(k in r.values and r.values[k] != v for r in under_way for k, v in mine.items()):
        raise Conflict(UNSAVED)
    rows = await newest(conn, view.case.id, sorted({*mine, *view.hidden} & {*guarded_fields(view)}))
    now_known = known(view, rows)
    newer = [
        r
        for r in rows
        if r.field in mine
        and now_known[r.field] != seen.get(UNNAMED if r.field in view.hidden else r.field)
        and r.value != mine[r.field]
        and not (r.value in _BLANK and mine[r.field] in _BLANK)
    ]
    argued = overwrite_reviews.argued(view, rows, mine)
    if not newer and (not argued or why):
        return argued
    unsaid = {r.field for r in argued}
    newer = [r for r in rows if r in newer or r.field in unsaid]
    newer = [r for r in newer if r.field not in view.hidden]
    if not newer:
        raise Conflict(CHANGED_UNSEEN)
    defs = view.release.workflow["fields"]
    now = {r.field: r.value for r in newer}
    people = person_ids(defs, now) | person_ids(defs, {k: mine[k] for k in now})
    names = await names_of(conn, people)
    saved, yours = named(defs, now, names), named(defs, {k: mine[k] for k in now}, names)
    raise Conflict(
        CHANGED,
        code=CHANGED_CODE,
        changed=[
            ChangedValue(
                field=r.field,
                label=defs[r.field].get("label", r.field),
                saved=saved[r.field],
                yours=yours[r.field],
                by_name=r.by_name,
                at=r.at,
                seen=r.id,
                needs_reason=r.field in unsaid,
            )
            for r in newer
        ],
    )


async def newest_named(
    ctx: ClientContext, case_id: UUID, fields: list[str], defs: Mapping[str, Any]
) -> tuple[dict[str, Any], dict[str, Any]]:
    """The `newest` row of each of `fields`, and its value to show, people by name; all as of one
    read."""
    if not fields:
        return {}, {}
    async with ctx.db.connect() as conn:
        rows = {r.field: r for r in await newest(conn, case_id, fields)}
        values = {k: r.value for k, r in rows.items()}
        return rows, named(defs, values, await names_of(conn, person_ids(defs, values)))


@dataclass(frozen=True)
class OnPage:
    """What a task's page holds of the case that its user doesn't fill, never of a field hidden from
    them: one list for opening it, for checking what is sent and for telling that it changed."""

    shows: list[str]
    """Shown read-only, with each `person_var` of a rule table's people."""
    whose: dict[str, str]
    """Of those, the ones that are a person's groups → the field that names the person."""
    reads: set[str]
    """An earlier step's, which the form's formulas and limits read."""
    starts: set[str]
    """What the form's locked fields take their value from (issue 475)."""
    judged: list[str]
    """All of it, as the fields whose change is one of the page."""


def on_page(view: "TaskView", hidden: Collection[str] | None = None) -> OnPage:
    """`hidden`: instead of the view's."""
    # issue 218: inside a for-each the case's latest value of a field the block fills may be
    # another item's; a release compiled before the compiler left those off still lists them
    unsure = {
        *(view.hidden if hidden is None else hidden),
        *each_filled(view.release.workflow, view.form_key),
    }
    props = view.form["schema"].get("properties", {})
    listed = view.form["schema"].get("x-zm-show", [])
    groups = groups_shown(view.release.workflow, listed)  # a person's groups go with the field
    shows = [f for f in listed if groups.get(f, f) not in unsure]
    whose = {f: groups[f] for f in shows if f in groups}
    reads = read_elsewhere(view.form) - unsure
    locked = (p.get("x-zm-default-from") or {} for p in props.values())
    starts = {x["field"] for x in locked if x.get("edit") == "locked"} - unsure
    judged = ({whose.get(f, f) for f in shows} | reads) - props.keys() | starts
    return OnPage(shows, whose, reads, starts, sorted(judged))


OUTDATED = "changed since you opened this step. Sync, look at it again, then decide"
OUTDATED_CODE = "shown_changed"
"""Tells this 409 from the others: the page shows what changed, with Sync."""


async def refuse_if_outdated(
    conn: AsyncConnection, view: "TaskView", watched: Mapping[str, int | None]
) -> None:
    """In the transaction that records a decision (an approval step, or one with buttons to choose
    from: `approvals.decides`), whose page was opened with the rows `watched` (field → row, null
    without one): 409 `shown_changed` when a value they judge by is another now. It holds the case,
    so a value saved at the same moment is either seen here or comes after the decision. The same
    value saved again is no change."""
    if not approvals.decides(view.release.workflow, view.task["taskDefinitionKey"]):
        return
    if view.entries is not None and watched.get(UNNAMED) != view.entries:
        raise Conflict(f"What you are asked to approve {OUTDATED}", code=OUTDATED_CODE)
    if not (fields := on_page(view).judged):
        return
    await hold_unarchived(conn, view.case.id)
    rows = await newest(conn, view.case.id, fields)
    newer = [r for r in rows if r.id != watched.get(r.field)]
    if not newer:
        return
    old = await conn.execute(
        text("select field, value from app.case_values where case_id = :c and id = any(:i)"),
        {"c": view.case.id, "i": [i for r in newer if (i := watched.get(r.field)) is not None]},
    )
    before = {r.field: r.value for r in old}
    changed = [
        r.field
        for r in newer
        if r.value != (was := before.get(r.field)) and not (r.value in _BLANK and was in _BLANK)
    ]
    if changed:
        labels = field_labels(view.release.workflow, changed)
        raise Conflict(f"{', '.join(labels[f] for f in changed)} {OUTDATED}", code=OUTDATED_CODE)


OVERTAKEN = "Something on this step changed after you sent it. Look at it again, then send it"


async def refuse_if_overtaken(ctx: ClientContext, view: "TaskView", sub: "Submission") -> None:
    """Before the engine first hears of the saved `sub` (issue 747), within `reassign.moving`: 409
    when a repair paused its step since, or an event or a connector, which don't wait for it, gave
    another value to a field it writes or, on a decision, to one it was judged by."""
    from zm_api import rework  # it reads this module

    await rework.refuse_if_paused(ctx, view.case, view.release.workflow, view.form_key)
    decides = approvals.decides(view.release.workflow, view.task["taskDefinitionKey"])
    was = {k: sub.values[k] for k in guarded_fields(view) if k in sub.values}
    judged = [f for f in on_page(view).judged if f not in was] if decides else []
    async with ctx.db.connect() as conn:
        rows = await newest(conn, sub.case_id, sorted({*was, *judged}))
        newer = {r.field: r.value for r in rows if sub.created_at and r.at > sub.created_at}
        if newer.keys() & judged:
            old = await conn.execute(
                text(
                    "select distinct on (field) field, value from app.case_values"
                    " where case_id = :c and field = any(:f) and at <= :at"
                    " order by field, at desc, id desc"
                ),
                {"c": sub.case_id, "f": judged, "at": sub.created_at},
            )
            was |= {r.field: r.value for r in old}
    if any(
        v != was.get(k) and not (v in _BLANK and was.get(k) in _BLANK) for k, v in newer.items()
    ):
        raise Conflict(OVERTAKEN, code=OUTDATED_CODE if decides else None)


# --- submissions -----------------------------------------------------------------------------


Status = Literal["pending", "completed", "committed", "failed"]


@dataclass(frozen=True)
class Submission:
    id: UUID
    case_id: UUID
    operaton_task_id: str
    form_key: str
    release_version: int
    values: dict[str, Any]
    outcome: str | None
    comment: str | None
    status: Status
    attempts: int
    submitted_by: UUID
    idempotency_key: str
    assignment: dict[str, Any] | None = None
    """Whose the step was when it was sent (`assigned`, issue 506); None for one from before."""
    created_at: datetime | None = None
    """When it was sent: its form's rules on today's date are read as they were then (497)."""
    last_error: str | None = None

    def engine_values(
        self, names: Iterable[str], *, encode: bool = True, counts: Collection[str] = ()
    ) -> dict[str, Any]:
        return routing_values(names, self.answers(), encode=encode, counts=counts)

    def answers(self) -> dict[str, Any]:
        """Its values, with its button and comment by their own names."""
        merged = dict(self.values)
        if self.outcome is not None:
            merged[f"{self.form_key}_outcome"] = self.outcome
        if self.comment is not None:
            merged[f"{self.form_key}_comment"] = self.comment
        return merged

    async def more(self, ctx: ClientContext) -> dict[str, Any]:
        """What the engine must get besides, when the case is on its way to a later release."""
        from zm_api import migration  # it reads this module

        did = (self.form_key, self.submitted_by)
        return await migration.on_the_way(
            ctx, self.case_id, self.release_version, self.answers(), did
        )


_SUB_COLUMNS = (
    "id, case_id, operaton_task_id, form_key, release_version, values, outcome, comment, status,"
    " attempts, submitted_by, idempotency_key, assignment, created_at, last_error"
)


async def latest_submitter(conn: AsyncConnection, case_id: UUID) -> UUID | None:
    """The person who submitted the case's latest step, or None when none has been (#223): an
    event's or a connector's values, saved by the system user, aren't a person's step."""
    return (
        await conn.execute(
            text(
                "select submitted_by from app.submissions where case_id = :c and submitted_by"
                " not in (select id from app.users where is_system)"
                # issue 844: an approval asked for after the fact is no step the case came by
                " and operaton_task_id not like 'missing:%'"
                " order by created_at desc, id desc limit 1"
            ),
            {"c": case_id},
        )
    ).scalar_one_or_none()


async def _submission(conn: AsyncConnection, where: str, value: Any) -> Submission | None:
    row = (
        (
            await conn.execute(
                text(f"select {_SUB_COLUMNS} from app.submissions where {where}"), {"v": value}
            )
        )
        .mappings()
        .one_or_none()
    )
    return None if row is None else Submission(**row)


async def _set_status(
    ctx: ClientContext, submission_id: UUID, status: Status, error: str | None = None
) -> None:
    async with ctx.db.begin() as conn:
        await _mark(conn, submission_id, status, error)


async def _mark(
    conn: AsyncConnection, submission_id: UUID, status: Status, error: str | None
) -> None:
    await conn.execute(
        text(
            "update app.submissions set status = :s, last_error = coalesce(:e, last_error),"
            " updated_at = now() where id = :id"
            # issue 506: one cancelled as its step was handed on stays so
            " and status in ('pending', 'completed')"
        ),
        {"s": status, "e": error, "id": submission_id},
    )
    if status == "failed":
        await uniques.release(conn, submission_id)


async def _version_files(conn: AsyncConnection, case_id: UUID, values: Mapping[str, Any]) -> None:
    """The uploads a committed submission holds become the next version of their (case, field)
    (#51); uploads nobody submitted get none and stay off the case's list. Under the case's row
    lock, so two submissions can't take the same number. A slot's list of files (issue 221)
    takes one number for all its new files: one statement, so each reads the field's newest
    version from before it."""
    keys = [
        v["key"]
        for value in values.values()
        for v in _files(value)
        if isinstance(v, dict) and isinstance(v.get("key"), str)
    ]
    if not keys:
        return
    await conn.execute(
        text("select 1 from app.cases where id = :c for no key update"), {"c": case_id}
    )
    await conn.execute(
        text(
            "update app.files set version = 1 + coalesce((select max(f.version)"
            " from app.files f where f.case_id = :c and f.field = app.files.field), 0)"
            " where key = any(:k) and case_id = :c and status = 'confirmed' and version is null"
        ),
        {"c": case_id, "k": keys},
    )


async def _decision(ctx: ClientContext, submission_id: UUID) -> dict[str, Any] | None:
    """#231: what `notifications.record_commit` needs of this decision. It asks the engine which
    route ended the case, so it runs before the commit's transaction."""
    from zm_api import notifications  # it reads the workflow through this module

    async with ctx.db.connect() as conn:
        row = (
            await conn.execute(
                text(
                    "select c.flow_key, s.task_def_key, s.operaton_task_id, r.workflow"
                    " from app.submissions s join app.cases c on c.id = s.case_id"
                    " join app.releases r on r.version = s.release_version"
                    " where s.id = :id and s.status <> 'committed'"
                ),
                {"id": submission_id},
            )
        ).one_or_none()
    if row is None:
        return None
    return {
        "flow_key": row.flow_key,
        "workflow": row.workflow,
        "task_def_key": row.task_def_key,
        "route": await notifications.route_that_ended(
            ctx, row.workflow, row.flow_key, row.task_def_key, task_id=row.operaton_task_id
        ),
    }


async def _followed(conn: AsyncConnection, sub: Submission) -> dict[str, Any]:
    """The submission's values, with the computed fields that follow them (`follow`) worked out
    again from what the case has now, under its row lock: another step may have been saved since
    `submit` read it, and the last one saved leaves the case's values right."""
    release = (
        await conn.execute(
            text("select workflow, forms from app.releases where version = :v"),
            {"v": sub.release_version},
        )
    ).one()
    every = as_one_form(release.forms.values())["schema"]["properties"]
    computed = {k for k, p in every.items() if p.get("x-zm-type") == "computed"}
    if not any(_reads(every[k]) for k in computed):
        return sub.values
    row = await conn.execute(
        text(f"select {_CASE_COLUMNS} from app.cases where id = :c for no key update"),
        {"c": sub.case_id},
    )
    case = Case(**row.mappings().one())
    member = await conn.execute(  # not `person`: they may have been deactivated since
        text("select department, level from app.memberships where user_id = :u"),
        {"u": sub.submitted_by},
    )
    form = release.forms[sub.form_key]
    shown = visible_form(form, {m.department: m.level for m in member})["schema"]
    asked = shown.get("properties", {})
    # as `check` left them: those worked out from the sender's answers alone, or that a rule hides
    hidden = form_rules.hidden_fields(shown, sub.values, sub.created_at)
    settled = with_computed(form, {}, asked).keys() | hidden
    sent = {k: v for k, v in sub.values.items() if k not in computed or k in settled}
    return await follow(conn, case, sub.form_key, sent, release, asked, sub.created_at)


async def commit(ctx: ClientContext, submission_id: UUID) -> Submission:
    """Write a completed submission's values to the case and mark it committed. Safe to repeat:
    values are unique per (submission, field). Within `reassign.moving`, so nobody who read the case
    before writes over them."""
    from zm_api import handovers, notifications, overwrite_reviews  # they read this module

    decision = await _decision(ctx, submission_id)
    async with ctx.db.begin() as conn:
        sub = await _submission(conn, "id = :v for update", submission_id)
        assert sub is not None
        if sub.status != "committed":
            values = await _followed(conn, sub) if sub.values else {}
            await _insert_values(conn, sub.case_id, values, sub.release_version, sub.id)
            await _version_files(conn, sub.case_id, sub.values)
            await conn.execute(
                text(
                    "update app.submissions set status = 'committed', updated_at = now()"
                    " where id = :id"
                ),
                {"id": sub.id},
            )
            await conn.execute(  # issue 478: its saved answers are the submission's now
                text(
                    "update app.step_drafts set ended_at = now()"
                    " where operaton_task_id = :t and ended_at is null"
                ),
                {"t": sub.operaton_task_id},
            )
            await handovers.settled(conn, sub.operaton_task_id)  # issue 506: it took this one
            await uniques.settle(conn, sub.case_id)  # #481: no longer waiting, so as saved
            await overwrite_reviews.tell(conn, sub.id)  # issue 644
            if decision is not None:
                await notifications.record_commit(
                    conn,
                    case_id=sub.case_id,
                    submission_id=sub.id,
                    task_id=sub.operaton_task_id,
                    outcome=sub.outcome,
                    actor=sub.submitted_by,
                    **decision,
                )
        return await _submission(conn, "id = :v", submission_id)  # type: ignore[return-value]


async def _save_taken(
    ctx: ClientContext, sub: Submission, code: str, shared: Mapping[str, Any]
) -> Submission:
    """`commit` a submission the engine took, once every stage of the case `code` has what it
    `shared`: until then it stays `completed`, for the reconciler to try again."""
    from zm_api import one_value  # it reads this module

    await one_value.tell_others(ctx.operaton, code, shared)
    return await commit(ctx, sub.id)


def _same_request(prior: Submission, user_id: UUID, task_id: str) -> Submission:
    if prior.submitted_by != user_id or prior.operaton_task_id != task_id:
        raise Conflict("This Idempotency-Key was used for another submission")
    if prior.status == "failed":
        if (prior.last_error or "").startswith(REFUSED):  # issue 756: as the first reply said
            raise Conflict(CANT_GO_ON)
        raise Conflict("This wasn't accepted. Open the step again to see where it stands")
    return prior


async def decisions(ctx: ClientContext, case_id: UUID) -> list[dict[str, Any]]:
    """The case's submissions the engine took or may have taken, oldest first, as approval
    progress reads them (#52); a failed one never happened."""
    async with ctx.db.connect() as conn:
        return await decisions_in(conn, case_id)


async def decisions_in(conn: AsyncConnection, case_id: UUID) -> list[dict[str, Any]]:
    """`decisions` in the caller's transaction, each with its submission `id` and `status`."""
    return (await decisions_of(conn, [case_id]))[case_id]


async def decisions_of(
    conn: AsyncConnection, cases: Iterable[UUID]
) -> dict[UUID, list[dict[str, Any]]]:
    """`decisions_in` of several cases, each there even with none. `also`: who else did the work of
    a submission (issue 692): a colleague asked to help, when an answer of theirs is in it, and
    whoever at the client corrected one of its values since."""
    found: dict[UUID, list[dict[str, Any]]] = {c: [] for c in cases}
    rows = await conn.execute(
        text(
            "select s.case_id, s.id, s.task_def_key, s.outcome, s.submitted_by, u.name,"
            " s.created_at, s.status, s.item, array("
            " select d.delegate from app.task_delegations d"
            " where d.operaton_task_id = s.operaton_task_id and d.kind = 'ask'"
            " and d.resolved_at is not null and exists (select 1 from jsonb_each(d.values) v"
            # a pick's label is read again at the submit (`lookups.apply`): its record is enough
            " where v.value <> 'null' and (s.values -> v.key = v.value or"
            " (v.value -> 'source' = s.values -> v.key -> 'source'"
            " and v.value -> 'id' = s.values -> v.key -> 'id')"
            # a list, or several files: one row of theirs is enough, whatever the owner did to the
            # others or added to it
            " or (jsonb_typeof(v.value) = 'array' and jsonb_typeof(s.values -> v.key) = 'array'"
            " and exists (select 1 from jsonb_array_elements(case jsonb_typeof(v.value)"
            " when 'array' then v.value else '[]' end) e where e.value not in ('null', '{}')"
            " and s.values -> v.key @> jsonb_build_array(e.value)))))"
            " union select x.by_user from app.value_corrections x where x.case_id = s.case_id"
            " and x.by_kind = 'client' and x.at > s.created_at"
            " and jsonb_exists(s.values, x.field)) as also"
            " from app.submissions s left join app.users u on u.id = s.submitted_by"
            # a submission the engine took but not committed yet still starts a round, so a
            # resubmission awaiting the reconciler never shows the old round's decisions
            " where s.case_id = any(:c) and s.status in ('pending', 'completed', 'committed')"
            " order by s.created_at, s.id"
        ),
        {"c": sorted(found)},
    )
    for r in rows.mappings():
        found[r["case_id"]].append({k: v for k, v in r.items() if k != "case_id"})
    return found


SELF_APPROVAL = (
    "You filled in, helped with or corrected this, or approved an earlier step; someone else must"
    " approve"
)


def bar_reason(workflow: Mapping[str, Any], key: str) -> str:
    """Why whoever `_barred` names may not do the step."""
    apart = approvals.kept_apart(workflow, key)
    for flow in workflow.get("flows", []):
        apart += [t for _, t, _ in approvals.standing_on(workflow, flow["key"], key)]
    names = " or ".join(dict.fromkeys(f"“{t['name']}”" for t in apart))
    return f"Whoever did {names} can't do this step; someone else must" if names else SELF_APPROVAL


async def barred_approvers(ctx: ClientContext, view: "TaskView") -> set[UUID]:
    """Separation of duties (#217): who may not complete this approval step. The bar covers
    everyone who submitted the task it approves in this case (any round), helped fill it in or
    corrected its values since (issue 692, `decisions_of`), and also anyone who
    decided another step of the same chain this round (so one person can't approve twice); and
    the initiator when a relative step fell back to the department's top level, as they may be
    in it. Empty when the approval allows it (every one before schema v3). For any other step:
    whoever submitted one of the steps it is `not_done_by` in this case, any round (issue 504),
    and, when it was reopened on its own, whoever did a step kept apart from it that stands."""
    return await _barred(ctx, view.release.workflow, view.task["taskDefinitionKey"], view.case)


async def _barred(
    ctx: ClientContext,
    workflow: Mapping[str, Any],
    key: str,
    case: "Case",
    seen: list[dict[str, Any]] | None = None,
) -> set[UUID]:
    """`seen`: the case's `decisions`, when the caller read them."""
    if standing := approvals.standing_on(workflow, case.flow, key):
        if seen is None:
            seen = await decisions(ctx, case.id)
        barred = await _standing(ctx, standing, key, case, seen)
    else:
        barred = set()
    return barred | await _kept(ctx, workflow, key, case, seen)


async def _standing(
    ctx: ClientContext,
    standing: list[tuple[str, dict[str, Any], bool]],
    key: str,
    case: "Case",
    seen: list[dict[str, Any]],
) -> set[UUID]:
    """Whoever did one of the `standing` steps last (for a list, each item's last, and everyone
    whose item isn't known), while its stage is not to run again: a repair that starts it again
    takes its mark away first. However often step `key` was reopened and done since, that work
    stands. Asks the engine only when there is someone."""
    if not any(d["task_def_key"] == key for d in seen):
        return set()  # its first time
    done = []
    for stage, t, looped in standing:
        last: dict[Any, UUID] = {}
        for i, d in enumerate(seen):
            if d["task_def_key"] == t["id"]:
                # an item the engine couldn't be asked for: it may be any, so it replaces none
                item = (d.get("item") or i) if looped else None
                last[item] = d["submitted_by"]
        done += [(stage, who) for who in last.values()]
    if not done:
        return set()
    marks = await ctx.operaton.values(case.process_instance_id)
    return {who for stage, who in done if marks.get(f"m_{stage}")}


async def _kept(
    ctx: ClientContext,
    workflow: Mapping[str, Any],
    key: str,
    case: "Case",
    seen: list[dict[str, Any]] | None,
) -> set[UUID]:
    step = approvals.step_of(workflow, key)
    if apart := {t["id"] for t in approvals.kept_apart(workflow, key)}:
        if seen is None:
            seen = await decisions(ctx, case.id)
        return {d["submitted_by"] for d in seen if d["task_def_key"] in apart}
    if step is None or policy.allows_self(step.approval, workflow.get("schema_version")):
        return set()
    if seen is None:
        seen = await decisions(ctx, case.id)
    starts = [i for i, d in enumerate(seen) if d["task_def_key"] == step.task["id"]]
    this_round = seen[starts[-1] + 1 :] if starts else seen
    did = [seen[i] for i in starts]
    barred = {who for d in did for who in (d["submitted_by"], *d.get("also", ()))} | {
        d["submitted_by"]
        for d in this_round
        if d["task_def_key"] in step.ids and d["task_def_key"] != key
    }
    initiator = await _fallen_back_to(ctx, workflow, step, key, case)
    return barred | ({initiator} if initiator else set())


ALREADY_DECIDED = "You already decided this step; someone else must decide the others"


def _by_several(workflow: Mapping[str, Any], key: str) -> bool:
    """Whether several people decide the step: an N-of-M approval's (issue 218)."""
    step = approvals.step_of(workflow, key)
    return step is not None and policy.mode(step.approval["chain"][step.ids.index(key)]) != "one"


async def _deciders(
    ctx: ClientContext,
    workflow: Mapping[str, Any],
    key: str,
    case: "Case",
    seen: list[dict[str, Any]] | None = None,
) -> Counter[UUID]:
    """Issue 218: of an N-of-M approval step, how many of its instances each person decided this
    round (since its task was last submitted): one person may decide one. Empty for any other
    step."""
    step = approvals.step_of(workflow, key)
    if step is None or not _by_several(workflow, key):
        return Counter()
    if seen is None:
        seen = await decisions(ctx, case.id)
    this_round = approvals.this_round(step, seen)
    return Counter(d["submitted_by"] for d in this_round if d["task_def_key"] == key)


async def _fallen_back_to(
    ctx: ClientContext, workflow: Mapping[str, Any], step: Any, key: str, case: "Case"
) -> UUID | None:
    """The initiator, when this is a relative step with nobody above them (so it went to the
    department's top level at start); else None."""
    a = policy.approver(step.approval["chain"][step.ids.index(key)])
    if "relative" not in a:
        return None
    flow = _flow(workflow, case.flow)
    dept = policy.start_department(flow) if flow else None
    found = [d for d in workflow["org"]["departments"] if d["key"] == dept]
    if not found:
        return None
    async with ctx.db.connect() as conn:
        who = (
            await conn.execute(
                text("select created_by from app.cases where id = :c"), {"c": case.id}
            )
        ).scalar_one_or_none()
        if who is None:
            return None
        try:
            groups = (await person(conn, who)).groups
        except Unauthorized:
            return None
    try:
        policy.initiator_ups(found[0], groups, [int(a["up"])])
    except ValueError:
        return who
    return None


async def refuse_self_approval(ctx: ClientContext, view: "TaskView", user_id: UUID) -> None:
    """403 when `user_id` is barred from the step, unless it was opened as theirs to decide with a
    reason (issue 503)."""
    if not view.own_work and user_id in await barred_approvers(ctx, view):
        raise Forbidden(bar_reason(view.release.workflow, view.task["taskDefinitionKey"]))


async def submit(
    ctx: ClientContext,
    user_id: UUID,
    task_id: str,
    values: Mapping[str, Any],
    *,
    outcome: str | None = None,
    comment: str | None = None,
    reason: str | None = None,
    clash_reason: str | None = None,
    idempotency_key: str,
    draft_version: int | None = None,
    seen: Mapping[str, int] | None = None,
    watched: Mapping[str, int | None] | None = None,
    replace_reason: str | None = None,
) -> Submission:
    """Validate and record `pending`; then, in its turn (`sending`), claim if unassigned, complete
    with the routing variables (`completed`) and write the values (`committed`). Still `pending`
    when that takes longer than `sending.ANSWER_IN`: saved, and whatever comes of it reaches them
    as a notice. The same key again returns the first result.
    `clash_reason`: why an approver accepts a value another case holds (#481), needed to approve
    a case that has one. `draft_version`: the saved answers the form showed (issue 478); 409
    when newer ones exist. `seen`: the case's values it was opened with (`refuse_if_replacing`),
    and `replace_reason` why it replaces another person's answer a rule reads (issue 644).
    `watched`: those it showed (`refuse_if_outdated`)."""
    # they read this module
    from zm_api import approval_requests, handovers, reassign, sending

    until = time.monotonic() + sending.ANSWER_IN
    if approval_requests.is_one(task_id):  # issue 844: a missing approval
        return await approval_requests.submit(
            ctx,
            user_id,
            task_id,
            values,
            outcome=outcome,
            comment=comment,
            clash_reason=clash_reason,
            idempotency_key=idempotency_key,
            seen=seen,
            watched=watched,
            replace_reason=replace_reason,
        )
    async with ctx.db.connect() as conn:
        prior = await _submission(conn, "idempotency_key = :v", idempotency_key)
    if prior is not None:
        prior = _same_request(prior, user_id, task_id)
        if prior.status != "pending":
            return prior
        return _same_request(await sending.answer(ctx, prior, until), user_id, task_id)

    view = await open_task(ctx, user_id, task_id)
    refuse_if_with_another(view, user_id)
    if view.task.get("suspended"):  # the case is on hold (issue 220): the engine would refuse it
        raise Conflict("The case is on hold")
    if view.read_only_reason:  # separation of duties (#217): readable, not theirs to do
        raise Forbidden(view.read_only_reason)
    if not view.editable:
        raise NotFound("No such task")

    sending.refuse_if_long(ctx)
    # one change of the case at a time (issue 477): a correction, a hand-over or another submission
    # has been (issue 506), or is refused until this one's values are saved (`refuse_if_unsaved`,
    # `refuse_if_on_the_way`)
    async with reassign.moving(
        ctx, view.case.id, in_line=reassign.SUBMIT_IN_LINE, saving=True
    ) as held:
        sending.refuse_if_long(ctx)  # many may have asked at once
        sub, new = await _submit(
            handovers.on(ctx, held),
            held,
            view,
            user_id,
            values,
            outcome=outcome,
            comment=comment,
            reason=reason,
            clash_reason=clash_reason,
            idempotency_key=idempotency_key,
            draft_version=draft_version,
            seen=seen,
            watched=watched,
            replace_reason=replace_reason,
        )
    if new:
        sending.put(ctx, sub, partial(_sent, ctx, view, sub))
    return _same_request(await sending.answer(ctx, sub, until), user_id, task_id)


async def _submit(
    ctx: ClientContext,
    held: AsyncConnection,
    view: TaskView,
    user_id: UUID,
    values: Mapping[str, Any],
    *,
    outcome: str | None,
    comment: str | None,
    reason: str | None,
    clash_reason: str | None,
    idempotency_key: str,
    draft_version: int | None,
    seen: Mapping[str, int] | None,
    watched: Mapping[str, int | None] | None,
    replace_reason: str | None = None,
) -> tuple[Submission, bool]:
    """`submit` up to where it is saved, within `reassign.moving`, and whether it is to be sent
    (not when the same request was saved before). `ctx` is `handovers.on` its connection `held`:
    nothing here waits for another one, and no transaction is open while the engine is called."""
    # they read this module
    from zm_api import handovers, missing_details, overwrite_reviews, rework, step_drafts

    task_id = view.task["id"]
    async with ctx.db.connect() as conn:
        prior = await _submission(conn, "idempotency_key = :v", idempotency_key)
    if prior is not None:  # sent twice at once: the other had the lock first
        return _same_request(prior, user_id, task_id), False
    await missing_details.refuse_if_missing(ctx, view.case, view.release.workflow, view.hidden)
    await handovers.landed(ctx, held, view.case.id)  # issue 506: its values come before these
    await refuse_if_unsaved(ctx, view.case.id, task_id)  # issue 446
    key = view.form_key
    await rework.refuse_if_paused(ctx, view.case, view.release.workflow, key)
    merged, outcome, comment, uploads = await check(
        ctx, view, user_id, values, outcome, comment, reason
    )
    await refuse_self_approval(ctx, view, user_id)
    flow = _flow(view.release.workflow, view.case.flow)
    if flow:
        await field_managers(ctx, flow, merged)  # issue 256: 422 first
    accepting = await _clashes_to_accept(ctx, view, outcome, clash_reason)
    async with ctx.db.connect() as conn:
        asked = as_decided(view, outcome)[0].form["schema"].get("properties", {})
        merged = await follow(conn, view.case, key, merged, view.release, asked)

    try:
        async with uniques.said(ctx, user_id, merged), ctx.db.begin() as conn:
            replaced = await overwrite_reviews.check(conn, view, merged, seen, replace_reason)
            if watched is not None:
                await refuse_if_outdated(conn, view, watched)
            await _hold(conn, uploads)
            if draft_version is not None:
                await step_drafts.refuse_if_changed(conn, task_id, draft_version)
            row = (
                (
                    await conn.execute(
                        text(
                            "insert into app.submissions (case_id, task_def_key, operaton_task_id,"
                            " form_key, release_version, values, outcome, comment, reason,"
                            " submitted_by, idempotency_key, item, assignment) values (:case, :tdk,"
                            " :tid, :fk, :rv, :vals, :o, :c, :reason, :by, :key, :item, :was)"
                            f" returning {_SUB_COLUMNS}"
                        ).bindparams(bindparam("vals", type_=JSONB), bindparam("was", type_=JSONB)),
                        {
                            "case": view.case.id,
                            "tdk": view.task["taskDefinitionKey"],
                            "tid": task_id,
                            "fk": key,
                            "rv": view.release.version,
                            "vals": merged,
                            "o": outcome,
                            "c": comment,
                            "reason": reason,
                            "by": user_id,
                            "key": idempotency_key,
                            "item": view.item.item_key,  # issue 474: whose answers these are
                            "was": assigned(view.task.get("assignee"), view.offered),  # issue 506
                        },
                    )
                )
                .mappings()
                .one()
            )
            # before the engine hears of it: refused, nothing moved and the step stays open
            await uniques.claim(conn, view.case.id, merged, waits=True)
            if accepting and clash_reason is not None:
                await uniques.accept(conn, accepting, user_id, clash_reason, row["id"])
            await replaced.saved(conn, row["id"])
    except IntegrityError:
        async with ctx.db.connect() as conn:
            prior = await _submission(conn, "idempotency_key = :v", idempotency_key)
        if prior is not None:  # the same key raced us in: theirs is the first result
            return _same_request(prior, user_id, task_id), False
        # one live submission per task (submissions_one_per_task)
        raise Conflict("This task already has a submission being processed") from None
    except FileTaken:
        raise Conflict(FILE_GONE) from None
    sub = Submission(**row)
    tdk = view.task["taskDefinitionKey"]
    deciders = await _deciders(ctx, view.release.workflow, tdk, view.case)
    if deciders.get(user_id, 0) > 1:  # issue 218: two instances at once by one person
        await _set_status(ctx, sub.id, "failed", ALREADY_DECIDED)
        raise Forbidden(ALREADY_DECIDED)
    return sub, True


async def _sent(ctx: ClientContext, view: TaskView, sub: Submission) -> Submission:
    """Send the saved `sub` and save its values, in its turn (`sending`). Still `pending` when the
    engine gave no clear answer: the reconciler settles it."""
    # they read this module
    from zm_api import handovers, missing_approvals, reassign, sending

    told = partial(sending.told, ctx, sub.id)
    async with reassign.moving(ctx, sub.case_id) as held:
        ctx = handovers.on(ctx, held)
        async with ctx.db.connect() as conn:
            now = await _submission(conn, "id = :v", sub.id)
        if now is None:
            raise NotFound("No such case")
        if now.status == "failed" and (now.last_error or "").startswith(uniques.HANDED_ON):
            raise Conflict(HANDED_ON)
        if now.status != "pending" or now.last_error is not None:
            return now  # the worker sent it, or its sender took it back
        sub = await _send_saved(ctx, held, view, sub, told)
        if sub.status in ("completed", "committed"):
            # issue 844: it may be before a stage now that waited for an approval it has since
            await missing_approvals.after(ctx, view.case, held)
        return sub


async def _send_saved(
    ctx: ClientContext,
    held: AsyncConnection,
    view: TaskView,
    sub: Submission,
    told: Callable[[], bool],
) -> Submission:
    """`_sent` within the lock; `ctx` is `handovers.on` its connection `held`. `told`: whether its
    sender was told by now that it is saved."""
    from zm_api import handovers, sending  # they read this module

    task_id = sub.operaton_task_id
    try:
        await refuse_if_overtaken(ctx, view, sub)
        # people's managers and groups as they are now: one may have changed while it waited
        workflow = view.release.workflow
        flow = _flow(workflow, view.case.flow)
        bosses = await field_managers(ctx, flow, sub.values) if flow else {}
        counted = _by_several(workflow, view.task["taskDefinitionKey"])
        by = (view.form_key, sub.submitted_by)
        sent_as = replace(sub, values=dict(await groups_too(ctx, workflow, sub.values, by)))
        shared = await _send(ctx, held, view, sent_as, bosses, counted=counted)
    except handovers.HandedOn as e:
        async with ctx.db.begin() as conn:  # unless the hand-over did
            # who still waits for the answer has it from that
            why = HANDED_ON if told() else None
            await handovers.cancel(conn, [task_id], only=sub.id, why=why)
        raise Conflict(HANDED_ON) from e
    except ApiError as e:
        if not refused(e):
            async with ctx.db.connect() as conn:
                now = await _submission(conn, "id = :v", sub.id)
            if now is not None and now.last_error is None:
                raise sending.Silent from e
            # no clear answer (timeout, engine error): Operaton may have completed it, so the
            # submission stays pending and the reconciler settles it from the task's history
            await _set_status(ctx, sub.id, "pending", _reason(e))
            return sub
        said = Conflict("Someone else has taken this task") if _claimed(e) else e
        if told():
            await sent_back(ctx, sub, said, _refusal(e))
        else:
            await _set_status(ctx, sub.id, "failed", _refusal(e))
        if not_theirs(e):  # issue 756
            e.detail = CANT_GO_ON
        if said is not e:
            raise said from e
        raise
    await _set_status(ctx, sub.id, "completed")
    try:
        return await _save_taken(ctx, sub, view.case.code, shared)
    except Exception:
        # issue 446: the engine took the step, so the submitter's part is done; the reconciler
        # writes the values, and the case's other steps wait for them (`refuse_if_unsaved`).
        # Logged once here.
        _log.exception(
            "couldn't save the details of case %s after the engine took the step",
            view.case.code,
            extra={"client": ctx.client.slug},
        )
        return replace(sub, status="completed")


HANDED_ON = (
    "This step was handed on before your answers went through. They are saved as a draft for"
    " whoever has it now"
)


def assigned(
    assignee: str | None, offered: Iterable[tuple[str | None, str | None]]
) -> dict[str, Any]:
    """Whose a step is, to tell later whether it changed hands (issue 506)."""
    return {"assignee": assignee, "offered": sorted([g or "", u or ""] for g, u in offered)}


async def _still_pending(conn: AsyncConnection, submission_id: UUID) -> bool:
    """Read within `reassign.moving`: a hand-over cancels what isn't settled (`handovers`)."""
    status = (
        await conn.execute(
            text("select status from app.submissions where id = :id"), {"id": submission_id}
        )
    ).scalar_one_or_none()
    await conn.rollback()  # nothing stays open across the engine calls
    return status == "pending"


BEGUN = "The engine is being told of it"


async def _begun(conn: AsyncConnection, submission_id: UUID) -> None:
    """Note that the engine hears of the submission from here on: until then its sender may take it
    back (`sending.take_back`)."""
    async with conn.begin():
        await conn.execute(
            text(
                "update app.submissions set last_error = :b where id = :id and last_error is null"
            ),
            {"b": BEGUN, "id": submission_id},
        )


async def _tell_engine(
    ctx: ClientContext,
    sub: Submission,
    instance: str,
    bosses: Mapping[str, Any],
    *,
    counted: bool,
) -> None:
    """What Operaton hears of a submission before its step is completed, on the first try and the
    second alike (issue 739). `bosses` (`field_managers`): on the task's `instance`, before the step
    that reads them is created. `counted`: an N-of-M step's decision, on the task itself for the
    audit."""
    if bosses:
        await ctx.operaton.set_variables(instance, bosses)
    if counted:
        await ctx.operaton.set_task_local(
            sub.operaton_task_id,
            {"zm_decided_by": str(sub.submitted_by), "zm_outcome": sub.outcome},
        )


async def _send(
    ctx: ClientContext,
    held: AsyncConnection,
    view: TaskView,
    sub: Submission,
    bosses: Mapping[str, Any],
    *,
    counted: bool,
) -> dict[str, Any]:
    """The engine's part of a submission, within `reassign.moving`: take the step if nobody holds
    it and complete it, only while it is whose it was when they opened it (`HandedOn`). Uses no
    other connection. `counted`: an N-of-M step. Returns what the case's other stages must be told
    of it (`one_value`)."""
    from zm_api import handovers, one_value, reassign  # they read this module

    task_id, me, claimed = view.task["id"], str(sub.submitted_by), False
    own, told = view.task["processInstanceId"], one_value.Told()
    values = sub.engine_values(
        view.release.routing_vars.get(view.form_key, []),
        encode=encodes_lists(view.release.workflow),
        counts=count_names(view.release.workflow),
    )
    both = one_value.shared(view.release.routing_vars, view.release.workflow)
    more = await sub.more(ctx)
    shared = {k: v for k, v in values.items() if k in both} | more
    if not await _still_pending(held, sub.id):
        raise handovers.HandedOn(HANDED_ON)
    if view.task.get("assignee") is not None:
        if (await ctx.operaton.get_task(task_id)).get("assignee") != me:
            raise handovers.HandedOn(HANDED_ON)
    else:
        await reassign.refuse_if_offered_anew(ctx, view)
    await _begun(held, sub.id)
    try:
        if view.task.get("assignee") is None:
            await ctx.operaton.claim(task_id, me)
            claimed = True
        await _tell_engine(ctx, sub, own, bosses, counted=counted)
        nested = bool(view.release.workflow.get("subflows"))
        root = view.case.process_instance_id
        await one_value.tell_case(ctx.operaton, root, own, shared, told, nested=nested)
        await _complete(ctx, sub, values | await one_value.unlike(ctx.operaton, [own], more))
    except ApiError as e:
        if refused(e):
            await one_value.put_back(ctx.operaton, told)
        if claimed and refused(e):  # give the task back to its group, as it was
            try:
                await ctx.operaton.unclaim(task_id)
            except ApiError:
                # the submission's own id, not the task id from the URL (no log injection)
                _log.warning(
                    "couldn't unclaim the task of submission %s",
                    sub.id,
                    extra={"client": ctx.client.slug},
                )
        raise
    return shared


UNSAVED = "The previous step's details are still being saved"
ON_THE_WAY = "A step of this case was submitted and is still being saved. Try again in a moment"
TAKEN = "Taken; its details are being saved"
SENDING = "Saved. It's being sent to the next step, so you can close this page"
STUCK_AFTER = 3
"""Failed reconciler passes after which a save shows on Needs attention (issue 446): about 6
minutes."""


async def unsaved(ctx: ClientContext, case_id: UUID, task_id: str, *, alone: bool = False) -> bool:
    """True while a step of the case was taken by the engine but its values aren't written, or
    another step than `task_id` may have been: the engine gave no clear answer to its submit
    (`pending` with an error), and the reconciler hasn't settled it yet. Any other `pending` one
    waits for its turn or is being sent, and shows nobody anything; but whoever holds the case's
    lock (`alone`) can't save another beside it."""
    async with ctx.db.connect() as conn:
        return (
            await conn.execute(
                text(
                    "select exists (select 1 from app.submissions"
                    " where case_id = :c and (status = 'completed' or (status = 'pending'"
                    " and (:alone or last_error <> :begun) and operaton_task_id <> :t)))"
                ),
                {"c": case_id, "t": task_id, "alone": alone, "begun": BEGUN},
            )
        ).scalar_one()


async def refuse_if_unsaved(ctx: ClientContext, case_id: UUID, task_id: str) -> None:
    """409 while a step of the case is unsaved (issue 446): the next one would read none of its
    values. Every step of the case waits, not only the ones reading those fields. Within
    `reassign.moving`."""
    from zm_api import reassign  # it reads this module

    if await unsaved(ctx, case_id, task_id, alone=True):
        async with ctx.db.connect() as conn:
            stuck = await conn.execute(
                text(
                    "select exists (select 1 from app.submissions where case_id = :c"
                    " and (status = 'pending' and last_error <> :begun or status = 'completed'"
                    " and (commit_failures > 0 or updated_at < now() - interval '15 seconds')))"
                ),
                {"c": case_id, "begun": BEGUN},
            )
            # over in a moment, so the page tries again by itself; not one left to the reconciler
            code = None if stuck.scalar_one() else reassign.BUSY
        raise Conflict(UNSAVED, code=code)


async def refuse_if_on_the_way(
    conn: AsyncConnection, case_id: UUID, fields: Collection[str], but: Collection[str] = ()
) -> None:
    """Within `reassign.moving`: 409 while a submission the engine took, whose values aren't saved
    yet, writes one of `fields`, as its value would then replace the one about to be written, unseen
    (issue 477). Of one not taken yet any: it was decided on the case as it was (issue 747). `but`:
    tasks whose submission counts for nothing here."""
    found = await conn.execute(
        text(
            "select status, values from app.submissions where case_id = :c"
            " and status in ('pending', 'completed') and operaton_task_id <> all(:but)"
        ),
        {"c": case_id, "but": list(but)},
    )
    if any(r.status == "pending" or not r.values.keys().isdisjoint(fields) for r in found):
        raise Conflict(ON_THE_WAY)


async def _clashes_to_accept(
    ctx: ClientContext, view: TaskView, outcome: str | None, reason: str | None
) -> list[int]:
    """The clashes (#481, `on_clash: warn`) this approval accepts: 422 without a reason for them.
    Sending back or rejecting needs none: the value isn't accepted then."""
    step = approvals.step_of(view.release.workflow, view.task["taskDefinitionKey"])
    if step is None or outcome != "approve" or not view.unique:
        return []
    async with ctx.db.connect() as conn:
        found = await uniques.clashes_of(conn, view.unique, view.case.id)
    waiting = [c for c in found if c.accepted_at is None]
    if waiting and reason is None:
        what = ", ".join(c.label for c in waiting)
        raise FormInvalid(
            [
                FieldError(
                    path="/clash_reason", message=f"{what}: say why another case may hold it too"
                )
            ]
        )
    return [c.id for c in waiting]


LOCK_RETRIES = 3


async def _complete(ctx: ClientContext, sub: Submission, values: Mapping[str, Any]) -> None:
    """Complete the submission's task, again when it lost an optimistic lock: parallel instances
    of one step (issue 218) update the same counters, and the engine took none of the losing try.
    The one call that completes a step: it says for which submission (`handovers.MARK`)."""
    from zm_api import handovers  # it reads this module

    values = {**values, handovers.MARK: str(sub.id)}
    for attempt in range(LOCK_RETRIES):
        try:
            await ctx.operaton.complete(sub.operaton_task_id, values)
            return
        except OperatonError as e:
            if not e.locked or attempt == LOCK_RETRIES - 1:
                raise
            await asyncio.sleep(0.05 * (attempt + 1))


def refuse_if_with_another(view: TaskView, user_id: UUID) -> None:
    """409 "With <name>" when the task's assignee is another person (#232): taking it, or a
    delegate's help, comes first, and the submit's own claim would be refused anyway."""
    holder = view.task.get("assignee")
    if holder is not None and holder != str(user_id):
        raise Conflict(f"With {view.assignee_name or UNKNOWN_PERSON}")


async def set_follow_up(
    ctx: ClientContext, user_id: UUID, task_id: str, at: datetime | None
) -> TaskItem:
    """Put the task aside until `at` (or back with None): only for the one who holds it. 404
    for a task the user can't open, 409 "Take it first" for an unassigned one, "With <name>" for
    another person's and when it changed hands just now, 422 for a time not in the future."""
    from zm_api import handovers, reassign  # they read this module

    view = await open_task(ctx, user_id, task_id)
    if view.task.get("assignee") is None:
        raise Conflict("Take it first")
    refuse_if_with_another(view, user_id)
    if at is not None and at <= datetime.now(UTC):
        raise FormInvalid([FieldError(path="/at", message="Pick a time in the future")])
    async with reassign.moving(ctx, view.case.id):
        await handovers.refuse_if_moved(ctx, view.task)
        await ctx.operaton.set_follow_up(task_id, at)
    # the holder hears when it returns: the worker emits `follow_up_due` (zm_worker.notify)
    return replace(view.item, follow_up=at)


async def step_documents(
    ctx: ClientContext, view: TaskView, user_id: UUID, uploads: list[str]
) -> dict[str, list[dict[str, Any]]]:
    """The files among `uploads` this user may put on the open step they fill, by field."""
    return await _documents(
        ctx,
        uploads,
        # an upload no submission has committed yet (no version) is its uploader's to submit, or
        # the owner's of a step whose colleague answered with it (`delegation`), or, saved in the
        # step's draft (issue 478), whoever's the step is now. One with a version was submitted on
        # this step before; inside a for-each it must have been for the same item (issue 474)
        "case_id = :c and task_def_key = :t and ((version is not null and (not cast(:each as"
        " boolean) or exists (select 1 from app.submissions b where b.case_id = :c"
        " and b.task_def_key = :t and b.item = :item and b.status = 'committed'"
        " and strpos(cast(b.values -> app.files.field as text), app.files.key) > 0)))"
        " or (version is null and uploaded_by = :u)"
        " or exists (select 1 from app.task_delegations d where d.operaton_task_id = :task"
        f" and d.owner = :u and {file_in('d.values', 'app.files')})"
        " or exists (select 1 from app.step_drafts s where s.operaton_task_id = :task"
        " and s.ended_at is null and app.files.key = any(s.files)))",
        {
            "c": view.case.id,
            "t": view.task["taskDefinitionKey"],
            "u": user_id,
            "task": view.task["id"],
            "each": for_each_field(view.release.workflow, view.task["taskDefinitionKey"])
            is not None,
            "item": view.item.item_key,
        },
    )


def as_decided(view: TaskView, outcome: str | None) -> tuple[TaskView, set[str]]:
    """The step as its sender's decision leaves it, and the fields that go: an approver who doesn't
    approve fills in nothing of their form (issue 505), so nothing checks, reads, computes or clears
    a field of it, and what the case holds stays."""
    form = view.form
    unasked = form_rules.unasked_fields(form["schema"], {f"{view.form_key}_outcome": outcome})
    if not unasked:
        return view, unasked
    schema = {k: v for k, v in form["schema"].items() if k != "x-zm-asked-for"}
    schema["properties"] = {k: v for k, v in schema["properties"].items() if k not in unasked}
    schema["required"] = [k for k in schema.get("required", []) if k not in unasked]
    schema["x-zm-layout"] = []
    return replace(view, form={**form, "schema": schema, "layout": []}), unasked


async def check(
    ctx: ClientContext,
    view: TaskView,
    user_id: UUID,
    values: Mapping[str, Any],
    outcome: str | None,
    comment: str | None,
    reason: str | None,
    *,
    only: Container[str] | None = None,
) -> tuple[dict[str, Any], str | None, str | None, list[str]]:
    """Validate a submission of the open task, without recording it: `(values with the computed
    ones, outcome, comment, the document keys it uploads)`; 422 when it doesn't fit. `only`: a
    colleague's partial answer (issue 554), checked on those fields alone (`_validate`)."""
    key = view.form_key
    view, unasked = as_decided(view, outcome)
    values = {k: v for k, v in values.items() if k not in unasked}
    merged = without_computed(view.release.forms[key], values)
    unsure = view.hidden | each_filled(view.release.workflow, view.form_key)
    reads = on_page(view).reads
    starts = starts_from(view.form) if only is None else set()
    found: dict[str, Any] = {}
    if reads or starts:
        async with ctx.db.connect() as conn:
            found = await latest_values(conn, view.case.id, sorted(reads | starts))
        merged |= starting(view.form, found, unsure)[1] if starts else {}  # whatever was sent
    if outcome is not None:
        merged[f"{key}_outcome"] = outcome
    if comment is not None:
        merged[f"{key}_comment"] = comment
    flow = _flow(view.release.workflow, view.case.flow)
    # the fills first (S3-56 review): a rule over a filled field, and a filled field a rule
    # shows, read the filled value; a field its rule hides is then cleared (issue 221)
    merged = await filled(ctx, view.release.workflow, view.form, merged, view.case.id)
    hidden = form_rules.hidden_fields(view.form["schema"], merged)
    merged = _shown(view.form, merged)
    uploads = _document_keys(view.form, merged)
    documents = await step_documents(ctx, view, user_id, uploads)
    limits = await asked_limits(ctx, view)
    seen = {k: v for k, v in limits.items() if k not in view.hidden}
    _validate(
        view.form,
        merged,
        assignee_fields(flow) if flow else (),
        documents=documents,
        # a field a rule hides is written as null below: the case's region too, if it is one
        people=await people_for(ctx, flow, view.form, merged | dict.fromkeys(hidden), view.case.id)
        if flow
        else None,
        only=only,
        given={k: v for k, v in found.items() if k in reads} | seen,
    )
    if seen != limits:
        try:
            _validate(view.form, merged, only=only, given=limits)
        except FormInvalid as e:
            raise FormInvalid(
                [FieldError(path=x.path, message=UNSEEN_LIMIT) for x in e.errors or []]
            ) from None
    outcome = merged.pop(f"{key}_outcome", None)
    comment = merged.pop(f"{key}_comment", None)
    # a rejection with reasons needs one of them (#52); nothing else takes one
    approvals.check_reason(view.release.workflow, view.task["taskDefinitionKey"], outcome, reason)
    refuse_naming_self(view.release.workflow, view.task["taskDefinitionKey"], merged, user_id)
    # validated first, as on start; only what this sender could fill is theirs to compute
    merged = with_computed(
        view.release.forms[key], merged, view.form["schema"].get("properties", {})
    )
    # null, not left out: an earlier form's value of it must not drive a route
    merged |= dict.fromkeys(hidden & view.form["schema"].get("properties", {}).keys())
    return merged, outcome, comment, uploads


def _claimed(e: ApiError) -> bool:
    """Someone else took the task first: Operaton's own refusal, or (#553) the optimistic lock
    that the loser of two claims at the same moment hits instead."""
    return isinstance(e, OperatonError) and (
        e.upstream_type == "TaskAlreadyClaimedException" or e.locked
    )


def refused(e: ApiError) -> bool:
    """True when Operaton clearly didn't take the call: the task is gone, or Operaton answered
    with its own error, which it sends after rolling the command back (TaskResourceImpl.java:
    130-132): rejected values, a failing rule, someone else's claim. A timeout, an unreachable
    engine or a non-JSON answer (a proxy's 502) is no clear answer: it may have happened."""
    if isinstance(e, OperatonError):
        return e.upstream_type is not None or e.upstream_status == 400
    return True


CANT_GO_ON = (
    "This step couldn't go on because of a problem in the system, not in your answers. They are"
    " still in this form. Your admin can see it under Needs attention."
)
REFUSED = "The engine refused it: "
"""How `last_error` begins on a submission refused through no fault of its sender (issue 756)."""


def not_theirs(e: ApiError) -> bool:
    """The engine refused a submission for a reason its sender can't mend: a route or a rule of
    the release fails, or the engine itself has trouble (it answers both alike). Not values it
    rejects (400), a step someone else took or that is over, nor a case put on hold meanwhile
    (`SuspendedEntityInteractionException`, by its words: a RestException wraps it)."""
    return (
        isinstance(e, OperatonError)
        and e.upstream_type is not None
        and e.status != 400
        and not _claimed(e)
        and "is suspended" not in (e.upstream_message or "")
    )


def _refusal(e: ApiError) -> str:
    """`last_error` of a refused submission. The engine's own words are for the owner, as an
    incident's are (`attention`): never logged, nor shown to the client."""
    if "is suspended" in (getattr(e, "upstream_message", None) or ""):
        return SUSPENDED
    if isinstance(e, NotFound):
        return GONE
    if not not_theirs(e):
        return _reason(e)
    return REFUSED + (getattr(e, "upstream_message", None) or _reason(e))[:1000]


SUSPENDED = "the case was put on hold first"
GONE = "the task ended without this submission"


def _in_words(reason: str) -> str:
    """A failed submission's `last_error`, for whoever sent it."""
    if reason.startswith(REFUSED):
        return CANT_GO_ON
    return {
        SUSPENDED: "The case was put on hold before your answers were sent. They are in the step:"
        " send them again once the case goes on",
        GONE: "The step was closed before your answers were sent",
    }.get(reason, "It wasn't accepted. Your answers are in the step: open it and send them again")


def _reason(e: ApiError) -> str:
    kind = getattr(e, "upstream_type", None)
    return f"{type(e).__name__}{f' ({kind})' if kind else ''}: {e.detail}"


# --- reconciler (run by the worker) ----------------------------------------------------------


async def _engine_values(ctx: ClientContext, sub: Submission) -> dict[str, Any]:
    """`sub.engine_values` with its release's routing variables and list encoding."""
    async with ctx.db.connect() as conn:
        row = (
            await conn.execute(
                text(
                    "select routing_vars -> :k as names, workflow from app.releases"
                    " where version = :v"
                ),
                {"k": sub.form_key, "v": sub.release_version},
            )
        ).one_or_none()
        names, workflow = (row.names, row.workflow) if row else (None, {})
        sub = replace(
            sub,
            values=dict(
                await with_groups(conn, workflow, sub.values, (sub.form_key, sub.submitted_by))
            ),
        )
    return sub.engine_values(
        list(names or []), encode=encodes_lists(workflow), counts=count_names(workflow)
    )


async def _bump_attempts(conn: AsyncConnection, submission_id: UUID) -> None:
    async with conn.begin():
        await conn.execute(
            text(
                "update app.submissions set attempts = attempts + 1, updated_at = now()"
                " where id = :id"
            ),
            {"id": submission_id},
        )


async def _fail(ctx: ClientContext, sub: Submission, reason: str) -> str:
    await sent_back(ctx, sub, reason=reason)
    # not the engine's own words, which can quote a value
    said = "the engine refused it" if reason.startswith(REFUSED) else reason
    _log.error("submission %s failed: %s", sub.id, said, extra={"client": ctx.client.slug})
    return "failed"


async def _tell_sender(conn: AsyncConnection, sub: Any, step: str, why: str) -> bool:
    """`sub`: the submission, or its row. False when they were told already."""
    from zm_api import notifications  # it reads this module

    return await notifications.emit(
        conn,
        notifications.NOT_SENT,
        sub.case_id,
        f"{notifications.NOT_SENT}:{sub.id}",
        task_id=sub.operaton_task_id,
        task_key=step,
        payload={"user": str(sub.submitted_by), "reason": why},
    )


async def sent_back(
    ctx: ClientContext, sub: Submission, e: ApiError | None = None, reason: str | None = None
) -> None:
    """A submission failed after its sender was told that it is saved (issue 747): they hear why,
    once, and its answers are the step's draft. `e`: what it was refused with. `reason`: it fails
    of this only now, in the same transaction, so nobody is left untold."""
    from zm_api import step_drafts  # it reads this module

    async with ctx.db.begin() as conn:
        if reason is not None:
            await _mark(conn, sub.id, "failed", reason)
        row = (
            await conn.execute(
                text(
                    "select id, case_id, task_def_key, operaton_task_id, form_key, release_version,"
                    ' "values", comment, submitted_by, created_at, last_error from app.submissions'
                    " where id = :id and status = 'failed'"
                ),
                {"id": sub.id},
            )
        ).one_or_none()
        if row is None:
            return
        said = isinstance(e, Conflict | UnprocessableContent)  # ours, in words
        why = e.detail if e and said else _in_words(row.last_error or "")
        if not await _tell_sender(conn, sub, row.task_def_key, why):
            return
        # handed on, its answers are the draft already, which may be the new holder's by now. Of a
        # step that is gone they are for the one a repair starts in its place (`step_drafts.unsent`)
        if not (row.last_error or "").startswith(uniques.HANDED_ON):
            await step_drafts.keep(conn, row)


async def _give_back(ctx: ClientContext, sub: Submission, why: str) -> str:
    """A saved submission that can't be sent as things are now (issue 739): its answers are the open
    step's draft, and its sender is told `why`. Cancelled as for a hand-over: the first try may
    still land, and is saved then."""
    from zm_api import handovers  # it reads this module

    async with ctx.db.begin() as conn:
        for step in await handovers.cancel(conn, [sub.operaton_task_id], only=sub.id, why=None):
            await _tell_sender(conn, sub, step, why)
    # not `why`, which names a person
    _log.error("submission %s can't be sent now", sub.id, extra={"client": ctx.client.slug})
    return "failed"


async def _of_first_try(
    ctx: ClientContext, sub: Submission, task_key: str
) -> tuple[dict[str, str], bool]:
    """`_tell_engine`'s `bosses` and `counted`, worked out again from the saved answers: 422 when
    the person has no manager any more."""
    async with ctx.db.connect() as conn:
        row = (
            await conn.execute(
                text(
                    "select c.flow_key, r.workflow from app.cases c, app.releases r"
                    " where c.id = :c and r.version = :v"
                ),
                {"c": sub.case_id, "v": sub.release_version},
            )
        ).one()
    flow = _flow(row.workflow, row.flow_key)
    bosses = await field_managers(ctx, flow, sub.values) if flow else {}
    return bosses, _by_several(row.workflow, task_key)


async def _view_of(ctx: ClientContext, sub: Submission, task_key: str) -> TaskView:
    """What `refuse_if_overtaken` reads of the view that `sub` was sent from."""
    async with ctx.db.connect() as conn:
        case = await conn.execute(
            text(f"select {_CASE_COLUMNS} from app.cases where id = :c"), {"c": sub.case_id}
        )
        release = await conn.execute(
            text("select workflow, forms -> :k as form from app.releases where version = :v"),
            {"k": sub.form_key, "v": sub.release_version},
        )
        r = release.one()
        levels = await conn.execute(  # not `person`: who has left has no answer any more
            text("select department, level from app.memberships where user_id = :u"),
            {"u": sub.submitted_by},
        )
        seen = SimpleNamespace(
            case=Case(**case.mappings().one()),
            task={"taskDefinitionKey": task_key},
            release=SimpleNamespace(workflow=r.workflow),
            form_key=sub.form_key,
            form=r.form,
            hidden=await hidden_now(conn, r.workflow, {m.department: m.level for m in levels}),
        )
    return cast(TaskView, seen)


async def _reconcile_one(ctx: ClientContext, sub: Submission) -> str:
    """Settle one stuck submission: the task's history says whether the engine took it. One whose
    step was handed on since is cancelled, its answers kept as a draft (issue 506). From the look
    at it until its values are saved within `reassign.moving`."""
    from zm_api import handovers, reassign  # they read this module

    try:
        async with reassign.moving(ctx, sub.case_id) as held:
            # as it is now: the API may have sent it since it was listed
            now = await _submission(held, "id = :v", sub.id)
            await held.rollback()
            if now is None or now.status not in UNFINISHED:
                return "skipped"
            return await _settle(handovers.on(ctx, held), held, now)
    except reassign.Busy:
        return "skipped"  # as it was: the next pass takes it


async def _settle(ctx: ClientContext, held: AsyncConnection, sub: Submission) -> str:
    """`_reconcile_one` within the lock; `ctx` is `handovers.on` its connection `held`."""
    from zm_api import handovers, one_value  # they read this module

    if sub.status == "completed":  # Operaton took it: only the values are missing
        return await _commit_counted(ctx, sub)
    done, why = await _retry(ctx, held, sub, await _engine_values(ctx, sub))
    if done == "completed":
        # `completed` until the values are written, so the case's other steps wait (issue 446)
        await _set_status(ctx, sub.id, "completed")
        return await _commit_counted(ctx, sub)
    if done in ("failed", "cancelled", "unsendable"):
        # the case may have been told of it before the engine
        await one_value.as_saved(ctx, sub)
    if done == "failed":
        return await _fail(ctx, sub, why)
    if done == "unsendable":
        return await _give_back(ctx, sub, why)
    if done == "cancelled":
        async with ctx.db.begin() as conn:
            await handovers.cancel(conn, [sub.operaton_task_id], only=sub.id)
    return done


async def _retry(
    ctx: ClientContext, held: AsyncConnection, sub: Submission, values: Mapping[str, Any]
) -> tuple[str, str]:
    """Find out what became of a `pending` submission, or send it once more: `(completed | failed |
    cancelled | unsendable | retried | skipped, why it failed)`. Within `reassign.moving`, so nobody
    hands the step on between the look at whose it is and the completion."""
    from zm_api import handovers, one_value  # they read this module

    task_id, me = sub.operaton_task_id, str(sub.submitted_by)
    if not await _still_pending(held, sub.id):
        return "skipped", ""  # a hand-over cancelled it meanwhile
    try:
        task = await ctx.operaton.get_task(task_id)
    except NotFound:
        end = await handovers.ended(ctx, task_id)
        if end is not None and end.took(sub.id):  # Operaton has it: don't complete it again
            return "completed", ""
        return "failed", GONE
    holder = task.get("assignee")
    if holder is None:  # theirs to take only if nobody held it, and it is offered as it was
        now = assigned(None, offered_to(await ctx.operaton.identity_links(task_id)))
        if now != sub.assignment:
            return "cancelled", ""
    elif holder != me:
        return "cancelled", ""
    if sub.attempts >= 1:
        return "failed", "the task is still open after a retried completion"
    try:  # before the step is taken: nothing to undo
        bosses, counted = await _of_first_try(ctx, sub, task["taskDefinitionKey"])
        # the engine hears of it only now, or the API stopped as it was telling it
        if sub.last_error in (None, BEGUN):
            await refuse_if_overtaken(ctx, await _view_of(ctx, sub, task["taskDefinitionKey"]), sub)
    except (UnprocessableContent, Conflict) as e:
        return "unsendable", e.detail
    await _begun(held, sub.id)
    try:
        if holder is None:
            try:
                await ctx.operaton.claim(task_id, me)
            except ApiError as e:
                if _claimed(e):
                    return "cancelled", ""
                raise
        (_, root), shared = await one_value.of_submission(ctx, sub, values)
        own, more = task["processInstanceId"], await sub.more(ctx)
        await _tell_engine(ctx, sub, own, bosses, counted=counted)
        await one_value.tell_case(ctx.operaton, root, own, shared, one_value.Told(), nested=True)
        more = await one_value.unlike(ctx.operaton, [own], more)
        if sub.last_error is not None:  # else this is its first try (`_begun`)
            await _bump_attempts(held, sub.id)  # only now: all before it can be told again
        await _complete(ctx, sub, {**values, **more})
    except ApiError as e:
        if not refused(e):
            return "retried", ""  # no clear answer again: the next pass reads the task's history
        end = await handovers.ended(ctx, task_id)
        if end is not None and end.took(sub.id):  # the first try landed after all
            return "completed", ""
        why = _refusal(e)
        return "failed", why if not_theirs(e) or why in (
            SUSPENDED,
            GONE,
        ) else f"retry refused: {why}"
    return "completed", ""


async def _commit_counted(ctx: ClientContext, sub: Submission) -> str:
    """`commit`, counting a failure on the submission (issue 446): `committed`, or `commit_failed`
    logged at error level with the case code and how many passes failed so far."""
    from zm_api import one_value  # it reads this module

    try:
        (code, _), shared = await one_value.of_submission(ctx, sub, await _engine_values(ctx, sub))
        await _save_taken(ctx, sub, code, shared)
    except Exception as e:
        code, passes = await _count_commit_failure(ctx, sub.id, _commit_error(e))
        _log.error(
            "couldn't save the details of case %s, pass %s",
            code,
            passes,
            exc_info=True,
            extra={"client": ctx.client.slug, "case": code, "passes": passes},
        )
        return "commit_failed"
    return "committed"


def _commit_error(e: Exception) -> str:
    """What failed, for the owner on Needs attention: the driver error's class and the constraint
    it broke. Never its message, which can quote the client's values (Postgres' "Failing row
    contains (…)", asyncpg's "invalid input for query argument $3: '…'")."""
    orig: BaseException | None = getattr(e, "orig", None)
    # SQLAlchemy's asyncpg adapter wraps the driver's own error, which names the constraint
    cause = e if orig is None else orig.__cause__ or orig
    constraint = getattr(cause, "constraint_name", None)
    return type(cause).__name__ + (f" ({constraint})" if constraint else "")


async def _count_commit_failure(
    ctx: ClientContext, submission_id: UUID, error: str
) -> tuple[str | None, int]:
    """One more failed commit of the submission: (its case's code, the failures so far). Moves
    its `updated_at`, so the next pass tries it once the reconciler's age has passed again."""
    async with ctx.db.begin() as conn:
        row = (
            await conn.execute(
                text(
                    "update app.submissions s set commit_failures = s.commit_failures + 1,"
                    " last_error = :e, updated_at = now() from app.cases c"
                    " where s.id = :id and c.id = s.case_id returning c.code, s.commit_failures"
                ),
                {"id": submission_id, "e": error},
            )
        ).one_or_none()
    return (row.code, row.commit_failures) if row else (None, 0)


@dataclass(frozen=True)
class Unsaved:
    """A submission the engine took whose values failed to save `STUCK_AFTER` times or more."""

    id: UUID
    case_code: str
    flow: str
    release_version: int
    task_def_key: str
    since: datetime
    last_error: str | None


async def stuck_saves(ctx: ClientContext) -> list[Unsaved]:
    """Needs attention's unsaved steps (issue 446), the oldest first."""
    async with ctx.db.connect() as conn:
        rows = await conn.execute(
            text(
                "select s.id, c.code as case_code, c.flow_key as flow, s.release_version,"
                " s.task_def_key, s.created_at as since, s.last_error"
                " from app.submissions s join app.cases c on c.id = s.case_id"
                " where s.status = 'completed' and s.commit_failures >= :n"
                " order by s.created_at, s.id"
            ),
            {"n": STUCK_AFTER},
        )
        return [Unsaved(**r) for r in rows.mappings()]


async def refused_submissions(ctx: ClientContext) -> list[Unsaved]:
    """Needs attention's refused submissions (issue 756), the oldest first: the last one of a step
    that is still open. Sent again and taken (or on its way), or the step gone, it is off the list
    by itself; not when what was sent after it failed too."""
    async with ctx.db.connect() as conn:
        rows = (
            await conn.execute(
                text(
                    "select s.id, c.code as case_code, c.flow_key as flow, s.release_version,"
                    " s.task_def_key, s.created_at as since, s.last_error, s.operaton_task_id"
                    " from app.submissions s join app.cases c on c.id = s.case_id"
                    " where s.status = 'failed' and starts_with(s.last_error, :refused)"
                    " and c.archived_at is null and not exists (select 1 from app.submissions n"
                    " where n.case_id = s.case_id and n.operaton_task_id = s.operaton_task_id"
                    " and n.status in ('pending', 'completed', 'committed')"
                    " and n.created_at > s.created_at) order by s.created_at, s.id"
                ),
                {"refused": REFUSED},
            )
        ).mappings()
        found = {r["operaton_task_id"]: dict(r) for r in rows}  # the newest of each
    if not found:
        return []
    still = {t["id"] for t in await ctx.operaton.all_tasks({"taskIdIn": list(found)})}
    return [
        Unsaved(**{k: v for k, v in r.items() if k != "operaton_task_id"})
        for task_id, r in found.items()
        if task_id in still
    ]


async def retry_commit(ctx: ClientContext, submission_id: str) -> bool:
    """Retry from Needs attention (issue 446): one more `commit` of a stuck save, now. False: no
    submission of this id is waiting to be saved (it is an incident's, or another Retry or the
    reconciler saved it); 409 when it fails again, counted and logged like a reconciler pass."""
    try:
        sid = UUID(submission_id)
    except ValueError:
        return False
    async with ctx.db.connect() as conn:
        sub = await _submission(conn, "id = :v", sid)
    if sub is None or sub.status != "completed":
        return False
    from zm_api import handovers, reassign  # they read this module

    async with reassign.moving(ctx, sub.case_id) as held:
        done = await _commit_counted(handovers.on(ctx, held), sub)
    if done != "committed":
        raise Conflict("Its details still couldn't be saved; it stays on this list")
    return True


async def reconcile(
    ctx: ClientContext, older_than: float = 120.0, limit: int = 100
) -> Counter[str]:
    """Finish submissions stuck in `pending`/`completed` for more than `older_than` seconds.
    Each is handled under an advisory lock, so overlapping runs skip it."""
    from zm_api import handovers, reassign  # they read this module

    counts: Counter[str] = Counter()
    silent = 0
    async with ctx.db.connect() as conn:
        handed = await handovers.cancelled_cases(conn)
    for case_id in handed:  # issue 506: one the engine took after its step was handed on
        try:
            async with reassign.moving(ctx, case_id) as held:
                await handovers.landed(ctx, held, case_id)
        except reassign.Busy:
            continue
        except Exception as e:
            _log.exception(
                "looking for late completions of case %s failed",
                case_id,
                extra={"client": ctx.client.slug},
            )
            counts["error"] += 1
            silent += isinstance(e, ApiError) and not refused(e)
        if silent == 2:  # the engine is down: the other clients' passes don't wait for this one
            return counts
    async with ctx.db.connect() as conn:
        ids = (
            (
                await conn.execute(
                    text(
                        "select id from app.submissions where status in ('pending', 'completed')"
                        " and updated_at < now() - make_interval(secs => :age)"
                        " and not exists (select 1 from app.cases c"
                        " where c.id = case_id and c.deleting_at is not null)"
                        " order by updated_at limit :n"
                    ),
                    {"age": older_than, "n": limit},
                )
            )
            .scalars()
            .all()
        )
    for submission_id in ids:
        if silent == 2:
            break
        async with ctx.db.connect() as lock:
            k = f"zm_reconcile:{submission_id}"
            got = (
                await lock.execute(text("select pg_try_advisory_lock(hashtext(:k))"), {"k": k})
            ).scalar_one()
            await lock.commit()
            if not got:
                counts["skipped"] += 1
                continue
            try:
                sub = await _submission(lock, "id = :v", submission_id)
                await lock.commit()
                if sub is None or sub.status not in UNFINISHED:
                    counts["skipped"] += 1
                else:
                    done = await _reconcile_one(ctx, sub)
                    counts[done] += 1
                    silent = silent + 1 if done == "retried" else 0
            except Exception as e:  # one bad row (or engine hiccup) mustn't stall the rest
                silent = silent + 1 if isinstance(e, ApiError) and not refused(e) else 0
                _log.exception(
                    "reconciling submission %s failed",
                    submission_id,
                    extra={"client": ctx.client.slug},
                )
                counts["error"] += 1
            finally:
                await lock.rollback()  # the advisory lock is per session: it survives this
                await lock.execute(text("select pg_advisory_unlock(hashtext(:k))"), {"k": k})
                await lock.commit()
    return counts
