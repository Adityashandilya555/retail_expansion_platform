"""Missing approvals (issue 844): what a release's added approval means for a site past its step.

A move (`migration`) puts a case at its current position on the new release and never replays what
came before it, so an approval the release added to a step the case had finished is asked for
apart from the steps: one request per (case, approval step), `app.missing_approvals`, written when
the move is recorded (`migration.refresh`). It holds each time the step was done without the
approval (`runs`): one, or one per item of a step done for each item of a list. Which those are is
one reading, `recheck.verdict`, for the sites a release change lists and for the requests.

**States.** `paused` (the flow comes to the step again and asks by itself), `to_choose` (a client
admin says who), `open` (asked) and `refused` hold the case; `watching` (whether it is needed can't
be told yet, or its rule says no) doesn't; `approved`, `waived` and `not_needed` are closed.
`settle` reads the case again and moves a request between them, so one the normal flow asks after
all isn't asked twice.

**Waiting points.** The compiler puts one before each stage an approval names (`needed_by`) and
before the end of a flow with approvals (`zm_schema.approvals.points`). One is open when
`zm_pass_<point>` holds the id of the process definition the case runs on. The start of a case sets
it, so a case that began on its release never stops there; a move changes the definition, so a
moved case finds every point closed until `let_on` opens it, once no request holds it.

Both run within the case's lock (`reassign.moving`), after anything that may let a case go on, and
from the worker each pass (`sweep`).
"""

import asyncio
import json
import logging
import re
from collections import Counter, defaultdict
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from functools import partial
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.engine import Row
from sqlalchemy.ext.asyncio import AsyncConnection

from zm_api import (
    approvals,
    handovers,
    missing_details,
    notifications,
    org_moves,
    reassign,
    recheck,
    releases,
    tasks,
    unreachable,
)
from zm_api.barred import ALLOW
from zm_api.context import ClientContext
from zm_api.errors import NotFound, UnprocessableContent
from zm_api.operaton import Json, OperatonError
from zm_api.recheck import Rule, Verdict
from zm_api.releases import ReleaseRow
from zm_api.step_gates import activities
from zm_compiler.compile import hold_node, hold_rule_node, pass_var
from zm_schema import flat_stages, group_id, role_group
from zm_schema.approvals import (
    END,
    allows_self,
    approver,
    approver_levels,
    manager_var,
    points,
    step_ids,
    step_name,
    up_var,
)
from zm_schema.groups import region_group
from zm_schema.locale import timezone_of
from zm_schema.models import RuleTable
from zm_schema.rules import default_row
from zm_schema.rules import var as rule_var

_log = logging.getLogger(__name__)

Status = Literal[
    "paused", "to_choose", "open", "refused", "watching", "approved", "waived", "not_needed"
]
HOLDS: tuple[Status, ...] = ("paused", "to_choose", "open", "refused")
"""The states that hold the case at a waiting point."""
OPENED = "missing_approval_opened"
FROM_NOW_ON = "Only from now on"
AGAIN = "10 minutes"
"""How long a request that holds a case waits before the worker reads the case again."""
_PARALLEL = 8


# --- where the case is --------------------------------------------------------------------------


@dataclass(frozen=True)
class At:
    """An instance of the case that stands at a waiting point."""

    instance: str
    definition: str
    point: str
    suspended: bool


@dataclass(frozen=True)
class Standing:
    """A case as the engine has it now."""

    at: dict[str, set[str]] = field(default_factory=dict)
    """Stage key → the activity ids it is at there."""
    beside: set[str] = field(default_factory=set)
    """What its main process is at."""
    marks: dict[str, Any] = field(default_factory=dict)
    values: dict[str, Any] = field(default_factory=dict)
    points: tuple[At, ...] = ()
    alone: bool = False
    """Nothing of it runs but what waits: no step can lead it on."""


_WAITS = re.compile(r"(?:hold|holdrule|join|after|early|run)_")
_POINT = re.compile(r"hold(?:rule)?_(.+)")


async def standing(ctx: ClientContext, case: tasks.Case, release: ReleaseRow) -> Standing:
    main_key = release.process_keys.get(case.flow, "")
    subflow = f"{main_key.removesuffix(f'__{case.flow}')}__sub__"
    runs = [r for r in await ctx.operaton.history_instances(case.code) if not r.get("endTime")]
    runs.sort(key=lambda r: r["id"] != case.process_instance_id)  # the main one first
    trees = await asyncio.gather(*(ctx.operaton.activity_instances(r["id"]) for r in runs))
    held = await asyncio.gather(*(ctx.operaton.values(r["id"]) for r in runs))
    out, stood, alone = Standing(), list[At](), True
    for run, tree, values in zip(runs, trees, held, strict=True):
        key, found = str(run.get("processDefinitionKey")), activities(tree)
        ids = {str(a.get("activityId")) for a in found}
        out.values.update(values)  # a running stage's own value is newer than the main one's
        if key != main_key and not key.startswith(subflow):
            out.at.setdefault(key.rsplit("__", 1)[-1], set()).update(ids)
            alone = False
            continue
        for name, mark in values.items():
            if name.startswith("m_") and mark is not None:
                out.marks.setdefault(name.removeprefix("m_"), mark)
        for a in sorted(ids):
            if a.startswith("call_"):
                out.at.setdefault(a.removeprefix("call_"), set())
            elif m := _POINT.fullmatch(a):
                suspended = run.get("state") == "SUSPENDED"
                stood.append(At(run["id"], str(run["processDefinitionId"]), m[1], suspended))
            elif not _WAITS.match(a):
                alone = False
        if key == main_key:
            out.beside.update(ids)
    return replace(out, points=tuple(stood), alone=alone)


# --- what it lacks ------------------------------------------------------------------------------


@dataclass(frozen=True)
class Reading:
    """What a case's records and the engine say of one approval step."""

    rule: Rule
    verdict: Verdict
    values: Mapping[str, Any]


def _approvals(
    old: Mapping[str, Any], new: Mapping[str, Any], flow: str, moved: Mapping[Any, Any]
) -> list[Rule]:
    """The approval steps of `new` that `old` lacks, asks of fewer or asks by another rule."""
    return [r for r in recheck.changed_rules(old, new, flow, moved) if r.kind == "approval"]


async def _busy(
    ctx: ClientContext, case: tasks.Case, rules: Sequence[Rule]
) -> tuple[dict[str, set[str]], set[str]]:
    """Step → the items the flow still brings to its approval (they are at the step, at one before
    it in the block, or at its approval), for the rules in a for-each; and the steps with an open
    task whose item can't be told, so nothing can be said of them now."""
    leads = {
        r.item["id"]: set(r.seq[: r.seq.index(r.item["id"]) + 1])
        for r in rules
        if r.looped and r.item["id"] in r.seq
    }
    if not leads:
        return {}, set()
    every = await ctx.operaton.all_tasks({"processInstanceBusinessKey": case.code})
    steps = set().union(*leads.values())
    found = [t for t in every if recheck._step(t["taskDefinitionKey"]) in steps]
    busy: dict[str, set[str]] = {}
    unknown: set[str] = set()
    for item, _, _ in await tasks._items(ctx, found, None, archived=True):
        at = recheck._step(tasks._form_key({"formKey": item.form_key, "taskDefinitionKey": ""}))
        for step, before in leads.items():
            if at not in before:
                continue
            if item.item_key is None:
                unknown.add(step)
            else:
                busy.setdefault(step, set()).add(item.item_key)
    return busy, unknown


@dataclass(frozen=True)
class Records:
    """What the database has of a case, for its missing approvals."""

    rec: recheck.CaseRecords
    counts: Mapping[str, Any]
    imported: set[str]
    created_by: UUID | None


async def records(
    conn: AsyncConnection, ids: list[UUID], workflow: Mapping[str, Any]
) -> dict[UUID, Records]:
    recs = await recheck.records(conn, ids)
    counts = await tasks.case_counts(conn, ids, workflow)
    rows = await conn.execute(
        text(
            "select c.id, c.created_by, array(select stage from app.case_stage_imports i"
            " where i.case_id = c.id) as imported from app.cases c where c.id = any(:ids)"
        ),
        {"ids": ids},
    )
    return {
        r.id: Records(recs[r.id], counts.get(r.id, {}), set(r.imported), r.created_by) for r in rows
    }


async def read(
    ctx: ClientContext,
    case: tasks.Case,
    old: ReleaseRow,
    new: ReleaseRow,
    rules: Sequence[Rule],
    known: Records,
    now: Standing,
    org: Sequence[org_moves.Plan],
) -> dict[str, Reading]:
    """Approval step → what the case, which came from `old`, lacks of it; none for a step that
    can't be read now."""
    from zm_api import migration  # it opens requests as it records a move

    if not rules:
        return {}
    busy, unknown = await _busy(ctx, case, rules)
    ahead = {p.point for p in now.points}
    first = old
    if case.started_version not in (None, old.version):
        async with ctx.db.connect() as conn:
            first = await migration._release(conn, case.started_version)
    # a move gave the engine null for what only a later release sends: nobody said so
    added = migration._new_names(first, new, case.flow)
    facts = recheck.Facts(
        values={
            **{k: v for k, v in now.values.items() if v is not None or k not in added},
            **known.rec.values,
            **known.counts,
            "initiator_groups": now.values.get("initiator_groups"),
        },
        types=tasks.field_types(new.workflow, new.workflow.get("fields", {})),
        levels=tasks._org_levels(new.workflow),
        zone=timezone_of(new.workflow),
        done=dict(known.rec.done),
        sent=dict(known.rec.sent),
        at=now.at,
        marks=now.marks,
        beside=now.beside,
        again=migration._again(new.workflow, case.flow, set(now.at)) | ahead,
        left=migration._left(new.workflow, case.flow, set(now.at), now.beside),
        due=set(
            missing_details.places(
                new.workflow, new.forms, case.flow, case.started_version, known.rec.values
            )
        ),
        on=old.version,
        moves=org,
        imported=known.imported,
        busy=busy,
    )
    fired_on = partial(releases.release_for_task, ctx)
    await recheck.deadlines(
        ctx.operaton, old, (), fired_on, case.flow, case.code, list(rules), facts
    )
    out = {}
    for r in rules:
        if r.item["id"] in unknown:
            continue
        out[r.id] = Reading(r, recheck.verdict(r, facts), facts.values)
    return out


def next_status(was: Status | None, v: Verdict, *, at_point: bool, alone: bool) -> Status | None:
    """What a request is once its case was read again; None: there is none (`was` is None) and none
    is needed. `at_point`: the case stands where it waits for this approval; `alone`: nothing of
    it runs, so no step leads it on. A new `open` is still to be given to someone (`_ask`)."""
    if v.state == "covered" or (v.state == "asked" and not v.runs):
        return was and "not_needed"
    if v.state in ("no", "away"):  # a corrected answer may bring it back
        return was and "watching"
    if v.state == "before" and at_point and alone:
        return "to_choose"
    if v.state in ("before", "asked"):
        return "paused"
    if was in ("to_choose", "open", "refused"):
        return was
    if any(r.sure for r in v.runs):
        return "open"
    return "to_choose" if at_point else "watching"


# --- who is asked -------------------------------------------------------------------------------

Entry = dict[str, Any]
"""Whom a request is asked of: `{department, level, region?}`, `{role}` or `{user}`."""


def _entry(group: str) -> Entry | None:
    if group.startswith("role__"):
        return {"role": group.removeprefix("role__")}
    if (place := org_moves.parse_group(group)) is None:
        return None
    department, level, region = place
    return {"department": department, "level": level} | ({"region": region} if region else {})


def groups_of(asked: Iterable[Mapping[str, Any]], moved: Mapping[Any, Any]) -> set[str]:
    """The groups of `asked` now, `moved` being where the org moves since took each level."""
    out = set()
    for a in asked:
        if "role" in a:
            out.add(role_group(a["role"]))
        elif "department" in a:
            place = moved.get((a["department"], a["level"]), (a["department"], a["level"]))
            region = a.get("region")
            out.add(region_group(*place, region) if region else group_id(*place))
    return out


def users_of(asked: Iterable[Mapping[str, Any]]) -> set[str]:
    return {a["user"] for a in asked if "user" in a}


def placed(asked: Iterable[Entry], org: Sequence[org_moves.Plan], on: int) -> list[Entry]:
    """`asked`, each level where the org moves since took it: since release `on`, or since the one
    that was the newest when a client admin chose it (`on` of the entry)."""
    return [_at(a, org_moves.since(org, a.get("on", on))) for a in asked]


def _at(a: Entry, moved: Mapping[Any, Any]) -> Entry:
    place = moved.get((a.get("department"), a.get("level")))
    return {**a, "department": place[0], "level": place[1]} if place else dict(a)


async def approver_now(
    ctx: ClientContext,
    release: ReleaseRow,
    flow_key: str,
    rule: Rule,
    values: Mapping[str, Any],
    created_by: UUID | None,
) -> list[Entry]:
    """Whom the approval step asks, as the flow would on the case's values now (`compile.approver`);
    empty: nobody, or it can't be told."""
    workflow, chain = release.workflow, rule.item["approval"]["chain"]
    i = step_ids(rule.item["id"], chain).index(rule.id)
    a = approver(chain[i])
    flow = tasks._flow(workflow, flow_key) or {}
    if "role" in a:
        return [{"role": a["role"]}]
    if "region_from" in a:
        region = values.get(a["region_from"])
        place = {"department": a["department"], "level": a["level"]}
        return [place | {"region": region}] if isinstance(region, str) and region else []
    if "department" in a:
        levels = approver_levels(chain, i, tasks._org_levels(workflow).get(a["department"], []))
        return [{"department": a["department"], "level": n} for n in levels]
    if "from_field" in a:
        return [{"user": u} for u in sorted(missing_details._ids(values.get(a["from_field"])))]
    if "manager_of" in a:
        who, up = str(a["manager_of"]), int(a.get("up") or 1)
        person = created_by if who == "initiator" else values.get(who)
        try:
            boss = (await tasks.managers(ctx, flow, who, person)).get(manager_var(who, up))
        except UnprocessableContent:  # no manager is set, and no fallback
            return []
        back = a.get("fallback")
        return [{"user": boss}] if boss else [dict(back)] if back and person else []
    if "relative" in a:
        had = [g for g in str(values.get("initiator_groups") or "").split(",") if g]
        try:
            groups = tasks.initiator_up(workflow, flow, had).get(up_var(a["up"]), "")
        except UnprocessableContent:
            return []
    else:
        table = RuleTable.model_validate(workflow["rules"][a["rule"]])
        row = default_row(table)
        got = values.get(rule_var(a["rule"], a["output"]))
        groups = str(got or (row.then[a["output"]] if row else ""))
    return [e for g in groups.split(",") if (e := _entry(g.strip()))]


async def named_now(
    ctx: ClientContext,
    release: ReleaseRow,
    case: tasks.Case,
    rule: Rule,
) -> list[Entry]:
    """Whom the release asks for this approval of the case, read now; empty: it can't be told."""
    async with ctx.db.connect() as conn:
        known = (await records(conn, [case.id], release.workflow))[case.id]
    values = (await standing(ctx, case, release)).values | known.rec.values
    return await approver_now(ctx, release, case.flow, rule, values, known.created_by)


def _department(workflow: Mapping[str, Any], stage: str) -> str | None:
    for flow in tasks.flat_flows(workflow):
        for s in flow["stages"]:
            if s["key"] == stage:
                return str(s["department"])
    return None


def able(everyone: reassign.Everyone, groups: set[str], users: set[str]) -> set[UUID]:
    """The active people of `groups`, and those of `users`."""
    return {
        uid
        for uid, (_, levels, roles, regions) in everyone.items()
        if str(uid) in users or tasks.Person(uid, levels, frozenset(roles), regions).groups & groups
    }


@dataclass(frozen=True)
class Past:
    """Who did what of a case so far."""

    seen: list[dict[str, Any]]
    """Its submissions (`tasks.decisions_of`)."""
    filled: Sequence[tuple[str, set[str], UUID]]
    """Each missing detail filled in: the step it was kept under, its fields, and who did."""


async def pasts(ctx: ClientContext, cases: Collection[UUID]) -> dict[UUID, Past]:
    """Of several cases in one read, for a list of their requests."""
    async with ctx.db.connect() as conn:
        seen = await tasks.decisions_of(conn, cases)
        rows = await conn.execute(
            text(
                "select case_id, step, fields, done_by from app.missing_details"
                " where case_id = any(:c) and status = 'done' and done_by is not null"
            ),
            {"c": list(cases)},
        )
    filled: dict[UUID, list[tuple[str, set[str], UUID]]] = {c: [] for c in cases}
    for r in rows:
        filled[r.case_id].append((r.step, set(r.fields), r.done_by))
    return {c: Past(seen[c], filled[c]) for c in cases}


async def kept_from(
    ctx: ClientContext,
    case: tasks.Case,
    workflow: Mapping[str, Any],
    step: str,
    runs: Sequence[Mapping[str, Any]],
    past: Past | None = None,
) -> tuple[set[UUID], list[set[UUID]]]:
    """Who may not decide approval `step` of the case: whoever did the work or another step of its
    approval (`tasks._kept`), and whoever filled in a missing detail of it; and, for each of
    `runs`, who approved that one already. `past`: the case's, if it is read already."""
    task = step.partition("__appr_")[0]
    past = past or (await pasts(ctx, [case.id]))[case.id]
    seen = past.seen
    kept = await tasks._kept(ctx, workflow, step, case, seen)
    found = approvals.step_of(workflow, step)
    apart = found is not None and not allows_self(found.approval, workflow.get("schema_version"))
    if apart:
        mine = missing_details.fields_of(workflow, task)
        kept |= {who for at, fields, who in past.filled if at == task or fields & mine}
    places = {str(d["id"]): i for i, d in enumerate(seen)}

    def is_of(key: str) -> bool:
        # any step of it, by its task: an org move since may have renumbered the level in its id
        return key == step or apart and key.startswith(f"{task}__appr_")

    return kept, [
        {
            d["submitted_by"]
            for d in seen[places.get(run["submission"] or "", -1) + 1 :]
            if d["item"] == run["item"] and is_of(d["task_def_key"])
        }
        for run in runs
    ]


async def _ask(
    ctx: ClientContext,
    release: ReleaseRow,
    case: tasks.Case,
    r: Reading,
    now: Standing,
    created_by: UUID | None,
    held: tuple[set[str], set[str]],
    moved: Mapping[Any, Any],
    *,
    again: bool = False,
    chosen: Sequence[Entry] = (),
) -> tuple[Status, list[Entry]]:
    """Whether the release's approver is asked at once: the case is in a stage of the department
    whose step it is, and someone active can take it; else a client admin says who. `held`: the
    groups active people hold, and their ids; `moved`: the org moves since `release`. When all of
    them did the work themselves, whoever the approval falls back to is asked too (issue 503).
    `again`: it was asked before, so wherever the case is now; `chosen`: of whom a client admin
    chose then, as the newest release numbers them."""
    asked = list(chosen) or await approver_now(
        ctx, release, case.flow, r.rule, r.values, created_by
    )
    later, moved = moved, {} if chosen else moved
    groups, active = held
    reach = groups_of(asked, moved) & groups or users_of(asked) & active
    home = _department(release.workflow, r.rule.stage)
    here = {_department(release.workflow, k) for k in now.at}
    if not reach or not (again or home in here):
        return "to_choose", asked
    kept, decided = await kept_from(ctx, case, release.workflow, r.rule.id, _runs(r.verdict))
    out = kept | (set.intersection(*decided) if decided else set())
    everyone = await reassign.people(ctx)
    if able(everyone, groups_of(asked, moved), users_of(asked)) <= out:
        to = r.rule.item["approval"].get("if_all_barred")
        if isinstance(to, Mapping):
            to = {k: v for k, v in to.items() if v is not None}
            asked = [*asked, _at(to, later) if chosen else to]
            if able(everyone, groups_of(asked, moved), users_of(asked)) <= out:
                return "to_choose", asked
        elif to != ALLOW:
            return "to_choose", asked
    return "open", asked


# --- the requests -------------------------------------------------------------------------------

_ROWS = (
    "select a.*, c.code, c.created_by, c.release_version as runs_on, c.started_version"
    " from app.missing_approvals a join app.cases c on c.id = a.case_id"
)


RUNS = (
    "exists (select from operaton.act_ru_execution e, app.cases x"
    " where x.id = a.case_id and e.id_ = x.process_instance_id)"
)
"""A site that ended is asked for nothing, and isn't read; one reopened is again."""


async def _rows(conn: AsyncConnection, where: str, params: Mapping[str, Any]) -> list[Row[Any]]:
    found = await conn.execute(text(f"{_ROWS} where {where} order by a.opened_at, a.id"), params)
    return list(found.all())


def renamed(workflow: Mapping[str, Any], step: str, moved: Mapping[Any, Any]) -> str:
    """The approval step `step` of `workflow` as the releases after it name it: its id holds its
    level, which the org moves `moved` may have taken elsewhere."""
    task = step.partition("__appr_")[0]
    for f in tasks.flat_flows(workflow):
        for t in tasks._flow_tasks(f):
            if t["id"] == task and (chain := (t.get("approval") or {}).get("chain")):
                now = step_ids(task, [recheck._renumbered(x, moved) for x in chain])
                return dict(zip(step_ids(task, chain), now, strict=True)).get(step, step)
    return step


def why(r: Rule) -> str:
    if r.added is not None:
        return r.added.why
    return f"finished {r.item['name']} before the rule of this approval changed"


def _runs(v: Verdict) -> list[Json]:
    return [
        {"submission": str(r.id) if r.id else None, "item": r.item, "need": r.need, "sure": r.sure}
        for r in v.runs
    ]


@dataclass(frozen=True)
class New:
    """A request to write when the move is recorded."""

    case: tasks.Case
    rule: Rule
    status: Status
    runs: list[Json]
    asked: list[Entry]
    text: str = ""


async def _told(
    conn: AsyncConnection,
    release: ReleaseRow,
    row_id: UUID,
    case_id: UUID,
    rule: Rule,
    asked: Iterable[Mapping[str, Any]],
    moved: Mapping[Any, Any],
    actor: UUID | None = None,
) -> None:
    """The event that tells the people a request is asked of; again each time it is asked."""
    n = (
        await conn.execute(
            text("select jsonb_array_length(log) from app.missing_approvals where id = :id"),
            {"id": row_id},
        )
    ).scalar_one()
    payload = {
        "id": str(row_id),
        "name": title(release.workflow, rule),
        "groups": sorted(groups_of(asked, moved)),
        "users": sorted(users_of(asked)),
    }
    key = f"{OPENED}:{row_id}:{n}"
    await notifications.emit(conn, OPENED, case_id, key, actor=actor, payload=payload)


def title(workflow: Mapping[str, Any], rule: Rule) -> str:
    """ "Agreement check: Legal L3 approval"."""
    link, _ = recheck.link_of(rule)
    return step_name(workflow, rule.item["name"], {**link, "mode": "one"})


# --- what publishing would ask ------------------------------------------------------------------


@dataclass
class Passed:
    """An approval a release adds, and the running cases that are past its step without it."""

    rule: Rule
    imported: bool
    """They did the step before they were imported: a question of its own."""
    codes: list[str] = field(default_factory=list)

    @property
    def key(self) -> str:
        """The rule group a release change keeps the choice under (`release_change.group_key`)."""
        r = self.rule
        return f"{r.kind}:{r.stage}:{r.id}" + (":imported" if self.imported else "")


async def on_publish(ctx: ClientContext, new: ReleaseRow) -> list[Passed]:
    """What moving the running cases to `new` would ask for, which needn't be published yet: the
    question the Publish window asks. Read again at the move, so this changes nothing."""
    if not new.waits:
        return []
    async with ctx.db.connect() as conn:
        org = await org_moves._move_releases(conn)
        if new.version not in {v for v, _ in org} and org_moves.moves_of(new.workflow):
            org = [*org, (new.version, org_moves.release_levels(new.workflow))]
        rows = await conn.execute(
            text(
                "select release_version, process_instance_id, code from app.cases"
                " where release_version < :v and deleting_at is null order by release_version, code"
            ),
            {"v": new.version},
        )
        older = list(rows)
        olds = {v: await _release(conn, v) for v in {r.release_version for r in older}}
    added = {
        (v, f["key"]): _approvals(
            old.workflow, new.workflow, f["key"], org_moves.since(org, old.version)
        )
        for v, old in olds.items()
        for f in new.workflow["flows"]
    }
    older = [r for r in older if any(x for (v, _), x in added.items() if v == r.release_version)]
    if not older:
        return []
    running = {
        i["id"]
        for i in await ctx.operaton.process_instances([r.process_instance_id for r in older])
    }
    async with ctx.db.connect() as conn:
        found = await tasks._cases_by_code(
            conn, [r.code for r in older if r.process_instance_id in running]
        )
        known = await records(conn, [c.id for c in found.values()], new.workflow)
    gate = asyncio.Semaphore(_PARALLEL)

    async def one(case: tasks.Case) -> dict[str, Reading]:
        k, old = known[case.id], olds[case.release_version]
        past = added.get((old.version, case.flow), [])
        if not past:
            return {}
        async with gate:
            now = await standing(ctx, case, old)
            return await read(ctx, case, old, new, past, k, now, org)

    out: dict[str, Passed] = {}
    cases = [found[r.code] for r in older if r.code in found]
    for case, readings in zip(cases, await asyncio.gather(*map(one, cases)), strict=True):
        for r in readings.values():
            if r.verdict.runs and (r.rule.added or any(x.sure for x in r.verdict.runs)):
                it = Passed(r.rule, _imported(r.rule, known[case.id]))
                out.setdefault(it.key, it).codes.append(case.code)
    return list(out.values())


# --- opening, when a move is recorded -----------------------------------------------------------


async def to_open(
    ctx: ClientContext,
    old: ReleaseRow,
    new: ReleaseRow,
    codes: Collection[str],
    choices: Mapping[str, Mapping[str, Any]],
    change_id: UUID | None = None,
    *,
    half: bool = False,
) -> list[New]:
    """The requests of the cases a move took from `old` to `new`, read again now that they moved:
    one may have finished the step meanwhile. `choices`: what was chosen per case
    (`migration.settled`); `change_id`: the release change, whose choice per group holds for a case
    that had nothing to choose then. `half`: a part of some case didn't move, so its steps may still
    end on `old`, which doesn't ask: a request waits for each approval ahead of it too."""
    if not new.waits or not codes:
        return []
    async with ctx.db.connect() as conn:
        org = await org_moves._move_releases(conn)
        flows = {f["key"] for f in new.workflow["flows"]}
        added = {
            f: _approvals(old.workflow, new.workflow, f, org_moves.since(org, old.version))
            for f in flows
        }
        if not any(added.values()):
            return []
        found = (await tasks._cases_by_code(conn, codes)).values()
        known = await records(conn, [c.id for c in found], new.workflow)
        live = await live_steps(conn, [c.id for c in found], org)
        held = (await unreachable.held(conn))[:2]
        change = (
            await conn.execute(
                text("select changed, sites from app.release_changes where id = :id"),
                {"id": change_id},
            )
        ).one_or_none()
        changed, sites = change or ({}, {})
    moved, gate = org_moves.since(org, new.version), asyncio.Semaphore(_PARALLEL)

    async def one(case: tasks.Case) -> list[New]:
        k = known[case.id]
        # read for a step without a submission too: its deadline may have ended it
        rules = [r for r in added.get(case.flow, []) if r.id not in live.get(case.id, ())]
        if not rules:
            return []
        async with gate:
            try:
                now = await standing(ctx, case, new)
                readings = await read(ctx, case, old, new, rules, k, now, org)
            except (NotFound, OperatonError) as e:
                if isinstance(e, OperatonError) and e.upstream_status is None:
                    raise  # unreachable: the next pass records the move
                # one case that can't be read doesn't hold the move up: it is read again later
                _log.warning("%s: what it missed can't be read yet", case.code, exc_info=True)
                now, readings = Standing(), {}
            out = []
            for rule in rules:
                r = readings.get(rule.id)
                status = r and next_status(None, r.verdict, at_point=False, alone=False)
                ahead = status == "paused" and r is not None and not r.verdict.runs
                if r is not None and (status is None or ahead and not half):
                    continue
                it = Passed(rule, _imported(rule, k))
                chosen = choices.get(case.code)
                # a move by hand is this site's choice too
                own = chosen if change is None else sites.get(case.code)
                choice = _choice(it, chosen, changed, (own or {}).get("choice"))
                runs = _runs(r.verdict) if r is not None else []
                if r is None or ahead:
                    if choice != "keep":
                        out.append(New(case, rule, "paused", [], []))  # the next pass reads it
                        continue
                    if r is None and not (it.imported or rule.item["id"] in k.rec.done):
                        continue  # nothing tells that it is past the step: nothing is let go
                if choice == "keep":
                    out.append(New(case, rule, "waived", runs, [], FROM_NOW_ON))
                elif choice == "reopen":  # its stage is redone, and the flow asks
                    out.append(New(case, rule, "paused", runs, []))
                elif status == "open" and r is not None:
                    status, asked = await _ask(ctx, new, case, r, now, k.created_by, held, moved)
                    out.append(New(case, rule, status, runs, asked))
                elif status is not None:
                    out.append(New(case, rule, status, runs, []))
            return out

    return [n for found in await asyncio.gather(*map(one, found)) for n in found]


def _imported(rule: Rule, known: Records) -> bool:
    """Its step was done before the case was imported, and not since."""
    return rule.stage in known.imported and rule.item["id"] not in known.rec.done


def _choice(
    passed: Passed,
    chosen: Mapping[str, Any] | None,
    changed: Mapping[str, Mapping[str, Any]],
    own: str | None = None,
) -> str:
    """`ask`, `keep` or `reopen` for one approval of one case. `own`: what was picked for the case
    itself, which beats its rule groups (`changed`)."""
    rule = passed.rule.id
    mine = [x for x in (chosen or {}).get("rechecks", ()) if x["rule"] == rule]
    default = "keep" if passed.imported else "ask"  # as `release_change.default_choice`
    group = own or changed.get(passed.key, {}).get("choice", default)
    if chosen is None or not mine:  # it finished the step after the choice was made
        return "keep" if group == "keep" else "ask"
    if chosen["choice"] == "ask":
        return "ask" if rule in chosen.get("asks", ()) else "keep"
    if group == "keep":
        return "keep"  # its stage is redone for another approval, chosen apart from this one
    return str(chosen["choice"])


async def live_steps(
    conn: AsyncConnection,
    ids: list[UUID],
    org: Sequence[org_moves.Plan],
    only: Sequence[Status] = (*HOLDS, "watching"),
) -> dict[UUID, set[str]]:
    """Case → the approval steps it has a live request for (one of `only`), as the newest release
    names them."""
    where = "a.status = any(:only) and a.case_id = any(:ids)"
    rows = await _rows(conn, where, {"ids": ids, "only": list(only)})
    workflows = await tasks._workflows(conn, {r.release_version for r in rows})
    out: dict[UUID, set[str]] = defaultdict(set)
    for r in rows:
        moved = org_moves.since(org, r.release_version)
        out[r.case_id].add(renamed(workflows[r.release_version], r.step, moved))
    return out


async def open_requests(
    conn: AsyncConnection, old: ReleaseRow, new: ReleaseRow, found: Sequence[New]
) -> int:
    """Writes `found` in the transaction that records the move."""
    if not found:
        return 0
    moved = org_moves.since(await org_moves._move_releases(conn), new.version)
    for n in found:
        entry = {"status": n.status, "text": n.text}
        row = (
            await conn.execute(
                text(
                    "insert into app.missing_approvals (case_id, flow, task, step, from_version,"
                    " release_version, why, status, runs, asked, log, closed_at) values"
                    " (:c, :f, :t, :s, :from, :v, :why, :status, cast(:runs as jsonb),"
                    " cast(:asked as jsonb), jsonb_build_array(cast(:log as jsonb)"
                    " || jsonb_build_object('at', now())), case when :closed then now() end)"
                    " on conflict (case_id, step) where closed_at is null do nothing returning id"
                ),
                {
                    "c": n.case.id,
                    "f": n.case.flow,
                    "t": n.rule.item["id"],
                    "s": n.rule.id,
                    "from": old.version,
                    "v": new.version,
                    "why": why(n.rule),
                    "status": n.status,
                    "runs": json.dumps(n.runs),
                    "asked": json.dumps(n.asked),
                    "log": json.dumps(entry),
                    "closed": n.status == "waived",
                },
            )
        ).scalar_one_or_none()
        if row is not None and n.status == "open":
            await _told(conn, new, row, n.case.id, n.rule, n.asked, moved)
    return len(found)


# --- keeping them true, and letting the case on -------------------------------------------------


async def _put(
    conn: AsyncConnection,
    row: Row[Any],
    status: Status,
    *,
    by: UUID | None = None,
    said: str = "",
    key: str | None = None,
    **sets: Any,
) -> bool:
    """Moves a request to `status` with what else changed of it; False when someone was first. Its
    log says what happened to it, so nothing when only its `runs` were read anew. `key`: the
    Idempotency-Key it was answered with, which no reader of the log is told."""
    entry = {"status": status, "text": said} | ({"by": str(by)} if by else {})
    entry |= {"key": key} if key else {}
    names = {"step", "release_version", "chosen"} & sets.keys()
    also = "".join(f", {k} = :{k}" for k in sorted(names))
    also += "".join(f", {k} = cast(:{k} as jsonb)" for k in ("runs", "asked") if k in sets)
    params = {k: json.dumps(v) if k in ("runs", "asked") else v for k, v in sets.items()}
    done = await conn.execute(
        text(
            f"update app.missing_approvals set status = :status, checked_at = now(){also},"
            " log = case when :happened then log || jsonb_build_array(cast(:log as jsonb)"
            " || jsonb_build_object('at', now())) else log end,"
            " closed_at = case when :closed then now() end"
            " where id = :id and status = :was and closed_at is null"
        ),
        {
            "id": row.id,
            "was": row.status,
            "status": status,
            "log": json.dumps(entry),
            "happened": status != row.status or by is not None,
            "closed": status in ("approved", "waived", "not_needed"),
            **params,
        },
    )
    return bool(done.rowcount)


async def _unready(conn: AsyncConnection, case: tasks.Case) -> bool:
    """Nothing is decided about the case while a move of it runs, or its stage is still to be
    redone after one: what it lacks is read once that is through."""
    from zm_api import migration  # it opens requests as it records a move

    moving = await conn.execute(
        text(
            "select exists (select from app.case_migrations"
            " where status = 'running' and :c = any(case_ids))"
        ),
        {"c": case.id},
    )
    return bool(moving.scalar_one() or await migration._pending_reopens(conn, [case.code]))


async def settle(
    ctx: ClientContext, case: tasks.Case, release: ReleaseRow, now: Standing
) -> list[Row[Any]] | None:
    """Within the case's lock: its live requests, each moved to the state the case is in now; None
    when that can't be read yet."""
    from zm_api import repair  # it reads this module

    live = "a.closed_at is null and a.case_id = :c"
    async with ctx.db.connect() as conn:
        rows = await _rows(conn, live, {"c": case.id})
        if not rows:
            return []
        known = (await records(conn, [case.id], release.workflow))[case.id]
        org = await org_moves._move_releases(conn)
        olds = {v: await _release(conn, v) for v in {r.from_version for r in rows}}
        named = await tasks._workflows(conn, {r.release_version for r in rows})
        held = (await unreachable.held(conn))[:2]
    upto = [p for p in org if p[0] <= release.version]
    later = org_moves.since(org, release.version)
    flow = next(f for f in release.workflow["flows"] if f["key"] == case.flow)
    waits, stood = points(release.workflow, flow), {p.point for p in now.points}
    unread = False
    changes = []
    tell: dict[UUID, tuple[list[Entry], Mapping[Any, Any]]] = {}
    for version, old in olds.items():
        moved = org_moves.since(upto, version)
        rules = {r.id: r for r in _approvals(old.workflow, release.workflow, case.flow, moved)}
        mine = [r for r in rows if r.from_version == version]
        steps = {
            r.id: renamed(
                named[r.release_version], r.step, org_moves.since(upto, r.release_version)
            )
            for r in mine
        }
        wanted = [rules[s] for s in dict.fromkeys(steps.values()) if s in rules]
        readings = await read(ctx, case, old, release, wanted, known, now, upto)
        for r in mine:
            step = steps[r.id]
            if step not in rules:
                gone = f"v{release.version} doesn't ask for it"
                changes.append((r, None, "not_needed", {}, gone))
                continue
            if (reading := readings.get(step)) is None:
                unread = True
                continue
            at_point = any(step in waits.get(p, ()) for p in stood)
            status = next_status(r.status, reading.verdict, at_point=at_point, alone=now.alone)
            sets: dict[str, Any] = {"runs": _runs(reading.verdict)}
            if status == "open" and r.status != "open":
                ask = partial(_ask, ctx, release, case, reading, now, known.created_by, held, later)
                chosen = placed(r.asked, org, r.release_version) if r.chosen else []
                if chosen and (found := await ask(again=True, chosen=chosen))[0] == "open":
                    # with whom it falls back to, if they may not; numbered as the newest release
                    newest = max([release.version, *(v for v, _ in org)])
                    sets["asked"] = [{**e, "on": newest} for e in found[1]]
                    tell[r.id] = (found[1], {})
                else:
                    status, asked = await ask(again=any(x["status"] == "open" for x in r.log))
                    sets |= {"asked": asked, "chosen": False}
                    sets |= {"step": step, "release_version": release.version}
                    tell[r.id] = (asked, later)
            if status != r.status or sets["runs"] != r.runs:
                changes.append((r, reading.rule, status, sets, ""))
    # one that starts to hold the case: its points may have been opened before
    starts = [r for r, _, status, *_ in changes if status in HOLDS and r.status not in HOLDS]
    if starts:
        names = [pass_var(p) for p in waits]
        await repair._take_back(ctx, case, names, {})
    async with ctx.db.begin() as conn:
        for r, rule, status, sets, said in changes:
            if await _put(conn, r, status, said=said, **sets) and status == "open" != r.status:
                assert rule is not None
                await _told(conn, release, r.id, case.id, rule, *tell[r.id])
        await conn.execute(
            text(
                "update app.missing_approvals set checked_at = now()"
                " where case_id = :c and closed_at is null"
            ),
            {"c": case.id},
        )
    async with ctx.db.connect() as conn:
        return None if unread else await _rows(conn, live, {"c": case.id})


async def _release(conn: AsyncConnection, version: int) -> ReleaseRow:
    from zm_api import migration

    return await migration._release(conn, version)


def _nodes(release: Mapping[str, Any]) -> set[str]:
    """The activity ids of every waiting point of a release's workflow."""
    found = {p for f in release["flows"] for p in points(release, f)}
    return {node(p) for p in found for node in (hold_node, hold_rule_node)}


async def go_on(ctx: ClientContext, case: tasks.Case) -> int:
    """Within the case's lock: settles its requests, then opens each point it stands at that none
    of them holds. How many it opened. It changes nothing while a move of the case, or a redo
    chosen with one, is under way, or while answers of it aren't saved yet."""
    async with ctx.db.connect() as conn:
        case = (await tasks._cases_by_code(conn, [case.code]))[case.code]
        release = await _release(conn, case.release_version)
        if not release.waits or case.archived_at is not None or await _unready(conn, case):
            return 0
        mine = f"a.closed_at is null and a.case_id = :c and {RUNS}"
        waiting = await _rows(conn, mine, {"c": case.id})
    nodes = _nodes(release.workflow)
    here = {"businessKey": case.code, "activityIdIn": sorted(nodes)}
    if not waiting and not (nodes and await ctx.operaton.find_instances(here)):
        return 0
    if await tasks.unsaved(ctx, case.id, "", alone=True):
        return 0
    now = await standing(ctx, case, release)
    rows = await settle(ctx, case, release, now)
    if rows is None:
        return 0
    async with ctx.db.connect() as conn:
        org = await org_moves._move_releases(conn, release.version)
        named = await tasks._workflows(conn, {r.release_version for r in rows})
    holding = {
        renamed(named[r.release_version], r.step, org_moves.since(org, r.release_version))
        for r in rows
        if r.status in HOLDS
    }
    flow = next(f for f in release.workflow["flows"] if f["key"] == case.flow)
    waits = points(release.workflow, flow)
    known = {d["id"] for d in await ctx.operaton.definitions_in(release.deployment_id)}
    opened = 0
    for p in now.points:
        if p.suspended or p.definition not in known or holding & set(waits.get(p.point, ())):
            continue
        try:
            # one variable by itself: letting the last branch on may end the instance
            await ctx.operaton.set_variable(p.instance, pass_var(p.point), p.definition)
            opened += 1
        except NotFound:  # it went on or ended meanwhile
            pass
        except OperatonError as e:
            if e.upstream_status is None:
                raise
            _log.error("%s can't be let on at %s: %s", case.code, p.point, e.fault)
    return opened


async def let_past(
    ctx: ClientContext,
    held: Mapping[str, Sequence[tuple[str, str, str]]],
    to: int,
    change_id: UUID,
) -> int:
    """Opens the points each case (by code) waits at, of those release `to`, which it is to move
    to, doesn't have: (process instance, point, definition). How many cases it let on. What it
    lacks there stays asked for until it moved, so it can't finish without it; at its end there is
    nothing to move, and a release without that wait asks for no approval at all. None once a
    publish replaced the release change `change_id`: the newest may ask for it again."""
    from zm_api import migration  # it opens requests as it records a move

    if not held:
        return 0
    async with ctx.db.connect() as conn:
        found = await tasks._cases_by_code(conn, held)
    done = 0
    for code, points_ in held.items():
        try:
            async with ctx.db.begin() as lock:
                # no publish until this case is through; waited for before anyone at it has to wait
                if await migration.chosen_release(lock, ctx.client.slug, change_id) != to:
                    return done
                async with reassign.moving(ctx, found[code].id, on=lock):
                    if any(point == END for _, point, _ in points_):
                        live = "a.closed_at is null and a.case_id = :c"
                        for r in await _rows(lock, live, {"c": found[code].id}):
                            await _put(lock, r, "not_needed", said=f"v{to} doesn't ask for it")
                    for instance, point, definition in points_:
                        await ctx.operaton.set_variable(instance, pass_var(point), definition)
            done += 1
        except (reassign.Busy, NotFound):  # someone is changing it, or it went on: the next pass
            continue
        except OperatonError as e:
            if e.upstream_status is None:
                raise
            _log.error("%s can't be let on to move: %s", code, e.fault)
    return done


async def after(ctx: ClientContext, case: tasks.Case, held: AsyncConnection | None = None) -> None:
    """`go_on` for a case that moved, right after something may have let it go on. `held`: the
    connection that has the case's lock already. What fails here the worker does within a minute
    (`sweep`): it never fails what was done before it."""
    if case.started_version == case.release_version:
        return
    try:
        if held is not None:
            await go_on(handovers.on(ctx, held), case)
            return
        if reassign.full(ctx):  # whoever asked has their answer already: no second wait in line
            _log.info("%s: letting it on is left to the worker", case.code)
            return
        async with reassign.moving(ctx, case.id, in_line=0) as held:  # nor if it fills up now
            await go_on(handovers.on(ctx, held), case)
    except Exception:
        _log.warning("%s: letting it on is left to the worker", case.code, exc_info=True)


async def sweep(ctx: ClientContext) -> Counter[str]:
    """The worker's pass: every case at a waiting point, and every live request not looked at for
    a while. A case an open request holds is read again only then."""
    out: Counter[str] = Counter()
    async with ctx.db.connect() as conn:
        workflows = (
            (
                await conn.execute(
                    text(
                        "select workflow from app.releases r where waits and exists"
                        " (select from app.cases c where c.release_version = r.version"
                        " and c.started_version <> c.release_version)"
                    )
                )
            )
            .scalars()
            .all()
        )
        nodes = sorted(set().union(*(map(_nodes, workflows))))
        live = await _rows(conn, f"a.closed_at is null and c.archived_at is null and {RUNS}", {})
        old = await conn.execute(
            text(
                "select id from app.missing_approvals where closed_at is null"
                f" and checked_at < now() - interval '{AGAIN}'"
            )
        )
        stale = set(old.scalars())
    if not nodes and not live:
        return out
    due = {r.code for r in live if r.id in stale}
    running = {
        i["businessKey"]
        for i in (await ctx.operaton.find_instances({"activityIdIn": nodes}) if nodes else [])
        if i.get("businessKey")
    }
    fresh = {r.code for r in live if r.status in HOLDS} - due
    async with ctx.db.connect() as conn:
        found = await tasks._cases_by_code(conn, (running - fresh) | due)
    for case in found.values():
        try:
            async with reassign.moving(ctx, case.id) as held:
                out["let_on"] += await go_on(handovers.on(ctx, held), case)
        except reassign.Busy:  # someone is changing it: the next pass
            continue
        except Exception:  # one case's failure doesn't stop the others
            _log.exception("%s: its missing approvals can't be read", case.code)
    return +out + await finished_without(ctx)


FINISHED = """
select c.code, c.release_version as on_version, array(
    select distinct m.from_version from app.case_migrations m
    where c.id = any(m.case_ids) and m.status <> 'running') as came_from
from app.cases c
join app.releases r on r.version = c.release_version and r.waits
join operaton.act_hi_procinst h on h.id_ = c.process_instance_id
where c.started_version <> c.release_version and h.end_time_ is not null
  and (c.approvals_checked_at is null or c.approvals_checked_at < h.end_time_)
  and exists (select from operaton.act_hi_varinst v where v.proc_inst_id_ = h.id_
              and v.name_ = 'case_status' and v.text_ = 'completed')
order by h.end_time_ limit 50"""


async def finished_without(ctx: ClientContext) -> Counter[str]:
    """The worker's pass: each moved case that has ended as completed is read once more, by the same
    reading that finds what a move misses. None should ever lack an approval there, as the last
    waiting point is before the end; one that does is our fault, and is logged as an error."""
    out: Counter[str] = Counter()
    async with ctx.db.connect() as conn:
        rows = (await conn.execute(text(FINISHED))).all()
        if not rows:
            return out
        org = await org_moves._move_releases(conn)
        versions = {v for r in rows for v in (r.on_version, *r.came_from)}
        known = {v: await _release(conn, v) for v in versions}
        cases = await tasks._cases_by_code(conn, {r.code for r in rows})
    for r in rows:
        case, olds = cases[r.code], {v: known[v] for v in r.came_from}
        try:
            lacks = await _lacked(ctx, case, olds, known[r.on_version], org)
        except Exception as e:
            if isinstance(e, OperatonError) and e.upstream_status is None:
                raise  # unreachable: the next pass reads it
            # said once: it must not keep the others from being read
            _log.exception("%s has finished, and what it lacks can't be read", case.code)
            lacks = set()
        if lacks:
            out["finished_without_approval"] += 1
            _log.error("%s finished without %s", case.code, ", ".join(sorted(lacks)))
        async with ctx.db.begin() as conn:
            await conn.execute(
                text("update app.cases set approvals_checked_at = now() where id = :c"),
                {"c": case.id},
            )
    return out


async def _lacked(
    ctx: ClientContext,
    case: tasks.Case,
    olds: Mapping[int, ReleaseRow],
    new: ReleaseRow,
    org: Sequence[org_moves.Plan],
) -> set[str]:
    """The approval steps of `new` that a case which came there from `olds` has ended without."""
    flow = next((f for f in new.workflow["flows"] if f["key"] == case.flow), None)
    if flow is None:
        return set()
    # ponytail: what a sub-flow's own stages lack isn't read: its marks are in its process
    marks = {f"m_{s['key']}": s["key"] for s in flat_stages(new.workflow, flow)}
    left = await ctx.operaton.history_variables([case.process_instance_id], list(marks))
    now = Standing(marks={marks[v["name"]]: v["value"] for v in left}, alone=True)
    async with ctx.db.connect() as conn:
        mine = (await records(conn, [case.id], new.workflow))[case.id]
        settled = await conn.execute(
            text(
                "select step from app.missing_approvals"
                " where case_id = :c and closed_at is not null"
            ),
            {"c": case.id},
        )
        closed = set(settled.scalars())
    lacks: set[str] = set()
    for v, old in olds.items():
        moved = org_moves.since([p for p in org if p[0] <= new.version], v)
        every = _approvals(old.workflow, new.workflow, case.flow, moved)
        rules = [x for x in every if x.id not in closed]
        found = await read(ctx, case, old, new, rules, mine, now, org)
        lacks |= {
            k
            for k, x in found.items()
            if x.verdict.state == "missing" and any(run.sure for run in x.verdict.runs)
        }
    return lacks
