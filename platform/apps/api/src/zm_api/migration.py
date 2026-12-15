"""Move running cases to the active release (#66, blueprint §11 "Live changes").

By default a running case finishes on the release it started on (#43). The owner may move cases
of an older release to the active one, from the console, in two steps:

1. **Impact** (`impact`): for each older release that still has running cases, Operaton builds
   the migration plans (`POST /migration/generate`, `/migration/validate`) from that release's
   process definitions to the active one's, one per process: the flow's main process and each
   stage's. Operaton checks a plan only against the two definitions; whether a case can follow
   it is ours to check, before anything moves: every activity the case is in now (its main
   process's stage call activities and, inside each running stage, its open steps) must have an
   instruction. A case moves cleanly, or its problems say which stage or step the active release
   no longer has. Fields the active release requires of running cases (the owner's "running
   sites too" decision) that the case has no value for are listed as notes.
2. **Move** (`start`): the owner confirms some of the cases that move cleanly; the impact is
   computed again for them under a per-client lock (refused if any no longer moves), and
   Operaton migrates them in batches (`/migration/executeAsync`), one per pair of definitions:
   the running stages first, then the main processes. A called stage is a process of its own,
   which migrating its caller doesn't move (CallActivityBehavior.java:68-86), hence the pairs;
   once the main process runs the new definition, the stages it calls next come from the new
   release (`calledElementBinding="deployment"`, CallableElementUtil.java:94-96). Open tasks keep
   their ids and assignees (MigratingUserTaskInstance.java:64-83).

The move is recorded in `app.case_migrations` (0018). Reading it (`refresh`) asks Operaton how
far the batches are; once none is left running, each case's main process tells which release it
runs now, and `app.cases.release_version` follows: from then on the case shows the active
release's forms, labels and stages. The worker reads the running move each pass (`settle`), and
so does the next move, so this happens with the console closed too. A requirement added later
still binds only cases started from its release, unless the owner decided otherwise
(`tasks.binding`).
"""

import asyncio
import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import Query
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection

from zm_api import corrections, releases, repair, tasks
from zm_api.context import ClientContext, OwnerCtx, owner_router
from zm_api.drafts import OwnedClient
from zm_api.errors import Conflict, NotFound, UnprocessableContent
from zm_api.operaton import Json, OperatonClient
from zm_api.releases import ReleaseRow
from zm_schema import approvals as policy
from zm_schema.rules import var as rule_var

_PARALLEL = 8
"""Operaton calls in flight at once while reading the cases' activity trees."""


# --- the plans --------------------------------------------------------------------------------


@dataclass
class Plan:
    """One process's migration plan between two releases' definitions."""

    source_id: str
    target_id: str
    body: Json
    """As `/migration/generate` answered it: what `/migration/executeAsync` takes."""
    mapped: set[str]
    """The source activities with an instruction."""
    failures: dict[str, list[str]]
    """Source activity → why Operaton refuses its instruction (`/migration/validate`)."""


class Plans:
    """The plans from one release to another, generated once per process key as cases need them.
    A key the target release doesn't have has no plan (None)."""

    def __init__(
        self,
        operaton: OperatonClient,
        source: list[Json],
        target: list[Json],
        renames: Mapping[str, Mapping[str, str]] | None = None,
    ) -> None:
        self.operaton = operaton
        self.renames = renames or {}
        self.key_of = {d["id"]: d["key"] for d in source}
        self.source = {d["key"]: d["id"] for d in source}
        self.target = {d["key"]: d["id"] for d in target}
        self._plans: dict[str, asyncio.Task[Plan | None]] = {}

    @classmethod
    async def between(cls, operaton: OperatonClient, old: ReleaseRow, new: ReleaseRow) -> "Plans":
        source, target = await asyncio.gather(
            operaton.definitions_in(old.deployment_id), operaton.definitions_in(new.deployment_id)
        )
        return cls(operaton, source, target, parallel_renames(old, new))

    async def _generate(self, key: str) -> Plan | None:
        if key not in self.source or key not in self.target:
            return None
        body = await self.operaton.generate_migration(self.source[key], self.target[key])
        # the gateways of a parallel group were renamed in schema v4 (issue 215): the generated
        # plan maps only equal ids, so those are mapped here
        have = {a for i in body.get("instructions") or [] for a in i.get("sourceActivityIds") or []}
        extra = [
            {"sourceActivityIds": [old], "targetActivityIds": [new]}
            for old, new in self.renames.get(key, {}).items()
            if old not in have
        ]
        if extra:
            body = {**body, "instructions": [*(body.get("instructions") or []), *extra]}
        report = await self.operaton.validate_migration(body)
        failures: dict[str, list[str]] = {}
        for found in report.get("instructionReports") or []:
            for activity in (found.get("instruction") or {}).get("sourceActivityIds") or []:
                failures.setdefault(activity, []).extend(found.get("failures") or [])
        mapped = {
            a for i in body.get("instructions") or [] for a in i.get("sourceActivityIds") or []
        }
        return Plan(self.source[key], self.target[key], body, mapped, failures)

    async def of(self, key: str) -> Plan | None:
        if key not in self._plans:
            self._plans[key] = asyncio.ensure_future(self._generate(key))
        return await self._plans[key]


def _stage_units(
    workflow: Mapping[str, Any], main: str, flow_key: str
) -> Iterable[tuple[str, Any]]:
    """(process key, stage) for every stage of a flow and of the sub-flows (S3-54)."""
    flow = next((f for f in workflow.get("flows") or [] if f.get("key") == flow_key), {})
    for stage in flow.get("stages") or []:
        yield f"{main}__{stage.get('key')}", stage
    prefix = main.removesuffix("__" + flow_key) + "__sub__"
    for name, sub in (workflow.get("subflows") or {}).items():
        for stage in sub.get("stages") or []:
            yield f"{prefix}{name}__{stage.get('key')}", stage


def parallel_renames(old: ReleaseRow, new: ReleaseRow) -> dict[str, dict[str, str]]:
    """Process key → {old gateway id: new gateway id}, for a release from schema v3 or older to
    v4 or later (issue 215). A v3 parallel group at item `i` of a stage had the gateways
    `split{i}` and `join{i}`; a v4 block `<key>` has `<key>__split` and `<key>__join`. The
    groups and the blocks are matched by position (the n-th group of a stage, the n-th parallel
    block of it), and only in a stage where their counts agree: a case waiting at a join can then
    move. (The v3 compiler had no `enter{i}` node: the flow entered a group at `split{i}`.)"""
    # v4's blocks are what every later schema has (v5 added org moves only, #332)
    old_v, new_v = old.workflow.get("schema_version") or 0, new.workflow.get("schema_version") or 0
    if old_v > 3 or new_v < 4:
        return {}
    out: dict[str, dict[str, str]] = {}
    for flow_key, main in old.process_keys.items():
        target = dict(_stage_units(new.workflow, new.process_keys.get(flow_key, main), flow_key))
        for pkey, stage in _stage_units(old.workflow, main, flow_key):
            items = stage.get("tasks") or []
            groups = [i for i, x in enumerate(items) if isinstance(x, dict) and "parallel" in x]
            blocks = [
                x["key"]
                for x in (target.get(pkey) or {}).get("tasks") or []
                if isinstance(x, dict) and "lanes" in x
            ]
            if groups and len(groups) == len(blocks):
                for i, k in zip(groups, blocks, strict=True):
                    out.setdefault(pkey, {}).update(
                        {f"split{i}": f"{k}__split", f"join{i}": f"{k}__join"}
                    )
    return out


def activities(tree: Mapping[str, Any]) -> list[Json]:
    """Every activity an instance is in now, below its root (the process itself): activity
    instances and transition instances (an asynchronous continuation waiting to run)."""
    out: list[Json] = []
    for child in tree.get("childActivityInstances") or []:
        out.append(child)
        out.extend(activities(child))
    out.extend(tree.get("childTransitionInstances") or [])
    return out


# --- impact -----------------------------------------------------------------------------------


@dataclass
class Running:
    """One running case on an older release, as the impact screen shows it."""

    code: str
    flow: str
    stages: list[str] = field(default_factory=list)
    """The stages it is in now, by name."""
    open_steps: list[str] = field(default_factory=list)
    """Its open steps (user tasks), by name."""
    problems: list[str] = field(default_factory=list)
    """Why it can't move; empty: it moves cleanly."""
    notes: list[str] = field(default_factory=list)
    """What changes for it when it moves, e.g. a field now required that it has no value for."""
    instances: dict[str, str] = field(default_factory=dict)
    """Process instance id → its process key: the main process first, then each running stage."""
    ups: dict[str, str] = field(default_factory=dict)
    """`initiator_up_<n>` the new release's relative approvers need (#217), set on the move."""
    counts: dict[str, float | None] = field(default_factory=dict)
    """`tasks.count_names` of the new release (issue 218, #214), set on the move: only a
    form filling the field sends it, and the case's form may be behind it."""

    @property
    def moves(self) -> bool:
        return not self.problems


@dataclass
class _Case:
    id: UUID
    code: str
    flow: str
    release_version: int
    started_version: int
    process_instance_id: str


async def _cases(conn: AsyncConnection, below: int, codes: Iterable[str] | None) -> list[_Case]:
    sql = (
        "select id, code, flow_key as flow, release_version, started_version,"
        " process_instance_id from app.cases where release_version < :v"
    )
    params: dict[str, Any] = {"v": below}
    if codes is not None:
        sql += " and code = any(:codes)"
        params["codes"] = sorted(set(codes))
    rows = await conn.execute(text(sql + " order by created_at, code"), params)
    return [_Case(**r) for r in rows.mappings()]


async def _release(conn: AsyncConnection, version: int) -> ReleaseRow:
    cols = releases._COLUMNS
    row = (
        (
            await conn.execute(
                text(f"select {cols} from app.releases where version = :v"), {"v": version}
            )
        )
        .mappings()
        .one()
    )
    return ReleaseRow(**dict(row))


def _required_notes(
    old: Mapping[str, Any], new: Mapping[str, Any], started: int, has: set[str]
) -> list[str]:
    """The fields the new release requires of this case that the old didn't, and it has no value
    for: it is asked for them on the next form that places them."""
    out = []
    for key, f in new.items():
        if not f.get("required") or f.get("hidden") or key in has:
            continue
        if f.get("required_from_version", 0) > started:  # binds only newer cases
            continue
        if (old.get(key) or {}).get("required"):
            continue
        out.append(f"{f.get('label', key)} is now required: it is asked on its next form")
    return out


def _rule_approvers(workflow: Mapping[str, Any], flow: Any) -> dict[str, tuple[str, str]]:
    """#228: each variable a rule approver of `flow` reads, with its table's name and default
    row's group: what the approval falls back to when the variable is unset."""
    out: dict[str, tuple[str, str]] = {}
    tables = workflow.get("rules") or {}
    stack = [flow]
    while stack:
        node = stack.pop()
        if isinstance(node, list):
            stack += node
        elif isinstance(node, dict):
            stack += node.values()
            table = tables.get(node.get("rule"))
            if table and "output" in node and "is" not in node:
                rows = table.get("rows", [])
                row = next(
                    (r for r in rows if all(c.get("op", "any") == "any" for c in r["when"])), {}
                )
                group = (row.get("then") or {}).get(node["output"], "")
                out[rule_var(node["rule"], node["output"])] = (table.get("name", ""), group)
    return out


def cleanup_changes(
    old_flow: Mapping[str, Any], new_flow: Mapping[str, Any] | None
) -> dict[str, tuple[str, bool]]:
    """Issue 247: each stage whose cleanup a move changes, with its name and True when the new
    release drops the cleanup, False when it adds one. Operaton moves a finished stage's cleanup
    when the stage maps (its key is in the new release, with cleanup), and drops it otherwise;
    cleanup new in the target doesn't apply to stages finished before the move."""
    old = {s["key"]: s for s in old_flow.get("stages", []) if "use" not in s}
    new = {s["key"]: s for s in (new_flow or {}).get("stages", []) if "use" not in s}
    out: dict[str, tuple[str, bool]] = {}
    for k in dict.fromkeys([*old, *new]):
        had, has = bool(old.get(k, {}).get("cleanup")), bool(new.get(k, {}).get("cleanup"))
        if had != has:
            out[k] = ((old.get(k) or new[k]).get("name", k), had)
    return out


async def _assess(
    operaton: OperatonClient,
    plans: Plans,
    old: ReleaseRow,
    new: ReleaseRow,
    case: _Case,
    instance: Json,
    has: set[str],
    gate: asyncio.Semaphore,
    counts: dict[str, int] | None = None,
) -> Running:
    """The case as it runs now (`instance`: its main process in Operaton), and whether it can move
    from `old` to `new`."""
    flow = next((f for f in old.workflow.get("flows", []) if f.get("key") == case.flow), {})
    stage_names = {
        s["key"]: s.get("name", s["key"]) for s in tasks.flat_flow(old.workflow, flow)["stages"]
    }
    uses = {e["key"] for e in flow.get("stages", []) if "use" in e}
    out = Running(case.code, case.flow)
    main_key = old.process_keys.get(case.flow)
    # a sub-flow's process (S3-54) runs its stages one level further down
    subflows = (
        {
            f"{main_key.removesuffix('__' + case.flow)}__sub__{k}"
            for k in old.workflow.get("subflows", {})
        }
        if main_key
        else set()
    )
    async with gate:
        children = await operaton.find_instances({"superProcessInstance": case.process_instance_id})
        trees = await asyncio.gather(
            operaton.activity_instances(case.process_instance_id),
            *(operaton.activity_instances(c["id"]) for c in children),
        )
        inner: list[Json] = []
        for c in children:
            if plans.key_of.get(c.get("definitionId", "")) in subflows:
                inner += await operaton.find_instances({"superProcessInstance": c["id"]})
        trees = [
            *trees,
            *await asyncio.gather(*(operaton.activity_instances(c["id"]) for c in inner)),
        ]
        children = [*children, *inner]
    if main_key is None or main_key not in plans.target:
        out.problems.append(f"The {flow.get('name', case.flow)} flow isn't in v{new.version}")
    if instance.get("definitionId") not in plans.key_of:  # moved, and not recorded yet
        out.problems.append(
            f"It doesn't run on v{old.version} any more; look again once the running move finished"
        )
    out.instances[case.process_instance_id] = main_key or ""
    instances = [(case.process_instance_id, main_key, trees[0])]
    for child, tree in zip(children, trees[1:], strict=True):
        key = plans.key_of.get(child.get("definitionId", ""))
        if key is None:  # a stage of another release: a move that half failed (see refresh)
            out.problems.append("A stage of it runs on another release; move it from Operaton")
            continue
        out.instances[child["id"]] = key
        instances.append((child["id"], key, tree))
    for _, key, tree in instances:
        plan = await plans.of(key) if key else None
        for a in activities(tree):
            name = a.get("activityName") or a.get("activityId")
            kind = a.get("activityType")
            if kind == "callActivity" and str(a["activityId"]).removeprefix("call_") in uses:
                continue  # the use holds no stage of its own: its sub-flow's stages are listed
            if kind == "callActivity":
                out.stages.append(stage_names.get(str(a["activityId"]).removeprefix("call_"), name))
            elif kind == "userTask":
                out.open_steps.append(name)
            if plan is None:
                if key and key != main_key:
                    stage = key.rsplit("__", 1)[-1]
                    problem = f"Stage {stage_names.get(stage, stage)} isn't in v{new.version}"
                    if problem not in out.problems:
                        out.problems.append(problem)
                continue
            if a.get("activityId") not in plan.mapped:
                if kind == "parallelGateway":  # its id means nothing to the owner
                    out.problems.append(
                        "A step is waiting for its other lane; move it once that lane finishes"
                    )
                else:
                    out.problems.append(f"{name} isn't in v{new.version}")
            for why in plan.failures.get(a.get("activityId"), []):
                out.problems.append(f"{name}: {why}")
    out.notes = _required_notes(
        old.workflow.get("fields", {}), new.workflow.get("fields", {}), case.started_version, has
    )
    out.counts = dict(counts or {})
    fields = new.workflow.get("fields", {})
    each = tasks.for_each_names(new.workflow) - tasks.for_each_names(old.workflow)
    for name in sorted(each & set(out.counts)):
        key = name.removesuffix("_count")
        label = fields.get(key, {}).get("label", key)
        out.notes.append(f"A new for-each runs once per item of {label}: {out.counts[name]} now")
    # a relative approver (#217) of the new release: its group, from the initiator's levels then
    new_flow = tasks._flow(new.workflow, case.flow)
    if new_flow is not None and policy.relative_ups(new.workflow, new_flow):
        have = await operaton.variable(case.process_instance_id, "initiator_groups")
        try:
            out.ups = tasks.initiator_up(
                new.workflow, new_flow, [g for g in str(have or "").split(",") if g]
            )
        except UnprocessableContent as e:
            out.problems.append(e.detail or str(e))
    # a rule approver (#228) whose table no step of this case looked up yet: had it passed that
    # step, its approvals go to the table's default row. A rule step sets its variable in its
    # stage's own process, which hands it to the case's only when the stage ends
    if any(s.get("cleanup") for s in flow.get("stages", [])):  # issue 247
        status = str(await operaton.variable(case.process_instance_id, "case_status") or "")
        if status.startswith("closing"):  # its compensation is under way: nothing to map it to
            out.problems.append("It is closing; it ends once its cleanup is done")
    for k, (name, lost) in cleanup_changes(flow, new_flow).items():
        if await operaton.variable(case.process_instance_id, f"m_{k}") != "done":
            continue  # not finished: the new release's cleanup applies once it is
        if lost:
            out.notes.append(f"{name} is done: its cleanup won't run if the case closes")
        else:
            out.notes.append(f"{name} was done before the move: its new cleanup won't run for it")
    holders = [case.process_instance_id, *(c["id"] for c in children)]
    for name, (table, group) in _rule_approvers(new.workflow, new_flow).items():
        if all([await operaton.variable(i, name) is None for i in holders]):
            out.notes.append(
                f"No step looked up {table} for it: approvals it picks go to {group}, the "
                "default row, unless a step ahead looks it up"
            )
    return out


@dataclass
class FromRelease:
    version: int
    cases: list[Running]


@dataclass
class Impact:
    to_version: int | None
    """The active release; None before the first publish."""
    releases: list[FromRelease]
    """Each older release with running cases, oldest first."""


async def _valued(conn: AsyncConnection, case_ids: list[UUID]) -> dict[UUID, set[str]]:
    rows = await conn.execute(
        text(
            "select distinct case_id, field from app.case_values"
            " where case_id = any(:ids) and value <> 'null'::jsonb"
        ),
        {"ids": case_ids},
    )
    out: dict[UUID, set[str]] = {}
    for r in rows:
        out.setdefault(r.case_id, set()).add(r.field)
    return out


async def impact(
    ctx: ClientContext, *, from_version: int | None = None, codes: Iterable[str] | None = None
) -> Impact:
    """The running cases of older releases (or of `from_version`, or just `codes`) and what
    moving each to the active release would do."""
    async with ctx.db.connect() as conn:
        new = await releases.active_release(conn)
        if new is None:
            return Impact(None, [])
        found = await _cases(conn, new.version, codes)
    if from_version is not None:
        found = [c for c in found if c.release_version == from_version]
    # app.cases doesn't know which cases ended: one Operaton call keeps the running ones
    # ponytail: every older case's id in one body; add an ended mark to app.cases if that grows
    # past what one query takes
    running = await ctx.operaton.process_instances([c.process_instance_id for c in found])
    instances = {i["id"]: i for i in running}
    found = [c for c in found if c.process_instance_id in instances]
    async with ctx.db.connect() as conn:
        olds = {v: await _release(conn, v) for v in sorted({c.release_version for c in found})}
        valued = await _valued(conn, [c.id for c in found])
        counts = await tasks.case_counts(conn, [c.id for c in found], new.workflow)
    gate = asyncio.Semaphore(_PARALLEL)
    out = []
    for version, old in olds.items():
        plans = await Plans.between(ctx.operaton, old, new)
        mine = [c for c in found if c.release_version == version]
        assessed = await asyncio.gather(
            *(
                _assess(
                    ctx.operaton,
                    plans,
                    old,
                    new,
                    c,
                    instances[c.process_instance_id],
                    valued.get(c.id, set()),
                    gate,
                    counts.get(c.id),
                )
                for c in mine
            )
        )
        out.append(FromRelease(version, list(assessed)))
    return Impact(new.version, out)


# --- move -------------------------------------------------------------------------------------


Status = Literal["running", "done", "failed"]


@dataclass
class Batch:
    id: str
    process: str
    """The process key it migrates."""
    total: int = 0
    completed: int = 0
    failed: int = 0
    finished: bool = False


@dataclass
class Move:
    id: UUID
    from_version: int
    to_version: int
    cases: int
    status: Status
    batches: list[Batch]
    moved: int | None
    """Cases on `to_version` once it finished."""
    started_at: datetime
    finished_at: datetime | None


_MOVE_COLUMNS = (
    "id, from_version, to_version, case_ids, batches, status, moved, started_at, finished_at"
)


def _move(row: Mapping[str, Any]) -> Move:
    return Move(
        id=row["id"],
        from_version=row["from_version"],
        to_version=row["to_version"],
        cases=len(row["case_ids"]),
        status=row["status"],
        batches=[Batch(**b) for b in row["batches"]],
        moved=row["moved"],
        started_at=row["started_at"],
        finished_at=row["finished_at"],
    )


async def start(ctx: ClientContext, from_version: int, codes: list[str], by: UUID | None) -> Move:
    """Move `codes` (cases of `from_version`) to the active release: each must still move
    cleanly (409 otherwise, naming why), and no other move may be running (409)."""
    codes = sorted(set(codes))
    if not codes:
        raise Conflict("Pick at least one case to move")
    slug = ctx.client.slug
    async with ctx.db.begin() as lock:
        # one move at a time; a publish meanwhile changes the active release, which this checks
        await lock.execute(
            text("select pg_advisory_xact_lock(hashtext(:k))"), {"k": f"zm_migrate:{slug}"}
        )
        if await settle(ctx):
            raise Conflict("A move is still running; wait for it to finish")
        found = await impact(ctx, from_version=from_version, codes=codes)
        if found.to_version is None or found.to_version == from_version:
            raise Conflict(f"v{from_version} is the active release: nothing to move")
        running = {r.code: r for group in found.releases for r in group.cases}
        missing = [c for c in codes if c not in running]
        if missing:
            raise Conflict(
                f"Not running on v{from_version} any more: {', '.join(missing)}; look again"
            )
        stuck = [f"{r.code}: {'; '.join(r.problems)}" for r in running.values() if not r.moves]
        if stuck:
            raise Conflict("These cases can't move: " + " | ".join(stuck))
        async with ctx.db.connect() as conn:
            old = await _release(conn, from_version)
            new = await _release(conn, found.to_version)
        plans = await Plans.between(ctx.operaton, old, new)
        main_keys = {old.process_keys[r.flow] for r in running.values()}
        by_key: dict[str, list[str]] = {}
        for r in running.values():
            for instance, key in r.instances.items():
                by_key.setdefault(key, []).append(instance)
        for r in running.values():  # before the move: the steps it reaches resolve them
            for instance in r.instances if r.ups or r.counts else ():
                await ctx.operaton.set_variables(instance, {**r.ups, **r.counts})
        batches = []
        error: Exception | None = None
        try:
            # the stages first: a stage moved before its case finishes into the case either way
            for key in sorted(by_key, key=lambda k: (k in main_keys, k)):
                plan = await plans.of(key)
                if plan is None:  # each process of a case that moves cleanly has one
                    raise Conflict(f"v{found.to_version} has no {key} any more; look again")
                batch = await ctx.operaton.migrate_async(plan.body, sorted(by_key[key]))
                batches.append(Batch(batch["id"], key, total=batch.get("totalJobs") or 0))
        except Exception as e:  # noqa: BLE001 - re-raised below, once what started is recorded
            if not batches:
                raise
            error = e
        ids = (
            (
                await lock.execute(
                    text("select id from app.cases where code = any(:c)"), {"c": codes}
                )
            )
            .scalars()
            .all()
        )
        try:
            row = (
                (
                    await lock.execute(
                        text(
                            "insert into app.case_migrations (from_version, to_version, case_ids,"
                            " batches, started_by) values (:f, :t, :ids, cast(:b as jsonb), :by)"
                            f" returning {_MOVE_COLUMNS}"
                        ),
                        {
                            "f": from_version,
                            "t": found.to_version,
                            "ids": list(ids),
                            "b": json.dumps([b.__dict__ for b in batches]),
                            "by": by,
                        },
                    )
                )
                .mappings()
                .one()
            )
        except IntegrityError as e:  # the lock makes this unreachable short of a manual insert
            raise Conflict("A move is still running; wait for it to finish") from e
    if error is not None:  # the batches that did start are recorded: reading the move tracks them
        raise error
    return _move(row)


async def settle(ctx: ClientContext) -> bool:
    """Records the running move once Operaton finished it, as reading the moves does; True while
    it still runs. The worker calls it each pass, so the moved cases' `release_version` follows
    with the console closed."""
    async with ctx.db.connect() as conn:
        row = (
            (
                await conn.execute(
                    text(
                        f"select {_MOVE_COLUMNS} from app.case_migrations where status = 'running'"
                    )
                )
            )
            .mappings()
            .one_or_none()  # one at most: case_migrations_one_running
        )
    return row is not None and (await refresh(ctx, _move(row))).status == "running"


async def _poll(operaton: OperatonClient, batch: Batch) -> Batch:
    if batch.finished:
        return batch
    stats = await operaton.batch_statistics(batch.id)
    if stats is None:  # Operaton removes a batch once every job ran
        try:
            done = await operaton.historic_batch(batch.id)
        except NotFound:
            done = {"endTime": "gone"}
        if done.get("endTime"):
            return Batch(batch.id, batch.process, batch.total, batch.total, 0, True)
        return batch
    completed, failed = stats.get("completedJobs") or 0, stats.get("failedJobs") or 0
    remaining = stats.get("remainingJobs") or 0
    # a job out of retries stays until someone fixes it: nothing more will happen on its own
    stalled = remaining > 0 and remaining == failed
    return Batch(batch.id, batch.process, batch.total, completed, failed, stalled)


async def refresh(ctx: ClientContext, move: Move) -> Move:
    """`move` as Operaton has it now; once no batch runs, the cases it moved are recorded."""
    if move.status != "running":
        return move
    batches = list(await asyncio.gather(*(_poll(ctx.operaton, b) for b in move.batches)))
    if not all(b.finished for b in batches):
        async with ctx.db.begin() as conn:
            await conn.execute(
                text("update app.case_migrations set batches = cast(:b as jsonb) where id = :id"),
                {"id": move.id, "b": json.dumps([b.__dict__ for b in batches])},
            )
        return Move(**{**move.__dict__, "batches": batches})
    async with ctx.db.connect() as conn:
        new = await _release(conn, move.to_version)
        rows = (
            await conn.execute(
                text(
                    "select c.id, c.process_instance_id from app.cases c"
                    " join app.case_migrations m on c.id = any(m.case_ids) where m.id = :id"
                ),
                {"id": move.id},
            )
        ).all()
    targets = {d["id"] for d in await ctx.operaton.definitions_in(new.deployment_id)}
    found = await ctx.operaton.process_instances([r.process_instance_id for r in rows])
    moved_instances = {i["id"] for i in found if i.get("definitionId") in targets}
    moved = [r.id for r in rows if r.process_instance_id in moved_instances]
    status: Status = "failed" if any(b.failed for b in batches) else "done"
    async with ctx.db.begin() as conn:
        if moved:
            await conn.execute(
                text("update app.cases set release_version = :v where id = any(:ids)"),
                {"v": move.to_version, "ids": moved},
            )
        row = (
            (
                await conn.execute(
                    text(
                        "update app.case_migrations set status = :s, moved = :m,"
                        " finished_at = now(), batches = cast(:b as jsonb)"
                        " where id = :id and status = 'running'"
                        f" returning {_MOVE_COLUMNS}"
                    ),
                    {
                        "s": status,
                        "m": len(moved),
                        "b": json.dumps([b.__dict__ for b in batches]),
                        "id": move.id,
                    },
                )
            )
            .mappings()
            .one_or_none()
        )
    if row is None:  # another read finished it first
        return await _get(ctx, move.id)
    return _move(row)


async def _get(ctx: ClientContext, move_id: UUID) -> Move:
    async with ctx.db.connect() as conn:
        row = (
            (
                await conn.execute(
                    text(f"select {_MOVE_COLUMNS} from app.case_migrations where id = :id"),
                    {"id": move_id},
                )
            )
            .mappings()
            .one_or_none()
        )
    if row is None:
        raise NotFound("No such move")
    return _move(row)


async def moves(ctx: ClientContext, limit: int = 10) -> list[Move]:
    """The newest moves, newest first, a running one as Operaton has it now."""
    async with ctx.db.connect() as conn:
        rows = (
            (
                await conn.execute(
                    text(
                        f"select {_MOVE_COLUMNS} from app.case_migrations"
                        " order by started_at desc limit :n"
                    ),
                    {"n": limit},
                )
            )
            .mappings()
            .all()
        )
    return [await refresh(ctx, _move(r)) for r in rows]


# --- API: /owner/clients/{client_id}/migration ------------------------------------------------


class RunningOut(BaseModel):
    model_config = ConfigDict(use_attribute_docstrings=True)

    code: str
    flow: str
    stages: list[str]
    """The stages it is in now."""
    open_steps: list[str]
    moves: bool
    """True: it moves cleanly."""
    problems: list[str]
    """Why it can't move."""
    notes: list[str]
    """What changes for it when it moves."""


class FromReleaseOut(BaseModel):
    version: int
    cases: list[RunningOut]


class MigrationImpactOut(BaseModel):
    model_config = ConfigDict(use_attribute_docstrings=True)

    to_version: int | None
    """The active release, which cases move to; null before the first publish."""
    releases: list[FromReleaseOut]
    """Each older release with running cases, oldest first."""


class MoveIn(BaseModel):
    from_version: int = Field(ge=1)
    codes: list[Annotated[str, Field(min_length=1, max_length=100)]] = Field(
        min_length=1, max_length=500
    )


class BatchOut(BaseModel):
    id: str
    process: str
    total: int
    completed: int
    failed: int
    finished: bool


class MoveOut(BaseModel):
    model_config = ConfigDict(use_attribute_docstrings=True)

    id: UUID
    from_version: int
    to_version: int
    cases: int
    status: Status
    """`running` until every batch finished; `failed` when a batch has jobs Operaton gave up on
    (the cases it did move are recorded)."""
    batches: list[BatchOut]
    moved: int | None
    """How many cases run on `to_version` now; null while running."""
    started_at: datetime
    finished_at: datetime | None


def _impact_out(found: Impact) -> MigrationImpactOut:
    return MigrationImpactOut(
        to_version=found.to_version,
        releases=[
            FromReleaseOut(
                version=g.version,
                cases=[
                    RunningOut(
                        code=r.code,
                        flow=r.flow,
                        stages=r.stages,
                        open_steps=r.open_steps,
                        moves=r.moves,
                        problems=r.problems,
                        notes=r.notes,
                    )
                    for r in g.cases
                ],
            )
            for g in found.releases
        ],
    )


def _move_out(move: Move) -> MoveOut:
    return MoveOut(**{**move.__dict__, "batches": [BatchOut(**b.__dict__) for b in move.batches]})


routes = owner_router()
MIGRATION = "/clients/{client_id}/migration"


@routes.get(MIGRATION)
async def get_impact(
    client_id: UUID, ctx: OwnedClient, from_version: Annotated[int | None, Query(ge=1)] = None
) -> MigrationImpactOut:
    """The impact screen: each older release's running cases and whether each can move to the
    active release (nothing moves until the owner confirms with POST)."""
    return _impact_out(await impact(ctx, from_version=from_version))


@routes.post(MIGRATION, status_code=201)
async def post_move(client_id: UUID, body: MoveIn, ctx: OwnedClient, owner: OwnerCtx) -> MoveOut:
    """Move the cases to the active release (a person confirms, never the agent): 409 when one
    can't move any more or another move is running."""
    return _move_out(await start(ctx, body.from_version, body.codes, owner.owner_id))


@routes.get(MIGRATION + "/moves")
async def get_moves(
    client_id: UUID, ctx: OwnedClient, limit: Annotated[int, Query(ge=1, le=50)] = 10
) -> list[MoveOut]:
    """The newest moves, newest first; reading a running one records it once it finished."""
    return [_move_out(m) for m in await moves(ctx, limit)]


REPAIR = "/clients/{client_id}/cases/{code}/repair"


@routes.get(REPAIR + "/stages")
async def get_repair_stages(
    client_id: UUID, code: str, ctx: OwnedClient
) -> list[repair.RepairStageOut]:
    """The stages of the case's own release: what an owner can repair it at."""
    return await repair.stages(ctx, code)


@routes.get(REPAIR + "/preview")
async def get_repair_preview(
    client_id: UUID,
    code: str,
    ctx: OwnedClient,
    owner: OwnerCtx,
    action: Literal["move", "skip", "reopen"],
    stage: str,
    branches: Annotated[list[str] | None, Query()] = None,
) -> repair.RepairPreviewOut:
    """What a repair would cancel and start; changes nothing."""
    return await repair.preview(ctx, owner.owner_id, "owner", code, action, stage, branches)


@routes.post(REPAIR)
async def post_repair(
    client_id: UUID, code: str, body: repair.RepairIn, ctx: OwnedClient, owner: OwnerCtx
) -> repair.RepairOut:
    """Repair one of the client's cases as a platform owner (always allowed)."""
    return await repair.repair(ctx, owner.owner_id, "owner", code, body)


CORRECT = "/clients/{client_id}/cases/{code}/fields/{field}/correct"


@routes.get(CORRECT + "/preview")
async def get_correction_preview(
    client_id: UUID, code: str, field: str, ctx: OwnedClient, owner: OwnerCtx, value: str
) -> corrections.CorrectionPreviewOut:
    """What correcting the field to `value` (JSON) touches; changes nothing."""
    return await corrections.preview(
        ctx, owner.owner_id, "owner", code, field, corrections.parse_value(value)
    )


@routes.post(CORRECT)
async def post_correction(
    client_id: UUID,
    code: str,
    field: str,
    body: corrections.CorrectionIn,
    ctx: OwnedClient,
    owner: OwnerCtx,
) -> corrections.CorrectionOut:
    """Correct a value of one of the client's cases as a platform owner (always allowed)."""
    return await corrections.correct(ctx, owner.owner_id, "owner", code, field, body)
