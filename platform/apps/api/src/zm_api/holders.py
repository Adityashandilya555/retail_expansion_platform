"""Who holds each open step of many cases (issue 460): the lists' `holders` column and filters;
and the lines of every open step on a case's own page (issue 463, `lines`).

`open_steps` reads every open step of the listed cases in one engine query, and what each is
offered to in one query over the engine's tables (REST lists a task's candidates only one task at
a time). `holder_of` says who holds one step, to one viewer:

- **taken**: the person it is assigned to; while a colleague only helps with it, still its owner
  (`reassign._holder`, #553).
- **not_taken**: the groups it is offered to, in words. The people a step names one by one (#250)
  are counted as nobody yet, and aren't listed.
- **hidden**: a field the viewer may not see decides who gets the step (`named_by`), so neither
  the person, the group nor whether someone has it is told, unless the viewer may reassign the
  step (`supervised`): whoever looks after it knows who has it. That it is open is no secret:
  the row already counts every open step (`open_tasks`) and names the stages that are open.

Whoever may see a case may see the rest: its activity already tells them who took, was given or
submitted each step, under the same field rule.
"""

import json
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import text

from zm_api import approvals, escalate, reassign, scope, takeover, tasks, team
from zm_api.context import ClientContext
from zm_api.operaton import Json
from zm_compiler import ESCALATION_TASK
from zm_schema import approvals as policy
from zm_schema import group_id, role_group
from zm_schema.groups import REGION_SEP

HolderState = Literal["taken", "not_taken", "hidden"]
PAGE = 5000  # open steps per engine request: a whole listing's in one


@dataclass(frozen=True)
class OpenStep:
    """An open step as the engine has it, whoever asks."""

    case_code: str
    key: str
    """Its task definition key."""
    holder: str | None
    """The id of whoever holds it (never a colleague only asked to help); None: nobody."""
    groups: tuple[str, ...] = ()
    """The groups it is offered to, which it keeps once someone takes it."""
    given: tuple[str, ...] = ()
    """The ids of the several people a supervisor gave it to (issue 712)."""
    before: tuple[str, ...] = ()
    """The groups that had it before that."""


@dataclass(frozen=True)
class Department:
    key: str
    name: str


@dataclass(frozen=True)
class Holder:
    """Who holds an open step, as one viewer may know it."""

    state: HolderState
    departments: tuple[Department, ...]
    """Those of the levels it is offered to, else its stage's: what a department filter reads."""
    user_id: str | None = None
    """`taken`: who."""
    name: str | None = None
    group: str | None = None
    """`not_taken`: whom it is offered to, e.g. "Design · L1", "Role: Store manager" or, given to
    several people, "Meera or Dev"; None when the flow offers it to people by name."""


_OFFERED = """
select t.id_ as task_id, p.business_key_ as code,
  coalesce(array_agg(distinct l.group_id_) filter (where l.group_id_ is not null), '{}') as groups,
  coalesce(array_agg(distinct l.user_id_) filter (where l.user_id_ is not null), '{}') as people,
  (select v.text_ from operaton.act_ru_variable v
    where v.task_id_ = t.id_ and v.name_ = 'zm_given') as given
from operaton.act_ru_task t
join operaton.act_ru_execution p on p.id_ = t.proc_inst_id_
left join operaton.act_ru_identitylink l on l.task_id_ = t.id_ and l.type_ = 'candidate'
where t.id_ = any(:ids)
group by t.id_, p.business_key_
"""
"""Each task's case (a stage's process has the case's business key) and candidate groups."""


async def open_steps(ctx: ClientContext, codes: Collection[str]) -> list[OpenStep]:
    """Every open step of the cases `codes`, oldest first: one engine query and one of ours,
    whatever the count."""
    if not codes:
        return []
    return list((await _steps(ctx, await _tasks(ctx, codes))).values())


async def _tasks(ctx: ClientContext, codes: Collection[str]) -> list[Json]:
    query = {
        "processInstanceBusinessKeyIn": sorted(codes),
        "sorting": [{"sortBy": "created", "sortOrder": "asc"}],
    }
    return await ctx.operaton.all_tasks(query, page=PAGE)


async def _steps(ctx: ClientContext, found: list[Json]) -> dict[str, OpenStep]:
    """The engine's tasks as steps, by task id."""
    if not found:
        return {}
    async with ctx.db.connect() as conn:
        rows = await conn.execute(text(_OFFERED), {"ids": [t["id"] for t in found]})
        offered = {r.task_id: r for r in rows}
    return {
        t["id"]: OpenStep(
            r.code,
            t["taskDefinitionKey"],
            reassign._holder(t),
            tuple(sorted(r.groups)),
            tuple(sorted(r.people)) if r.given else (),
            tuple(json.loads(r.given)["groupId"]) if r.given else (),
        )
        for t in found
        if (r := offered.get(t["id"])) is not None  # None: completed since the first query
    }


def people(steps: Iterable[OpenStep]) -> set[UUID]:
    """The people whose names `holder_of` needs, for the caller's one names query."""
    ids = (i for s in steps for i in (s.holder, *s.given))
    return {u for i in ids if (u := tasks._person_uuid(i)) is not None}


def named_by(workflow: Mapping[str, Any], flow: Mapping[str, Any], key: str) -> set[str] | None:
    """The fields that decide who gets the step: the person field it is assigned from, an
    approver's person, region or manager field, the inputs of an approver's rule table. None for
    a step this release doesn't have: nobody can say what decided it."""
    step = approvals.step_of(workflow, key)
    if step is not None:
        a = policy.approver(step.approval["chain"][step.ids.index(key)])
        if "rule" in a:
            return set(workflow["rules"][a["rule"]]["inputs"])
        named = {a[k] for k in ("from_field", "region_from", "manager_of") if k in a}
        return named - {"initiator"}
    if key == ESCALATION_TASK:  # raised to a level or a role, which the activity names
        return set()
    if tasks.stage_of(workflow, key) is None or "__appr_" in key:
        return None
    performer = (reassign._step_def(flow, key) or {}).get("performer") or {}
    return {performer[k] for k in ("from_field", "people_from_field") if k in performer}


def decided_by(
    workflow: Mapping[str, Any], flow: Mapping[str, Any], key: str, hidden: Collection[str]
) -> bool:
    """Whether one of the fields `hidden` decides who gets step `key`: whoever has it isn't named
    to another than themselves."""
    return not (named_by(workflow, flow, key) or set()).isdisjoint(hidden)


def offer_is_secret(
    workflow: Mapping[str, Any], flow: Mapping[str, Any], key: str, hidden: Collection[str]
) -> bool:
    """Whether naming whom the free step `key` is offered to would tell the value of one of the
    fields `hidden`."""
    deciding = named_by(workflow, flow, key)
    return deciding is None or not deciding.isdisjoint(hidden)


def is_secret(
    workflow: Mapping[str, Any], flow: Mapping[str, Any], key: str, hidden: Collection[str]
) -> bool:
    """Whether naming whoever holds, or held, step `key` would tell the value of one of the fields
    `hidden`: one that decides who gets it, or whom its SLA may have given it to (nothing says it
    did not). True too for a step this release doesn't have."""
    deciding = named_by(workflow, flow, key)
    return deciding is None or not set(hidden).isdisjoint(
        deciding | _escalation_fields(workflow, flow, key)
    )


@dataclass(frozen=True)
class Viewed:
    """A case, and the fields its viewer may not see."""

    id: UUID
    workflow: Mapping[str, Any]
    flow: Mapping[str, Any]
    hidden: Collection[str]


async def supervised(
    ctx: ClientContext,
    me: tasks.Person,
    cases: Mapping[str, Viewed],
    steps: Iterable[OpenStep],
) -> set[OpenStep]:
    """Of `steps`, those a hidden field decides which `me` may reassign all the same (issue 712):
    whoever looks after a step is told who has it. `cases`: by code. No query unless a field does
    decide one, else a few whatever the count."""
    asked = [
        (s, c)
        for s in steps
        if (c := cases.get(s.case_code)) is not None
        and c.hidden
        and is_secret(c.workflow, c.flow, s.key, c.hidden)
    ]
    if not asked:
        return set()
    reads = {c.id: takeover.reads(c.workflow, c.flow) for _, c in asked}
    values: dict[UUID, dict[str, Any]] = {}
    holdings: scope.Holdings = {}
    async with ctx.db.connect() as conn:
        who = {u for s, _ in asked if (u := tasks._person_uuid(s.holder)) is not None}
        levels = await team._levels(conn, who)
        if wanted := set().union(*reads.values()):
            values = await team._values(conn, {i for i, fields in reads.items() if fields}, wanted)
            holdings = await scope.holdings(conn, me.id)
    return {
        s
        for s, c in asked
        if reassign.may_reassign(
            c.workflow,
            c.flow,
            s.key,
            me.levels,
            me.roles,
            levels.get(u, {}) if (u := tasks._person_uuid(s.holder)) is not None else None,
            takeover.Facts(values.get(c.id, {}), holdings),
        )
    }


def _levels(groups: Iterable[str]) -> dict[str, set[int]]:
    """Department → the levels of it among `groups`, whatever their region."""
    out: dict[str, set[int]] = {}
    for g in groups:
        if m := escalate.LEVEL_GROUP.fullmatch(g.partition(REGION_SEP)[0]):
            out.setdefault(m["department"], set()).add(int(m["level"]))
    return out


def holder_of(
    workflow: Mapping[str, Any],
    flow: Mapping[str, Any],
    step: OpenStep,
    hidden: Collection[str],
    names: Mapping[str, str],
    known: Collection[OpenStep] = (),
) -> Holder:
    """Who holds the step, to a viewer who may not see the fields `hidden`. `names`: by id, of
    `people`; `known`: the steps they look after (`supervised`)."""
    called = {d["key"]: d["name"] for d in workflow["org"]["departments"]}

    def departments(keys: Iterable[str]) -> tuple[Department, ...]:
        return tuple(Department(k, called.get(k, k)) for k in keys)

    stage = tasks.stage_of(workflow, step.key)
    at = departments([stage["department"]] if stage else [])
    if step.holder is not None:
        secret = is_secret(workflow, flow, step.key, hidden)
    else:
        secret = offer_is_secret(workflow, flow, step.key, hidden)
    if secret and step not in known:
        return Holder("hidden", at)
    levels = _levels(step.groups)
    whose = departments(sorted(levels | _levels(step.before))) or at
    if step.holder is not None:
        name = names.get(step.holder, tasks.UNKNOWN_PERSON)
        # an assignee that isn't one of our people (set in the engine by hand) has no id to give
        known = step.holder if tasks._person_uuid(step.holder) else None
        return Holder("taken", whose, user_id=known, name=name)
    words = [
        f"{called.get(d, d)} · " + ", ".join(f"L{n}" for n in sorted(ns))
        for d, ns in sorted(levels.items())
    ]
    words += [escalate.group_label(workflow, g) for g in step.groups if g.startswith("role__")]
    words += sorted(names.get(i, tasks.UNKNOWN_PERSON) for i in step.given)
    return Holder("not_taken", whose, group=" or ".join(words) or None)


def of_case(
    workflow: Mapping[str, Any],
    flow: Mapping[str, Any],
    steps: Iterable[OpenStep],
    hidden: Collection[str],
    names: Mapping[str, str],
    known: Collection[OpenStep] = (),
) -> list[Holder]:
    """The holders of a case's open steps, each different one once."""
    return list(dict.fromkeys(holder_of(workflow, flow, s, hidden, names, known) for s in steps))


# --- a case's own page (issue 463) ------------------------------------------------------------


@dataclass(frozen=True)
class Line:
    """An open step as anyone who may see the case reads it: never its form."""

    id: str
    """Its task id, which the API tells only to those who may open the task."""
    name: str
    holder: Holder
    own_department: bool
    """It is with a department the viewer belongs to (`Holder.departments`)."""
    item: str | None = None
    """Inside a for-each block, the item it is for; None when the viewer may not see the list."""
    due: datetime | None = None
    due_hidden: bool = False
    """A date field the viewer may not see is its deadline, so `due` is None."""
    key: str = ""
    """Its task definition key."""
    more_time: bool = False
    """The viewer may give it more time, or ask for it (issue 720)."""


def _sla(workflow: Mapping[str, Any], flow: Mapping[str, Any], key: str) -> Mapping[str, Any]:
    """The step's SLA, an approval step's its own or its approval's; {} without one."""
    step = approvals.step_of(workflow, key)
    if step is not None:
        return policy.task_sla(workflow, step.task, step.ids.index(key))
    return policy.task_sla(workflow, reassign._step_def(flow, key) or {})


def line_of(
    workflow: Mapping[str, Any],
    flow: Mapping[str, Any],
    step: OpenStep,
    item: tasks.TaskItem,
    hidden: Collection[str],
    names: Mapping[str, str],
    levels: Mapping[str, int],
    known: Collection[OpenStep] = (),
) -> Line:
    """The step's line, to a viewer with `levels` who may not see the fields `hidden`."""
    holder = holder_of(workflow, flow, step, hidden, names, known)
    due = _sla(workflow, flow, step.key).get("due")
    secret = isinstance(due, Mapping) and due["field"] in hidden
    return Line(
        id=item.id,
        name=item.name,
        holder=holder,
        own_department=any(d.key in levels for d in holder.departments),
        item=None if tasks.for_each_field(workflow, step.key) in hidden else item.item,
        due=None if secret else item.due,
        due_hidden=secret,
        key=step.key,
    )


async def lines(
    ctx: ClientContext,
    code: str,
    case: Viewed,
    me: tasks.Person,
) -> list[Line]:
    """Every open step of one case, oldest first, as `line_of` tells it."""
    found = await _tasks(ctx, [code])
    steps = await _steps(ctx, found)
    if not steps:
        return []
    items = [item for item, _, _ in await tasks._items(ctx, found, None) if item.id in steps]
    async with ctx.db.connect() as conn:
        names = await tasks.names_of(conn, people(steps.values()))
    known = await supervised(ctx, me, {code: case}, steps.values())
    return [
        line_of(case.workflow, case.flow, steps[i.id], i, case.hidden, names, me.levels, known)
        for i in items
    ]


def _escalation_fields(workflow: Mapping[str, Any], flow: Mapping[str, Any], key: str) -> set[str]:
    """The person fields the step's SLA escalates it to."""
    targets = [e["to"] for e in _sla(workflow, flow, key).get("escalate") or []]
    return {t["from_field"] for t in targets if isinstance(t, Mapping) and "from_field" in t}


def told_words(workflow: Mapping[str, Any], to: Any) -> str | None:
    """Whom a deadline only told (issue 516), as its rule says it, never a person's name; None for
    a person field, whose name the viewer may not know."""
    if isinstance(to, str):
        return {
            "performer": "whoever has the step",
            "holders_manager": "the holder's manager",
            "initiator": "whoever started the case",
            "next_level": "the next level",
        }.get(to)
    if "role" in to:
        return escalate.group_label(workflow, role_group(to["role"]))
    if "department" in to:
        return escalate.group_label(workflow, group_id(to["department"], to["level"]))
    return None


def escalated_to(
    workflow: Mapping[str, Any],
    flow: Mapping[str, Any],
    key: str,
    group: str | None,
    name: str | None,
    hidden: Collection[str],
) -> str | None:
    """Whom an automatic escalation of the step went to, in words: the `group`, else the person
    `name`. None when a field the viewer may not see could have named that person: the one the SLA
    escalates to, or the step's own holder when it goes to the holder's manager."""
    if group is not None:
        return escalate.group_label(workflow, group)
    targets = [e["to"] for e in _sla(workflow, flow, key).get("escalate") or []]
    deciding = _escalation_fields(workflow, flow, key)
    holder = named_by(workflow, flow, key) if "holders_manager" in targets else set()
    if not targets or holder is None or (deciding | holder) & set(hidden):
        return None
    return name or tasks.UNKNOWN_PERSON
