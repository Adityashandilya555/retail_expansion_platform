"""Case status and notifications (#231), the API side.

A case's business status (`app.cases.status_*`) is set here when a decision commits and by the
worker for a stage's start and end (`zm_worker.notify`); each counts from when it happened
(`set_case_status`), so a late worker read never overwrites a newer set here.

Everything worth telling someone goes through `app.events`, an outbox unique by `dedupe`: the
commit emits `approved`, `rejected`, `sent_back` and `status_changed:<key>` inside its own
transaction (once, however often the reconciler repeats it); comments emit `mentioned`, a reassign
or an away cover `task_assigned`. A step that changes hands emits one of `STEP_MOVED` and a
question to a colleague `HELP` (issue 500), whatever the flow's rules: those decide only who is
told. The worker turns events into `app.notifications` rows (the bell
and the mail), by the release's `Flow.notify` rules. This module also serves the bell.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import ARRAY, BIGINT, JSONB
from sqlalchemy.ext.asyncio import AsyncConnection

from zm_api import approvals, tasks
from zm_api.context import ClientContext
from zm_compiler.compile import ENDINGS, route_end
from zm_schema import approvals as policy

STEP_MOVED = ("step_taken", "step_released", "step_reassigned")
"""A step changed hands (issue 500): `payload.user` lost it (null: nobody held it), `payload.to` has
it now."""
STEP_REOPENED = "step_reopened"
"""A repair reopened what a step's stage started on (issue 550): `payload.of` names it, `how` is
what became of the stage (`rework.How`), `reason` why; `user` held the step (null: nobody)."""
HELP = ("help_asked", "help_answered")
"""A colleague was asked, or answered (issue 500): `payload.user` is the one to tell."""

BELL = 50
"""How many notifications the bell lists."""


@dataclass(frozen=True)
class Effects:
    """What a committed decision changes: the status it sets (a key of the flow's `statuses`) and
    the events it emits (`approved`, `rejected`, `sent_back`)."""

    status: str | None = None
    kinds: list[str] = field(default_factory=list)


def status_label(workflow: Mapping[str, Any], flow_key: str, key: str) -> str | None:
    flow = next((f for f in workflow.get("flows", []) if f["key"] == flow_key), None)
    found = next((s for s in (flow or {}).get("statuses", []) if s["key"] == key), None)
    return None if found is None else found["label"]


def outranked_by(workflow: Mapping[str, Any], flow_key: str, key: str) -> list[str] | None:
    """The statuses `key` doesn't replace as a case's main one: those of a higher rank, further down
    the flow's `statuses` (issue 465); None when the last one set shows, whatever its rank."""
    flow = tasks._flow(workflow, flow_key) or {}
    if flow.get("status_from") == "last_change":
        return None
    order = [s["key"] for s in flow.get("statuses", [])]
    return order[order.index(key) + 1 :] if key in order else []


def department_of(workflow: Mapping[str, Any], flow_key: str, task_def_key: str) -> str | None:
    """Whose work a task's status is about (issue 465): the department doing the task, whoever
    approves it; for one a role or a person does, its stage's."""
    task = _task(workflow, flow_key, task_def_key.partition("__appr_")[0])
    stage = tasks.stage_of(workflow, task_def_key) or {}
    own = ((task or {}).get("performer") or {}).get("department")
    return own or stage.get("department")


def _task(workflow: Mapping[str, Any], flow_key: str, task_id: str) -> dict[str, Any] | None:
    flow = tasks._flow(workflow, flow_key)
    if flow is None:
        return None
    return next((t for t in tasks._flow_tasks(flow) if t["id"] == task_id), None)


def effects(
    workflow: Mapping[str, Any],
    flow_key: str,
    task_def_key: str,
    outcome: str | None,
    ends: bool = True,
    route: Mapping[str, Any] | None = None,
) -> Effects:
    """The status and events of a decision on `task_def_key` (a task, or one of an approval's
    steps) with `outcome`. An outcome's `sets_status` wins over its task's; an approval sets
    `approved` only on the last step of its chain, `rejected` and `sent_back` on any. Issue 218:
    an approve that doesn't end its N-of-M step (`ends` False) sets nothing, nor does one item's
    approval inside a for-each: it doesn't approve the case. `route`: the task's route that then
    ended the case (`route_that_ended`); its `sets_status` wins, and it is a rejection as a
    button's is."""
    step = approvals.step_of(workflow, task_def_key)
    if step is not None:
        sets = step.approval.get("sets_status") or {}
        if outcome == "approve":
            if (
                task_def_key != step.ids[-1]
                or not ends
                or tasks.for_each_field(workflow, task_def_key) is not None
            ):
                return Effects()
            return Effects(sets.get("approved"), ["approved"])
        if outcome == "reject":
            return Effects(sets.get("rejected"), ["rejected"])
        if approvals.status_of(outcome) == "sent_back":
            return Effects(sets.get("sent_back"), ["sent_back"])
        return Effects()
    task = _task(workflow, flow_key, task_def_key)
    if task is None:
        return Effects()
    chosen = next((o for o in task.get("outcomes") or [] if o["id"] == outcome), None)
    sets = (x.get("sets_status") for x in (route, chosen, task) if x)
    closes = route is not None or (chosen is not None and chosen.get("to") in ENDINGS)
    return Effects(next(filter(None, sets), None), ["rejected"] if closes else [])


async def route_that_ended(
    ctx: ClientContext,
    workflow: Mapping[str, Any],
    flow_key: str,
    task_key: str,
    *,
    task_id: str | None = None,
    instance: str | None = None,
) -> dict[str, Any] | None:
    """The route of the step that ended the case (issue 495), as the engine took it in the stage's
    process: `instance`, or the one of `task_id`. None, and nothing read, for a step with no such
    route.
    shortcut: in a for-each, another item's submission saved only after the case ended counts as
    ended by it too; compare the times if a second notice ever matters."""
    routes = (_task(workflow, flow_key, task_key) or {}).get("route") or []
    ways = {route_end(task_key, i): r for i, r in enumerate(routes) if r["to"] in ENDINGS}
    if ways and task_id is not None:
        found = await ctx.operaton.history_task(task_id)
        instance = found[0]["processInstanceId"] if found else None
    if not ways or instance is None:
        return None
    passed = await ctx.operaton.history_activities(instance, "intermediateNoneThrowEvent")
    return next((ways[a["activityId"]] for a in passed if a["activityId"] in ways), None)


async def emit(
    conn: AsyncConnection,
    kind: str,
    case_id: UUID,
    dedupe: str,
    *,
    task_id: str | None = None,
    task_key: str | None = None,
    stage: str | None = None,
    actor: UUID | None = None,
    payload: Mapping[str, Any] | None = None,
    at: datetime | None = None,
) -> bool:
    """One event in the outbox; False when `dedupe` is already there (nothing changed)."""
    new = (
        await conn.execute(
            text(
                "insert into app.events (kind, case_id, task_id, task_key, stage, actor, payload,"
                " dedupe, at) values (:kind, :case, :tid, :tkey, :stage, :actor, :payload,"
                " :dedupe, coalesce(:at, now())) on conflict (dedupe) do nothing returning id"
            ).bindparams(bindparam("payload", type_=JSONB)),
            {
                "kind": kind,
                "case": case_id,
                "tid": task_id,
                "tkey": task_key,
                "stage": stage,
                "actor": actor,
                "payload": dict(payload or {}),
                "dedupe": dedupe,
                "at": at,
            },
        )
    ).scalar_one_or_none()
    return new is not None


def in_main_history(
    key: str,
    at: datetime,
    over: Sequence[str] | None,
    given: Sequence[tuple[int, str, datetime]],
    repairs: Sequence[datetime],
) -> tuple[list[int], bool] | None:
    """Where a status set `at` belongs among a case's main ones, whenever it is read (issue 465).
    `given`: those so far (id, key, at), oldest first; `over`: `outranked_by`; `repairs`: when the
    case was moved or reopened, each of which starts the ranking afresh. None: a higher rank stood
    then. Else the ids of the later ones it outranks, and whether it is the last one now."""
    since = max((r for r in repairs if r <= at), default=None)
    until = min((r for r in repairs if r > at), default=None)
    stood = [k for _, k, t in given if t <= at and (since is None or t >= since)]
    if stood and stood[-1] in (over or ()):
        return None
    later = [(i, k, t) for i, k, t in given if t > at]
    beaten = [
        i
        for i, k, t in later
        if over is not None and k not in (key, *over) and (until is None or t < until)
    ]
    return beaten, len(beaten) == len(later)


async def set_case_status(
    conn: AsyncConnection,
    case_id: UUID,
    workflow: Mapping[str, Any],
    flow_key: str,
    key: str,
    label: str,
    at: datetime,
    department: str | None,
) -> bool:
    """`department`'s work gave the case the status `label` at `at`, however late it is read:
    whether what the case shows changed, which with `per_department` is that department's own
    status. Its main statuses are kept as if each had been read in time (`in_main_history`); a
    department's own is always its last (issue 465)."""
    values = {"k": key, "l": label, "at": at, "c": case_id}
    row = text(
        "insert into app.case_statuses (case_id, department, key, label, at)"
        " values (:c, :d, :k, :l, :at)"
    )
    # one at a time per case; not `for update`, which a parallel step's new rows would block
    await conn.execute(
        text("select 1 from app.cases where id = :c for no key update"), {"c": case_id}
    )
    given = await conn.execute(
        text(
            "select id, key, at from app.case_statuses where case_id = :c and department is null"
            " order by at, id"
        ),
        {"c": case_id},
    )
    repairs = await conn.execute(
        text("select at from app.case_repairs where case_id = :c and action <> 'skip'"),
        {"c": case_id},
    )
    placed = in_main_history(
        key,
        at,
        outranked_by(workflow, flow_key, key),
        [(r.id, r.key, r.at) for r in given],
        [r.at for r in repairs],
    )
    beaten, shows = placed or ([], False)
    if beaten:
        await conn.execute(
            text("delete from app.case_statuses where id = any(:ids)"), {"ids": beaten}
        )
    if placed is not None:
        await conn.execute(row, values | {"d": None})
    if shows:
        await conn.execute(
            text(
                "update app.cases set status_key = :k, status_label = :l, status_at = :at"
                " where id = :c"
            ),
            values,
        )
    if department is None:
        return shows
    flow = tasks._flow(workflow, flow_key) or {}
    if flow.get("status_from") == "per_department":
        # its last one, ordered as `cases.department_statuses` reads it
        found = await conn.execute(
            text(
                "select key, at from app.case_statuses where case_id = :c and department = :d"
                " order by at desc, id desc limit 1"
            ),
            {"c": case_id, "d": department},
        )
        last = found.one_or_none()
        shows = last is None or (last.at <= at and last.key != key)
    await conn.execute(row, values | {"d": department})
    return shows


async def record_commit(
    conn: AsyncConnection,
    *,
    case_id: UUID,
    flow_key: str,
    workflow: Mapping[str, Any],
    submission_id: UUID,
    task_id: str,
    task_def_key: str,
    outcome: str | None,
    actor: UUID,
    at: datetime | None = None,
    route: Mapping[str, Any] | None = None,
) -> None:
    """A committed decision's status and events, in the commit's transaction."""
    at = at or datetime.now(UTC)
    step = approvals.step_of(workflow, task_def_key)
    ends = True
    if step is not None and outcome == "approve" and task_def_key == step.ids[-1]:
        link = step.approval["chain"][-1]
        if policy.mode(link) != "one":
            seen = await tasks.decisions_in(conn, case_id)
            ends = approvals.ends_step(step, task_def_key, seen, submission_id)
    found = effects(workflow, flow_key, task_def_key, outcome, ends, route)
    stage = tasks.stage_of(workflow, task_def_key)
    where: dict[str, Any] = {
        "task_id": task_id,
        "task_key": task_def_key,
        "stage": stage["key"] if stage else None,
        # a route's rule decided, not the sender, so they are told too (nobody is of their own act)
        "actor": actor if route is None else None,
        "payload": {"outcome": outcome},
        "at": at,
    }
    kinds = list(found.kinds)
    label = status_label(workflow, flow_key, found.status) if found.status else None
    if (
        found.status
        and label is not None
        and await set_case_status(
            conn,
            case_id,
            workflow,
            flow_key,
            found.status,
            label,
            at,
            department_of(workflow, flow_key, task_def_key),
        )
    ):
        kinds.append(f"status_changed:{found.status}")
    for kind in kinds:
        await emit(conn, kind, case_id, f"{kind}:{submission_id}", **where)


# --- the bell --------------------------------------------------------------------------------


@dataclass(frozen=True)
class Item:
    id: int
    title: str
    link: str
    case_code: str
    at: datetime
    read: bool


async def listed(ctx: ClientContext, user_id: UUID, unread: bool = False) -> list[Item]:
    """The user's last 50 in-app notifications, newest first."""
    async with ctx.db.connect() as conn:
        rows = await conn.execute(
            text(
                "select n.id, n.title, n.link, c.code as case_code, n.created_at as at,"
                " n.read_at is not null as read from app.notifications n"
                " join app.cases c on c.id = n.case_id"
                " where n.user_id = :u and n.channel = 'in_app' and c.archived_at is null"
                " and (not :unread or n.read_at is null)"
                " order by n.created_at desc, n.id desc limit :n"
            ),
            {"u": user_id, "unread": unread, "n": BELL},
        )
        found = [Item(**r) for r in rows.mappings()]
        # about a change request (issue 699): no case, and numbered from the other side of 0
        about = await conn.execute(
            text(
                "select -id as id, title, '/app/admin/change-requests/' || request_id as link,"
                " '' as case_code, created_at as at, read_at is not null as read"
                " from app.request_notices where user_id = :u and (not :unread or read_at is null)"
                " order by request_notices.id desc limit :n"
            ),
            {"u": user_id, "unread": unread, "n": BELL},
        )
        found += [Item(**r) for r in about.mappings()]
    return sorted(found, key=lambda i: i.at, reverse=True)[:BELL]


async def unread_count(ctx: ClientContext, user_id: UUID) -> int:
    async with ctx.db.connect() as conn:
        return (
            await conn.execute(
                text(
                    "select (select count(*) from app.notifications n join app.cases c"
                    " on c.id = n.case_id where n.user_id = :u and n.channel = 'in_app'"
                    " and n.read_at is null and c.archived_at is null)"
                    " + (select count(*) from app.request_notices"
                    " where user_id = :u and read_at is null)"
                ),
                {"u": user_id},
            )
        ).scalar_one()


async def mark_read(ctx: ClientContext, user_id: UUID, ids: list[int] | None) -> None:
    """Read the given notifications (the user's own only), or every one with None."""
    async with ctx.db.begin() as conn:
        await conn.execute(
            text(
                "update app.notifications set read_at = now() where user_id = :u"
                " and channel = 'in_app' and read_at is null"
                " and (cast(:ids as bigint[]) is null or id = any(:ids))"
            ).bindparams(bindparam("ids", type_=ARRAY(BIGINT))),
            {"u": user_id, "ids": ids},
        )
        await conn.execute(
            text(
                "update app.request_notices set read_at = now() where user_id = :u"
                " and read_at is null and (cast(:ids as bigint[]) is null or -id = any(:ids))"
            ).bindparams(bindparam("ids", type_=ARRAY(BIGINT))),
            {"u": user_id, "ids": ids},
        )
