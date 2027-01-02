"""Org moves (issue 332): when a release changes the org, people and their open tasks follow it.

A person's account isn't tied to a release; their membership (`app.memberships`: department key,
level number, region) is. The draft's `org.moves` (written by the agent's `renumber_levels` and
`move_department`) says where the people of a department, or of one of its levels, go: `from`
names the live release's org, `to` the draft's. Publishing a new release:

1. turns the moves into a level map `(department, n) → (department, n)` (`move_map`; a move
   without a level maps every level to the same number, which must exist there);
2. in its transaction, rewrites the memberships by the map (`plan_memberships`: two that land on
   one department keep the higher level, with its scope and region), records each change in
   `app.membership_moves` (0037), marks the moved people unsynced, and plans, per open task whose
   candidate groups name a moved level, the groups to add and to remove
   (`app.task_group_moves`); the release carries the moves and the draft's are cleared;
3. after the commit mirrors the moved people into Operaton (`users.sync_user`; `users.resync`
   retries a failure) and applies the planned group changes (`finish`), each change read before
   it is written, so publishing again or the worker's retry adds no duplicate link.

Planned once, applied by plan: a renumbering is a permutation (L1→L2, L2→L1), so mapping a task's
groups again after a retry would move it back. Tasks of cases on any release follow, so cases that
stay on an older release still reach the moved people (Operaton keeps a migrated task's candidate
groups, MigratingUserTaskInstance.java:64-85 at v2.2.2).
Steps such cases create later carry their release's names, which no publish saw (#422): each
records the definition that created it (`zm_def`), and `follow` plans them for the moves of every
newer release, from the worker's pass and once when a move of cases is recorded.
Operaton: `GET/POST /task/{id}/identity-links` and `POST /task/{id}/identity-links/delete`
(engine-rest TaskResource.java:89-101 at v2.2.2 and main, :104-116 at v2.1.5). Adding a link
inserts a row every time (TaskEntity.addIdentityLink), deleting removes every match.
"""

import json
import logging
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from contextlib import nullcontext
from dataclasses import dataclass, field, replace
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from zm_api import handovers, reassign, releases
from zm_api.context import ClientContext, owner_router
from zm_api.drafts import DRAFT, OwnedClient
from zm_api.errors import NotFound, UnprocessableContent
from zm_api.operaton import OperatonError
from zm_compiler import ORIGIN
from zm_schema.groups import REGION_SEP, group_id

_log = logging.getLogger("zm_api.org_moves")

Place = tuple[str, int]
"""(department key, level number)."""
Doc = dict[str, Any]


def _ladders(departments: Iterable[Any]) -> dict[str, set[int]]:
    """Department key → its level numbers, from an org's `departments` as stored."""
    out: dict[str, set[int]] = {}
    for d in departments or []:
        if isinstance(d, dict) and isinstance(d.get("key"), str):
            out[d["key"]] = {
                lv["n"] for lv in d.get("levels") or [] if isinstance(lv, dict) and "n" in lv
            }
    return out


def moves_of(doc: Any) -> list[Doc]:
    """A document's `org.moves` as stored, the well-formed ones only (a draft may be broken)."""
    org = doc.get("org") if isinstance(doc, dict) else None
    found = org.get("moves") if isinstance(org, dict) else None
    return [
        m
        for m in found or []
        if isinstance(m, dict)
        and isinstance(m.get("from"), dict)
        and isinstance(m.get("to"), dict)
        and isinstance(m["from"].get("department"), str)
        and isinstance(m["to"].get("department"), str)
    ]


def move_map(
    moves: Sequence[Doc],
    live: Iterable[Any],
    draft: Iterable[Any],
    held: Mapping[str, Iterable[int]] = {},  # noqa: B006 (read only)
) -> tuple[dict[Place, Place], list[str]]:
    """The level map of `moves`, and what stops it. `live`, `draft`: the two orgs' departments;
    `held`: department → the levels people hold now. A move without a level takes every level of
    its department in the live release or held by someone (older data too) to the same number,
    which the draft's department must have."""
    live_levels, draft_levels = _ladders(live), _ladders(draft)
    out: dict[Place, Place] = {}
    stops: list[str] = []
    for m in moves:
        src, dst = m["from"], m["to"]
        if src.get("level") is not None and dst.get("level") is not None:
            out[(src["department"], src["level"])] = (dst["department"], dst["level"])
            continue
        there = draft_levels.get(dst["department"], set())
        dept = src["department"]
        for n in sorted(live_levels.get(dept, set()) | set(held.get(dept, ()))):
            if n in there:
                out[(dept, n)] = (dst["department"], n)
            else:
                stops.append(
                    f"{dept} L{n} has nowhere to go: {dst['department']} has no"
                    f" level {n} (move_department with the levels says where it goes)"
                )
    return {k: v for k, v in out.items() if k != v}, stops


REFUSED = "The org moves can't be applied: "


def problems(
    moves: Sequence[Doc], live: Any, draft: Any, held: Mapping[str, Iterable[int]]
) -> list[str]:
    """What stops `moves` from the `live` release's workflow to the `draft`'s."""
    departments = [_org(w).get("departments") or [] for w in (live, draft)]
    return move_map(moves, *departments, held)[1]


def release_levels(workflow: Any) -> dict[Place, Place]:
    """The level map release `workflow`'s org moves made when it was published, read back from
    the release: a department move takes each level its target department has (publish refused
    one with a level that has nowhere to go)."""
    moves = moves_of(workflow)
    departments = _org(workflow).get("departments") or []
    there = _ladders(departments)
    held = {m["from"]["department"]: there.get(m["to"]["department"], set()) for m in moves}
    return move_map(moves, [], departments, held)[0]


def parse_group(group: str) -> tuple[str, int, str | None] | None:
    """`legal__L2` → (legal, 2, None), `legal__L2__r_west` → (legal, 2, west); else None."""
    base, sep, region = group.partition(REGION_SEP)
    dept, mark, n = base.rpartition("__L")
    if not mark or not dept or not n.isdigit() or (sep and not region):
        return None
    return dept, int(n), region or None


def map_group(group: str, levels: Mapping[Place, Place]) -> str:
    """The group a moved level's group becomes (a region group keeps its region)."""
    parsed = parse_group(group)
    if parsed is None or (parsed[0], parsed[1]) not in levels:
        return group
    dept, n = levels[(parsed[0], parsed[1])]
    return group_id(dept, n) + (f"{REGION_SEP}{parsed[2]}" if parsed[2] else "")


def plan_task(groups: Iterable[str], levels: Mapping[Place, Place]) -> tuple[list[str], list[str]]:
    """The candidate groups to add to and remove from a task holding `groups`, all at once (a
    swap of two levels a task names both of changes nothing)."""
    now = set(groups)
    after = {map_group(g, levels) for g in now}
    return sorted(after - now), sorted(now - after)


def from_groups(levels: Mapping[Place, Place], regions: Iterable[str] = ()) -> list[str]:
    """Every group a moved level has, its region groups included."""
    out = {group_id(d, n) for d, n in levels}
    out |= {f"{group_id(d, n)}{REGION_SEP}{r}" for d, n in levels for r in regions}
    return sorted(out)


@dataclass(frozen=True)
class MemberRow:
    user_id: UUID
    department: str
    level: int
    scope: str = "own"
    region: str | None = None


@dataclass(frozen=True)
class Change:
    user_id: UUID
    from_department: str
    from_level: int
    to_department: str
    to_level: int


def plan_memberships(
    rows: Iterable[MemberRow], levels: Mapping[Place, Place]
) -> tuple[dict[UUID, list[MemberRow]], list[Change]]:
    """Each person a move touches → all their memberships after it, and every membership that
    ends somewhere else. One per department: two that land on one keep the higher level (and its
    scope and region; on a tie the one that didn't move)."""
    by_user: dict[UUID, list[MemberRow]] = defaultdict(list)
    for r in rows:
        by_user[r.user_id].append(r)
    out: dict[UUID, list[MemberRow]] = {}
    changes: list[Change] = []
    for user, held in by_user.items():
        if not any((r.department, r.level) in levels for r in held):
            continue
        kept: dict[str, tuple[MemberRow, bool]] = {}
        for r in held:
            dept, n = levels.get((r.department, r.level), (r.department, r.level))
            moved = (dept, n) != (r.department, r.level)
            new = MemberRow(user, dept, n, r.scope, r.region)
            have = kept.get(dept)
            if have is None or (n, not moved) > (have[0].level, not have[1]):
                kept[dept] = (new, moved)
        after = sorted((row for row, _ in kept.values()), key=lambda r: r.department)
        out[user] = after
        final = {r.department: r.level for r in after}
        for r in held:
            dept, _ = levels.get((r.department, r.level), (r.department, r.level))
            if (dept, final[dept]) != (r.department, r.level):
                changes.append(Change(user, r.department, r.level, dept, final[dept]))
    return out, changes


async def held_levels(conn: AsyncConnection) -> dict[str, set[int]]:
    rows = await conn.execute(text("select distinct department, level from app.memberships"))
    out: dict[str, set[int]] = defaultdict(set)
    for dept, n in rows:
        out[dept].add(n)
    return dict(out)


def _org(workflow: Any) -> Doc:
    org = workflow.get("org") if isinstance(workflow, dict) else None
    return org if isinstance(org, dict) else {}


def _regions(*workflows: Any) -> list[str]:
    return sorted(
        {r["key"] for w in workflows for r in _org(w).get("regions") or [] if isinstance(r, dict)}
    )


@dataclass
class Applied:
    people: list[UUID] = field(default_factory=list)
    """Everyone whose memberships this publish moved."""
    tasks: int = 0
    """Open tasks whose candidate groups it planned to change."""


async def apply(
    ctx: ClientContext,
    conn: AsyncConnection,
    version: int,
    workflow: Doc,
    live: Doc | None,
) -> Applied:
    """In publish's transaction, once release `version` (`workflow`, as published) is written:
    move the memberships its moves name, record them, and plan their open tasks' group changes.
    A move problem (a level with nowhere to go) is a 422 and nothing is written."""
    moves = moves_of(workflow)
    if not moves or live is None:  # before v1 nobody holds a level of a live release
        return Applied()
    levels, stops = move_map(
        moves,
        _org(live).get("departments") or [],
        _org(workflow).get("departments") or [],
        await held_levels(conn),
    )
    if stops:
        raise UnprocessableContent(REFUSED + "; ".join(stops))
    if not levels:
        return Applied()
    depts = sorted({d for d, _ in levels})
    # the people a move touches, locked in one order before their memberships are read (People
    # edits lock the person's row first too): a People edit that commits meanwhile is waited
    # for and read, never overwritten by an older copy
    await conn.execute(
        text(
            "select id from app.users where id in"
            " (select user_id from app.memberships where department = any(:d))"
            " order by id for update"
        ),
        {"d": depts},
    )
    found = await conn.execute(
        text(
            "select user_id, department, level, scope, region from app.memberships"
            " where user_id in (select user_id from app.memberships where department = any(:d))"
            " order by user_id, department"
        ),
        {"d": depts},
    )
    rows = [MemberRow(*r) for r in found]
    rewrites, changes = plan_memberships(rows, levels)
    for user, after in rewrites.items():
        await conn.execute(text("delete from app.memberships where user_id = :u"), {"u": user})
        for r in after:
            await conn.execute(
                text(
                    "insert into app.memberships (user_id, department, level, scope, region)"
                    " values (:u, :d, :l, :s, :r)"
                ),
                {"u": user, "d": r.department, "l": r.level, "s": r.scope, "r": r.region},
            )
    for c in changes:
        await conn.execute(
            text(
                "insert into app.membership_moves (release_version, user_id, from_department,"
                " from_level, to_department, to_level) values (:v, :u, :fd, :fl, :td, :tl)"
                " on conflict (release_version, user_id, from_department) do nothing"
            ),
            {
                "v": version,
                "u": c.user_id,
                "fd": c.from_department,
                "fl": c.from_level,
                "td": c.to_department,
                "tl": c.to_level,
            },
        )
    moved = sorted({c.user_id for c in changes})
    if moved:  # mirrored after the commit; the reconciler's resync finishes a failure
        await conn.execute(
            text(
                "update app.users set unsynced_since = coalesce(unsynced_since, now())"
                " where id = any(:ids)"
            ),
            {"ids": moved},
        )
    planned = await _plan_tasks(ctx, conn, version, levels, _regions(live, workflow))
    return Applied(moved, planned)


async def open_tasks(ctx: ClientContext, groups: Sequence[str]) -> list[Doc]:
    """Every open task, assigned or not, whose candidate groups include one of `groups`."""
    if not groups:
        return []
    query = {"candidateGroups": list(groups), "includeAssignedTasks": True}
    return await ctx.operaton.all_tasks(query)


def _candidates(links: Iterable[Doc]) -> set[str]:
    return {x["groupId"] for x in links if x.get("groupId") and x.get("type") == "candidate"}


NOTED = "given:"
"""Before a group of a plan that is noted on a step given to several people (issue 712,
`handovers.GIVEN`), not offered it now."""


def after_plan(
    live: set[str], noted: set[str] | None, add: Iterable[str], remove: Iterable[str]
) -> tuple[set[str], set[str] | None]:
    """A task's candidate groups, and those noted to have had it before it was given to several
    people (None: it wasn't), once the plan is applied: again, it changes nothing."""
    a, r = ({g for g in x if not g.startswith(NOTED)} for x in (add, remove))
    na, nr = ({g.removeprefix(NOTED) for g in x if g.startswith(NOTED)} for x in (add, remove))
    if noted is None:  # opened to its groups again since it was planned
        return (live - r - nr) | a | na, None
    if not (na or nr) and noted & r:  # given to several since it was planned
        na, nr = a, r
    if live & r or not r:
        live = (live - r) | a
    return live, (noted - nr) | na


Plan = tuple[int, dict[Place, Place]]
"""A release's version and the level map of its org moves."""


_MOVE_RELEASES = (
    "select version, workflow -> 'org' from app.releases where version <= :v"
    " and jsonb_typeof(workflow #> '{org,moves}') = 'array'"
    " and jsonb_array_length(workflow #> '{org,moves}') > 0 order by version"
)


async def _move_releases(conn: AsyncConnection, upto: int = 2**31 - 1) -> list[Plan]:
    """The releases up to `upto` that carry org moves, oldest first, with their level maps."""
    rows = await conn.execute(text(_MOVE_RELEASES), {"v": upto})
    found = [(v, release_levels({"org": org})) for v, org in rows]
    return [(v, levels) for v, levels in found if levels]


def since(plans: Sequence[Plan], version: int) -> dict[Place, Place]:
    """Where the org moves of the releases after `version` took each level, one after the other."""
    later = [levels for v, levels in plans if v > version]
    out = {place: place for levels in later for place in levels}
    for levels in later:
        out = {place: levels.get(now, now) for place, now in out.items()}
    return out


async def _origins(ctx: ClientContext, tasks: Sequence[Doc]) -> dict[str, int | None]:
    """Each task's release: the one whose org named its candidate groups. That is the release of
    the definition that created it (`ORIGIN`, which a migration keeps) or, for a task created
    before #422, of its definition now: the same unless its case moved since. None: no release
    holds the definition (a standalone task, a rehearsal's)."""
    ids = [t["id"] for t in tasks]
    marks: dict[str, str] = {}
    for i in range(0, len(ids), 100):
        body = {"variableName": ORIGIN, "taskIdIn": ids[i : i + 100]}
        for var in await ctx.operaton.variable_instances(body):
            if var.get("taskId") and isinstance(var.get("value"), str):
                marks[var["taskId"]] = var["value"]
    versions: dict[str, int | None] = {}
    out: dict[str, int | None] = {}
    for t in tasks:
        definition = marks.get(t["id"]) or t.get("processDefinitionId")
        if definition and definition not in versions:
            try:
                versions[definition] = (await releases.release_for_task(ctx, definition)).version
            except NotFound:
                versions[definition] = None
        out[t["id"]] = versions.get(definition) if definition else None
    return out


async def _plan(
    ctx: ClientContext,
    conn: AsyncConnection,
    tasks: Sequence[Doc],
    plans: Sequence[Plan],
    unknown: int | None,
    failed: Counter[str] | None = None,
) -> int:
    """Plan for each task the moves of every release in `plans` newer than its origin that it
    has no plan for yet, from its groups as the earlier ones leave them: moves compose in release
    order (a task v1 named follows v2's merge, then v3's renumbering), and a renumbering applies
    once. A task whose origin isn't known counts as named by release `unknown` (publish: the live
    one), or is left alone (None). A plan that changes nothing is recorded done, so the task is
    not read again for it. An engine error reading a task's groups raises, or with `failed` is
    counted there (`task_follow_failed`) and leaves the task to the next run. Counts the tasks
    given a change."""
    if not tasks or not plans:
        return 0
    origins = await _origins(handovers.reading(ctx, conn), tasks)
    ids = sorted(origins)
    found = await conn.execute(
        text(
            "select release_version, task_id, add_groups, remove_groups, done_at is not null"
            " from app.task_group_moves where task_id = any(:ids) order by release_version"
        ),
        {"ids": ids},
    )
    rows: dict[str, dict[int, tuple[Sequence[str], Sequence[str], bool]]] = defaultdict(dict)
    for version, task_id, add, remove, done in found:
        rows[task_id][version] = (add, remove, done)
    planned = 0
    for task_id in ids:
        origin = origins[task_id] if origins[task_id] is not None else unknown
        due = [(v, levels) for v, levels in plans if origin is not None and v > origin]
        mine = rows.get(task_id, {})
        if all(v in mine for v, _ in due):
            continue
        try:
            links = await ctx.operaton.identity_links(task_id)
            given = await _first(ctx, task_id, links)
        except NotFound:
            continue  # done or deleted since: nothing to move
        except (OperatonError, OSError):
            if failed is None:
                raise
            _log.exception("reading task %s failed", task_id, extra={"client": ctx.client.slug})
            failed["task_follow_failed"] += 1
            continue
        first = due[0][0]
        # an earlier plan not applied yet (its engine call failed) comes first, as `finish` runs it
        live, noted = _candidates(links), given.links["groupId"] if given else None
        for v, (add, remove, done) in sorted(mine.items()):
            if v < first and not done:
                live, noted = after_plan(live, noted, add, remove)
        changed = False
        for version, levels in due:
            if version in mine:
                add, remove, done = mine[version]
                if not done:
                    live, noted = after_plan(live, noted, add, remove)
                continue
            add, remove = plan_task(live, levels)
            for plan, more in zip((add, remove), plan_task(noted or (), levels), strict=True):
                plan += [f"{NOTED}{g}" for g in more]
            await conn.execute(
                text(
                    "insert into app.task_group_moves (release_version, task_id, add_groups,"
                    " remove_groups, done_at) values (:v, :t, :a, :r, case when :d then now() end)"
                    " on conflict do nothing"
                ),
                {"v": version, "t": task_id, "a": add, "r": remove, "d": not add and not remove},
            )
            live, noted = after_plan(live, noted, add, remove)
            changed = changed or bool(add or remove)
        planned += changed
    return planned


async def _plan_tasks(
    ctx: ClientContext,
    conn: AsyncConnection,
    version: int,
    levels: Mapping[Place, Place],
    regions: Sequence[str],
) -> int:
    """At publish: plan the open tasks that name a level release `version` moves, or that an
    earlier release's unfinished plan still has to move (`finish` applies them in release order),
    with every release's moves still due for each (`_plan`): a task v2 still has to move from
    Audit to Compliance follows v3's Compliance → Legal too. A task named by an older release
    than its plans say gets the releases between first; `follow` plans the ones no level of this
    release names yet."""
    found = await conn.execute(
        text(
            "select distinct task_id from app.task_group_moves"
            " where done_at is null and release_version < :v"
        ),
        {"v": version},
    )
    tasks = {t["id"]: t for t in await open_tasks(ctx, from_groups(levels, regions))}
    for task_id in found.scalars():
        tasks.setdefault(task_id, {"id": task_id})
    plans = [*await _move_releases(conn, version - 1), (version, dict(levels))]
    return await _plan(ctx, conn, list(tasks.values()), plans, unknown=version - 1)


_OLDER_RUNNING = (
    "select exists (select 1 from app.cases c join operaton.act_ru_execution e"
    " on e.id_ = c.process_instance_id where c.release_version < :v)"
)
"""A case Operaton still runs that is recorded on a release older than `v`."""


async def follow(ctx: ClientContext, codes: Sequence[str] | None = None) -> Counter[str]:
    """#422: plan the group changes of the open tasks of cases `codes` (default: every case)
    created under an older release's names than a release's org moves: a case still on an older
    release, or moved from one since, creates its later tasks from that release's BPMN, which no
    publish saw. `finish` then applies the plans.

    The worker runs it for every case each pass, before `finish`: that reads the engine only once
    a release carries moves and a running case is on a release older than the newest of them
    (`_OLDER_RUNNING`, one SQL check), and leaves the pass's work to the next while a publish
    runs (its lock). `migration.refresh` runs it once for the cases of a move it has just
    recorded (`codes`): those are on the newest release now, so the pass no longer looks at them,
    yet a task created under the old release before the move still carries its names. That run
    waits for a running publish, at most `_FOLLOW_WAIT`. Counts `tasks_followed` and
    `task_follow_failed`, and logs them in one line."""
    counts: Counter[str] = Counter()
    async with ctx.db.begin() as conn:
        plans = await _move_releases(conn)
        if not plans:
            return counts
        if codes is None:
            older = await conn.scalar(text(_OLDER_RUNNING), {"v": plans[-1][0]})
            if not older:
                return counts
            free = await conn.scalar(
                text("select pg_try_advisory_xact_lock(hashtext(:k))"),
                {"k": f"zm_publish:{ctx.client.slug}"},
            )
            if not free:
                return counts
            tasks = await ctx.operaton.all_tasks({})
        else:
            if not codes:
                return counts
            await conn.execute(text(f"set local lock_timeout = '{_FOLLOW_WAIT}'"))
            await conn.execute(
                text("select pg_advisory_xact_lock(hashtext(:k))"),
                {"k": f"zm_publish:{ctx.client.slug}"},
            )
            query = {"processInstanceBusinessKeyIn": list(codes)}
            tasks = await ctx.operaton.all_tasks(query)
        counts["tasks_followed"] += await _plan(ctx, conn, tasks, plans, None, counts)
    found = {
        "tasks": len(tasks),
        "planned": counts["tasks_followed"],
        "failed": counts["task_follow_failed"],
    }
    # the message carries the counts: the worker's JSON lines keep only `client` of the extras
    _log.info("followed org moves %s", json.dumps(found), extra={"client": ctx.client.slug})
    return counts


_FOLLOW_WAIT = "30s"
"""How long `follow` for a just-moved set of cases waits for a running publish."""


FINISH_LOCK = "zm_task_group_moves"
"""One `finish` at a time per client (a publish and the reconciler): Operaton inserts a link on
every add, so two runs that both read a group as missing would add it twice."""


async def finish(ctx: ClientContext) -> Counter[str]:
    """Apply every planned group change not yet done, in release order, each read before it's
    written: run again (a retried publish, the reconciler) it adds and removes nothing twice. Runs
    one at a time per client (`FINISH_LOCK`); a run that finds another going leaves the work to it.
    A task gone since is done; an engine error leaves it, and the task's later plans, for the next
    run. Counts `tasks_moved` and `task_move_failed`."""
    counts: Counter[str] = Counter()
    async with ctx.db.connect() as held:
        got = await reassign._try_lock(held, FINISH_LOCK)
        await held.commit()  # the lock outlives the transaction that took it
        if got:
            try:  # each step moved is recorded on its own, on this one connection (#749)
                await _finish(handovers.on(ctx, held), counts)
            finally:
                await held.rollback()
                await reassign._unlock(held, FINISH_LOCK)
                await held.commit()
    return counts


async def _finish(ctx: ClientContext, counts: Counter[str]) -> None:
    async with ctx.db.connect() as conn:
        rows = (
            await conn.execute(
                text(
                    "select m.release_version, m.task_id, m.add_groups, m.remove_groups, c.id"
                    " from app.task_group_moves m"
                    " left join operaton.act_ru_task t on t.id_ = m.task_id"
                    " left join operaton.act_ru_execution e on e.id_ = t.proc_inst_id_"
                    " left join app.cases c on c.process_instance_id = e.root_proc_inst_id_"
                    " where m.done_at is null order by m.release_version, m.task_id"
                )
            )
        ).all()
    stuck: set[str] = set()  # a task whose earlier plan failed waits with its later ones
    for version, task_id, add, remove, case_id in rows:
        if task_id in stuck:
            continue
        try:
            # not while someone gives the step to others, or opens it to its group (issue 712)
            async with reassign.moving(ctx, case_id) if case_id else nullcontext():
                await move_task(ctx, task_id, add, remove)
        except NotFound:
            pass  # completed or deleted meanwhile: nothing to move
        except (OperatonError, OSError, reassign.Busy):
            _log.exception("moving task %s failed", task_id, extra={"client": ctx.client.slug})
            counts["task_move_failed"] += 1
            stuck.add(task_id)
            continue
        async with ctx.db.begin() as conn:
            await conn.execute(
                text(
                    "update app.task_group_moves set done_at = now()"
                    " where release_version = :v and task_id = :t"
                ),
                {"v": version, "t": task_id},
            )
        counts["tasks_moved"] += 1


async def move_task(
    ctx: ClientContext, task_id: str, add: Sequence[str], remove: Sequence[str]
) -> None:
    """Add, then remove, a task's candidate groups: the moved people can always reach it. Of a step
    given to several people (issue 712), those noted to have had it before change apart: the people
    keep it until a supervisor opens it to its group."""
    links = await ctx.operaton.identity_links(task_id)
    have, first = _candidates(links), await _first(ctx, task_id, links)
    noted = first.links["groupId"] if first else None
    want, then = after_plan(have, noted, add, remove)
    if first is not None and then is not None and then != noted:
        moved = replace(first, links={**first.links, "groupId": then})
        await handovers.note_first(ctx, task_id, moved)
    for group in sorted(want - have):
        await ctx.operaton.add_candidate_group(task_id, group)
    for group in sorted(have - want):
        await ctx.operaton.delete_candidate_group(task_id, group)


async def _first(ctx: ClientContext, task_id: str, links: Iterable[Doc]) -> handovers.First | None:
    """`handovers.first_of`, asked only of a step offered to people by name."""
    if not any(x.get("userId") for x in links):
        return None
    return await handovers.first_of(ctx, task_id)


async def unplaced(conn: AsyncConnection, workflow: Any) -> list[str]:
    """The names of people (not deactivated) holding a department or level `workflow`'s org
    lacks: People shows them with "Needs a department"."""
    ladders = _ladders(_org(workflow).get("departments") or [])
    rows = await conn.execute(
        text(
            "select u.name, m.department, m.level from app.users u"
            " join app.memberships m on m.user_id = u.id"
            " where u.status <> 'deactivated' and not u.is_system order by u.name"
        )
    )
    return list(dict.fromkeys(name for name, d, n in rows if n not in ladders.get(d, set())))


def unplaced_warning(names: Sequence[str], version: int) -> str:
    shown = ", ".join(names[:10]) + (f" and {len(names) - 10} more" if len(names) > 10 else "")
    who = "1 person is" if len(names) == 1 else f"{len(names)} people are"
    return (
        f"{who} in a department or level v{version} doesn't have ({shown}): they keep their"
        " older groups; give them a department on People"
    )


async def history(conn: AsyncConnection) -> dict[UUID, int]:
    """Each person → the latest release that moved them ("Moved by release vN")."""
    rows = await conn.execute(
        text("select user_id, max(release_version) from app.membership_moves group by user_id")
    )
    return {u: v for u, v in rows}


def clear_patch(draft: Any) -> tuple[list[Doc], list[Doc]] | None:
    """The draft change that empties `org.moves` once a release carries them, and its inverse
    (none: a release's moves are done, undoing the clear would move the people again)."""
    if not moves_of(draft):
        return None
    return [{"op": "replace", "path": "/org/moves", "value": []}], []


# --- API: GET /owner/clients/{client_id}/draft/moves ---------------------------------------------


class OrgPlaceOut(BaseModel):
    department: str
    level: int
    name: str
    """`<department name> L<n>`, as the owner reads it."""


class OrgMoveOut(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    from_: OrgPlaceOut = Field(alias="from")
    to: OrgPlaceOut
    people: int
    """People who hold the level now."""
    tasks: int
    """Open tasks waiting on its group."""


class OrgMovesOut(BaseModel):
    model_config = ConfigDict(use_attribute_docstrings=True)

    moves: list[OrgMoveOut]
    """One per level that moves, in the live release's order."""
    problems: list[str]
    """What stops the publish (a level with nowhere to go)."""


def _names(*workflows: Any) -> dict[str, str]:
    out: dict[str, str] = {}
    for w in workflows:
        for d in _org(w).get("departments") or []:
            if isinstance(d, dict) and isinstance(d.get("key"), str):
                out.setdefault(d["key"], str(d.get("name") or d["key"]))
    return out


async def preview(ctx: ClientContext) -> OrgMovesOut:
    """The draft's moves as the owner confirms them before Publish: per level that moves, the
    people at it now and the open tasks waiting on its groups."""
    async with ctx.db.connect() as conn:
        draft = await releases.get_draft(conn)
        if draft is None:
            raise NotFound("This client has no draft yet")
        live = await releases.active_release(conn)
        moves = moves_of(draft)
        if not moves or live is None:
            return OrgMovesOut(moves=[], problems=[])
        levels, stops = move_map(
            moves,
            _org(live.workflow).get("departments") or [],
            _org(draft).get("departments") or [],
            await held_levels(conn),
        )
        people = Counter(
            (d, n)
            for d, n in await conn.execute(
                text(
                    "select m.department, m.level from app.memberships m"
                    " join app.users u on u.id = m.user_id"
                    " where u.status <> 'deactivated' and not u.is_system"
                )
            )
        )
    regions = _regions(live.workflow, draft)
    names = _names(draft, live.workflow)
    order = list(_ladders(_org(live.workflow).get("departments") or []))

    def place(p: Place) -> OrgPlaceOut:
        return OrgPlaceOut(department=p[0], level=p[1], name=f"{names.get(p[0], p[0])} L{p[1]}")

    listed = sorted(
        levels, key=lambda p: (order.index(p[0]) if p[0] in order else len(order), p[0], p[1])
    )
    out = []
    for p in listed:
        tasks = await open_tasks(ctx, from_groups({p: levels[p]}, regions))
        out.append(
            OrgMoveOut(from_=place(p), to=place(levels[p]), people=people[p], tasks=len(tasks))
        )
    return OrgMovesOut(moves=out, problems=stops)


routes = owner_router()


@routes.get(DRAFT + "/moves")
async def draft_moves(client_id: UUID, ctx: OwnedClient) -> OrgMovesOut:
    """Who and what the draft's org moves take where when it is published (issue 332)."""
    return await preview(ctx)
