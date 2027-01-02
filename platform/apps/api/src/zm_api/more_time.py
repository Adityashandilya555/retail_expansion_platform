"""More time for one open step (issue 720): one agreed date, counted from today, in place of the one
its SLA works out.

`app.deadline_extensions` has a row each time somebody asked for it or gave it, and the engine
follows the rows: `settle` works out where a step's due date, its ending (`on_breach`) and what
counts from the due date belong, and sets whatever is elsewhere. Giving time runs it, a resume and
a restore run it before the case wakes, and the worker runs it on every open row each pass
(`follow`), so a holiday, a release change or a process that died half-way never leaves an agreed
date behind. The other passes leave those timers alone (`owned`).

The agreed date moves only with a pause of the case after it was agreed, by calendar time. An
ending never comes before it. While a request waits for its answer the due date stands, and the
ending waits until `answer_by`.

Who decides is the flow's `extend_by`: its rungs in order, each up to so many days for all the
extensions of the step together. Unset: whoever `reassign` lets move the step. While the case is on
hold, only `controls.hold.extend_by`, else the client admins. Nobody decides on a step they hold,
and a rung that leaves nobody is passed over; past the last one come the client admins.

Two locks, always in this order: who holds the case's steps (`reassign.moving`), then its repair
lock (`endings.locked`), which hold, resume and restore take. The row is saved before the engine is
told. A timer that was about to fire may win all the same: the row reads `agreed` until the step is
seen open with its new date (`done`), or gone (`too_late`, and they are told).
"""

import logging
from collections import Counter
from collections.abc import AsyncIterator, Collection, Iterable, Mapping, Sequence
from contextlib import asynccontextmanager
from copy import copy
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from types import MappingProxyType
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from zm_api import cases, endings, hooks, notifications, pauses, reassign, takeover, tasks, workdays
from zm_api.context import ClientContext
from zm_api.deadlines import Calendars, Plan, moment, remind_key
from zm_api.errors import Conflict, FieldError, Forbidden, NotFound, UnprocessableContent
from zm_api.operaton import time_of
from zm_api.workdays import WorkCalendar
from zm_schema.models import DueField, Sla

_log = logging.getLogger(__name__)
Json = dict[str, Any]

CLOSE = timedelta(seconds=30)
"""An ending this near may be on its way already, whatever the engine answers."""
SAME = timedelta(minutes=1)
"""Two times this near are one: a resume is recorded a moment after it has moved the dates."""
DORMANT = timedelta(days=3000)
"""A date further off than this is the placeholder of one the worker hasn't set yet."""
FURTHEST = timedelta(days=730)
ON_A_DATE = "This step is due on the date “{}”. Correct that date instead"
NO_DUE = "This step has no due date, so there is nothing to extend"
ENDED = "This step has ended already"
ROUND = timedelta(hours=1)
"""How long after `answer_by` the ending still waits: the worker sends the request on, or lets the
ending go, on its next pass, a minute or so later."""
SECRET_DATE = "This step's deadline is a date on the case. That date is corrected instead"
CHANGED = "This step changed just now. Look at it again"

State = Literal["asked", "agreed", "done", "refused", "too_late"]


@dataclass(frozen=True)
class Extension:
    """A row of `app.deadline_extensions`."""

    id: UUID
    case_id: UUID
    task_ids: list[str]
    task_key: str
    step_name: str
    item: str | None
    state: State
    first_due: datetime
    old_due: datetime
    new_due: datetime
    days: int
    skip_days_off: bool
    ending_at: datetime | None
    asked_by: UUID
    asked_at: datetime
    reason: str
    on_hold: bool
    rung: int
    rung_at: datetime
    answer_by: datetime | None
    raised: bool
    waits: bool
    told: list[UUID]
    decided_by: UUID | None
    decided_at: datetime | None
    answer: str | None


_COLUMNS = ", ".join(f"x.{name}" for name in Extension.__dataclass_fields__)
_OPEN = "x.closed_at is null and x.state in ('asked', 'agreed', 'done')"


async def open_rows(conn: AsyncConnection, case_id: UUID | None = None) -> list[Extension]:
    """Those whose step is open still, as far as is known, oldest first."""
    found = await conn.execute(
        text(
            f"select {_COLUMNS} from app.deadline_extensions x where {_OPEN}"
            " and (cast(:c as uuid) is null or x.case_id = :c) order by x.asked_at, x.id"
        ),
        {"c": case_id},
    )
    return [Extension(**r) for r in found.mappings()]


async def agreed_dues(conn: AsyncConnection, case_ids: Sequence[UUID]) -> dict[str, datetime]:
    """Task -> its agreed due date, as if its case woke up now."""
    found = await conn.execute(
        text(
            "select x.task_ids, x.new_due, x.decided_at, x.case_id from app.deadline_extensions x"
            " where x.case_id = any(:c) and x.closed_at is null and x.state in ('agreed', 'done')"
            " order by x.decided_at"
        ),
        {"c": list(case_ids)},
    )
    rows = found.all()
    stood = await pauses.of_cases(conn, case_ids) if rows else {}
    now = datetime.now(UTC)
    return {
        t: r.new_due + pauses.paused(stood.get(r.case_id, []), r.decided_at, now)
        for r in rows
        for t in r.task_ids
    }


class _Within:
    """`handovers.on` inside a transaction that stays open: whatever reads through it neither ends
    that nor asks the pool for a second connection."""

    def __init__(self, conn: AsyncConnection) -> None:
        self._conn = conn

    @asynccontextmanager
    async def connect(self) -> AsyncIterator[AsyncConnection]:
        yield self._conn

    begin = connect


def within(ctx: ClientContext, conn: AsyncConnection) -> ClientContext:
    out = copy(ctx)
    object.__setattr__(out, "db", _Within(conn))
    return out


@asynccontextmanager
async def _locked(ctx: ClientContext, case: tasks.Case) -> AsyncIterator[ClientContext]:
    """Both locks of the case, on one connection whose transaction is saved at the end."""
    async with reassign.moving(ctx, case.id) as held, held.begin():
        tasks.refuse_archived(await endings.locked(held, case.code))
        yield within(ctx, held)


# --- the engine ----------------------------------------------------------------------------------

# A timer of a step hangs on its task's own execution, or on the body around the tasks of an
# approval several people give at once (one ending for all of them); each item of a for-each has its
# own. Its job names it (TimerEventJobHandler.java:29-57 at v2.2.2): an escalation is
# `<task>$taskListener~<task>_esc0`, the ending `<task>_breach`. The REST API tells escalations
# apart only when they are dormant (`timer_key`).
_TIMERS = """
with recursive up (task, key, execution) as (
  select t.id_, t.task_def_key_, t.execution_id_ from operaton.act_ru_task t where t.id_ = any(:ids)
  union all
  select u.task, u.key, e.parent_id_ from up u
  join operaton.act_ru_execution e on e.id_ = u.execution where e.parent_id_ is not null
)
select distinct u.task, j.id_ as job, case when j.handler_cfg_ like '%$taskListener~%'
  then split_part(split_part(j.handler_cfg_, '$taskListener~', 2), '$', 1)
  else split_part(j.handler_cfg_, '$', 1) end as key
from up u join operaton.act_ru_job j on j.execution_id_ = u.execution and j.type_ = 'timer'
where split_part(j.handler_cfg_, '$', 1) in (u.key, u.key || '_breach')
"""


async def _timers(conn: AsyncConnection, ids: Collection[str]) -> dict[str, dict[str, str]]:
    """Task -> its timer jobs, each with its id in the compiled process, as `Plan.timers` has it."""
    out: dict[str, dict[str, str]] = {}
    for r in await conn.execute(text(_TIMERS), {"ids": sorted(ids)}):
        out.setdefault(r.task, {})[r.job] = r.key
    return out


def _stood(found: Iterable[pauses.Pause], now: datetime) -> list[pauses.Pause]:
    """The case's pauses, the one it is in ending now: what a resume right now would make of it."""
    return [replace(p, end=p.end or now) for p in found]


@dataclass
class Step:
    """One open step, with all its dates hang on. Every time is as if its case woke up now."""

    case: tasks.Case
    tasks: list[Json]
    """Several for an approval several people give at once: they move together."""
    jobs: dict[str, tuple[str, Json]]
    """Timer job id -> its id in the compiled process, and the job."""
    plan: Plan | None
    sla: Sla | None
    cal: WorkCalendar
    cals: Calendars
    now: datetime
    agreed: Extension | None = None
    """The one in force: the last that was agreed."""
    asked: Extension | None = None
    used: int = 0
    """Days it was given already, in all."""
    on_hold: bool = False
    stops: bool = False
    """That hold stops the clock too: every date here moves on with it."""

    @property
    def ids(self) -> list[str]:
        return sorted(t["id"] for t in self.tasks)

    @property
    def key(self) -> str:
        return str(self.tasks[0]["taskDefinitionKey"])

    @property
    def instance(self) -> str:
        return str(self.tasks[0]["processInstanceId"])

    @property
    def holders(self) -> set[UUID]:
        """Who has it, and whoever asked a colleague to help with it."""
        found = {reassign._uuid(t.get(k)) for t in self.tasks for k in ("assignee", "owner")}
        return {u for u in found if u is not None}

    @property
    def stood(self) -> timedelta:
        """How long the hold it is in has stopped its clock by now."""
        if not self.stops:
            return timedelta(0)
        return self.now - max(p.start for p in self.cals.stood[self.instance])

    def later(self, at: datetime, since: datetime) -> datetime:
        """`at`, moved on by the time the case stood still after `since`."""
        return self.cals.later(at, since, self.instance, "calendar", self.cal)

    def agreed_due(self) -> datetime | None:
        if self.agreed is None or self.agreed.decided_at is None:
            return None
        return self.later(self.agreed.new_due, self.agreed.decided_at)

    async def due(self) -> datetime | None:
        """When it is due; never the placeholder of a step that has just opened or woken up."""
        if (at := self.agreed_due()) is not None:
            return at
        at = tasks.time_or_none(self.tasks[0].get("due"))
        if at is not None and not self.stops and at - self.now < DORMANT:
            return at
        if self.sla is None:
            return None
        opened = time_of(self.tasks[0]["created"])
        return await self.cals.due(self.sla, opened, self.instance, self.cal)

    def ending_job(self) -> Json | None:
        return next((job for key, job in self.jobs.values() if key.endswith("_breach")), None)

    async def _own_time(self, key: str, job: Json) -> datetime | None:
        """When a timer of the step is due by its SLA alone."""
        x = self.plan.timers.get(key) if self.plan else None
        at = tasks.time_or_none(job.get("dueDate"))
        if at is not None and not self.stops and at - self.now < DORMANT:
            return at
        if x is None or self.sla is None:
            return None
        return await self.cals.timer(
            self.sla, x[1], time_of(job["createTime"]), self.instance, self.cal
        )

    async def ending(self) -> datetime | None:
        """When its `on_breach` happens, a request that waits for an answer left out."""
        if (job := self.ending_job()) is None:
            return None
        if self.asked is None and self.agreed is None:
            return await self._own_time(f"{self.key}_breach", job)
        alone = replace(self, asked=replace(self.asked, waits=False) if self.asked else None)
        return (await alone.times()).get(job["id"])

    async def times(self) -> dict[str, datetime]:
        """Where the timers the extension decides belong: what counts from the due date, and the
        ending. Whatever else counts from the opening keeps its time."""
        out: dict[str, datetime] = {}
        due = self.agreed_due()
        for job_id, (key, job) in self.jobs.items():
            x = self.plan.timers[key][1] if self.plan and key in self.plan.timers else None
            ends, at = key.endswith("_breach"), None
            if due is not None:
                if x is not None and self.sla is not None and x.from_ == "due":
                    at = moment(self.sla, x, time_of(job["createTime"]), due, self.cal)
                elif ends and x is not None and self.sla is not None:
                    at = await self.cals.timer(
                        self.sla, x, time_of(job["createTime"]), self.instance, self.cal
                    )
                elif ends:
                    at = tasks.time_or_none(job.get("dueDate"))
                if ends:
                    at = max(at, due) if at is not None else due
            if self.asked is not None and ends:
                if at is None and self.asked.ending_at is None:
                    at = await self._own_time(key, job)
                elif at is None and self.asked.ending_at is not None:
                    at = self.later(self.asked.ending_at, self.asked.asked_at)
                    # a holiday added since moved the due date: never before what counts from it
                    if x is not None and self.sla is not None and x.from_ == "due":
                        due_ = await self.due()
                        own = moment(self.sla, x, time_of(job["createTime"]), due_, self.cal)
                        at = max(at, own) if own is not None else at
                if at is not None and self.asked.waits and self.asked.answer_by is not None:
                    until = self.later(self.asked.answer_by, self.asked.rung_at)
                    at = max(at, until + ROUND)
            if at is not None:
                out[job_id] = at
        return out

    def handed_on(self, due: datetime) -> bool:
        """Whether an escalation that counts from the due date has happened by now."""
        return any(
            e.action != "notify"
            and e.from_ == "due"
            and (at := moment(self.sla, e, None, due, self.cal)) is not None
            and at <= self.now
            for e in (self.sla.escalate if self.sla else [])
        )


async def _calendars(
    ctx: ClientContext, conn: AsyncConnection, case: tasks.Case, found: list[Json], now: datetime
) -> Calendars:
    cals = Calendars(ctx)
    cals.days_off = await workdays.holidays(conn)
    stood = _stood((await pauses.of_cases(conn, [case.id])).get(case.id, []), now)
    cals.stood = {t["processInstanceId"]: stood for t in found}
    return cals


async def _steps(
    ctx: ClientContext,
    conn: AsyncConnection,
    case: tasks.Case,
    groups: Sequence[list[Json]],
    rows: Sequence[Extension],
    now: datetime,
) -> list[Step]:
    """Each group of open tasks as its step."""
    every = [t for g in groups for t in g]
    if not every:
        return []
    cals = await _calendars(ctx, conn, case, every, now)
    timers = await _timers(conn, [t["id"] for t in every])
    on_hold = await hooks._held(conn, case.id)
    stops = bool(await pauses.holds(conn, [case.id]))
    instances = ",".join(sorted({t["processInstanceId"] for t in every}))
    found = await ctx.operaton.all_jobs({"processInstanceIds": instances, "timers": "true"})
    jobs = {j["id"]: j for j in found if j.get("dueDate")}
    out = []
    for group in groups:
        ids = {t["id"] for t in group}
        mine = [x for x in rows if ids & set(x.task_ids)]
        given = [x for x in mine if x.state in ("agreed", "done")]
        plan = await cals.plan(group[0].get("processDefinitionId") or "")
        out.append(
            Step(
                case,
                group,
                {
                    j: (key, jobs[j])
                    for t in group
                    for j, key in timers.get(t["id"], {}).items()
                    if j in jobs
                },
                plan,
                plan.slas.get(group[0]["taskDefinitionKey"]) if plan else None,
                await cals.of(plan or Plan(), group[0]["processInstanceId"]),
                cals,
                now,
                max(given, key=lambda x: x.decided_at or x.asked_at, default=None),
                next((x for x in mine if x.state == "asked"), None),
                sum(x.days for x in given),
                on_hold,
                stops,
            )
        )
    return out


async def endings_by(
    conn: AsyncConnection, ids: Collection[str], by: datetime
) -> dict[str, datetime]:
    """Task -> when its `on_breach` happens, of those that do by `by` and aren't suspended."""
    timers = await _timers(conn, ids)
    # one for all the tasks of an approval several people give at once
    breaches: dict[str, list[str]] = {}
    for t, jobs in timers.items():
        for j in (j for j, k in jobs.items() if k.endswith("_breach")):
            breaches.setdefault(j, []).append(t)
    rows = await conn.execute(
        text(
            "select id_, duedate_ at time zone 'UTC' as at from operaton.act_ru_job"
            " where id_ = any(:jobs) and suspension_state_ = 1 and duedate_ <= :by"
        ),
        {"jobs": sorted(breaches), "by": by.astimezone(UTC).replace(tzinfo=None)},
    )
    return {t: r.at for r in rows for t in breaches[r.id_]}


_TOGETHER = """
select s.id_ from operaton.act_ru_task t
join operaton.act_ru_execution e on e.id_ = t.execution_id_
join operaton.act_ru_execution o on o.parent_id_ = e.parent_id_ and o.act_id_ = e.act_id_
join operaton.act_ru_task s on s.execution_id_ = o.id_ and s.task_def_key_ = t.task_def_key_
where t.id_ = :id and e.is_concurrent_ and t.task_def_key_ like '%\\_\\_appr\\_%'
"""
"""The open tasks of one approval that several people give at once (issue 218): one execution each,
side by side. The items of a for-each have a sub-process each, so they never match."""


async def read_step(
    ctx: ClientContext, conn: AsyncConnection, case: tasks.Case, task_id: str
) -> Step:
    """The open step of a task, with the others of the same approval; 404 once it ended."""
    others = set((await conn.execute(text(_TOGETHER), {"id": task_id})).scalars()) | {task_id}
    found = await ctx.operaton.all_tasks({"processInstanceBusinessKey": case.code})
    group = [t for t in found if t["id"] in others]
    if not any(t["id"] == task_id for t in group):
        raise NotFound("No such task")
    group.sort(key=lambda t: (t["id"] != task_id, t["id"]))
    rows = await open_rows(conn, case.id)
    return (await _steps(ctx, conn, case, [group], rows, datetime.now(UTC)))[0]


async def owned(
    ctx: ClientContext, conn: AsyncConnection, case_id: UUID | None = None
) -> frozenset[str]:
    """The tasks and timer jobs whose dates are `settle`'s to set: no other pass touches them."""
    rows = await open_rows(conn, case_id)
    if not rows:
        return frozenset()
    given = {t for x in rows if x.state != "asked" for t in x.task_ids}
    timers = await _timers(conn, {t for x in rows for t in x.task_ids})
    of = await conn.execute(
        text("select id_, proc_def_id_ from operaton.act_ru_task where id_ = any(:ids)"),
        {"ids": sorted(timers)},
    )
    cals, out = Calendars(ctx), set(given)
    for task, definition in of.all():
        plan = await cals.plan(definition)
        for job, key in timers[task].items():
            x = plan.timers.get(key) if plan else None
            from_due = x is not None and x[1].from_ == "due"
            if key.endswith("_breach") or (task in given and from_due):
                out.add(job)
    return frozenset(out)


async def forget_sent(conn: AsyncConnection, task_id: str, sla: Sla) -> None:
    """The step's reminders and the worker's escalations that count from its due date, and its
    `overdue` event, may happen again: their claims go, and their events (kept: the bell lists
    them) give up the `dedupe` key. The keys hold no date, so nothing sent before this existed is
    sent twice."""
    reminds = [remind_key(sla, r) for r in sla.reminders if r.from_ == "due"]
    managers = [
        f"escalate_manager:{i}"
        for i, e in enumerate(sla.escalate)
        if e.by_worker and e.from_ == "due"
    ]
    await conn.execute(
        text("delete from app.sla_notices where operaton_task_id = :t and kind = any(:kinds)"),
        {"t": task_id, "kinds": [*(f"remind:{k}" for k in reminds), *managers]},
    )
    await conn.execute(
        text("update app.events set dedupe = dedupe || :moved where dedupe = any(:keys)"),
        {
            "moved": f"@{datetime.now(UTC).isoformat()}",
            "keys": [
                *(f"due_soon:{task_id}:{k}" for k in reminds),
                *(f"escalated:{task_id}:{k}" for k in managers),
                *(
                    f"deadline_action:{task_id}:esc{i}"
                    for i, e in enumerate(sla.escalate)
                    if e.from_ == "due"
                ),
                f"overdue:{task_id}",
            ],
        },
    )


async def _set(
    ctx: ClientContext,
    conn: AsyncConnection,
    step: Step,
    *,
    back: timedelta = timedelta(0),
    timers: bool = True,
) -> datetime | None:
    """Puts a step's timers and due date where they belong: the timers first, as an ending must not
    come before the new date; `back`: each so much earlier. Returns when its ending was about to
    happen, if that was moved. `timers` False: only its due date."""
    was: datetime | None = None
    for job_id, at in (await step.times()).items() if timers else ():
        key, job = step.jobs[job_id]
        at, is_at = at - back, time_of(job["dueDate"])
        if abs(at - is_at) <= SAME:
            continue
        try:
            await ctx.operaton.set_job_due(job_id, at)
        except NotFound:
            continue  # it fired meanwhile
        if key.endswith("_breach"):
            was = is_at
    due = step.agreed_due()
    for t in step.tasks if due is not None else []:
        is_due = tasks.time_or_none(t.get("due"))
        if is_due is not None and abs(due - is_due) <= SAME:
            continue
        # a new date: what was sent for the old one may be sent again. Not for one a hold moved on
        if step.sla is not None and step.agreed is not None and step.agreed.state == "agreed":
            await forget_sent(conn, t["id"], step.sla)
        if t.get("suspended"):
            continue  # the engine refuses a suspended one: on the resume
        try:
            await ctx.operaton.set_task_due(t["id"], due)
        except NotFound:
            continue
    return was


async def settle(ctx: ClientContext, case: tasks.Case, *, timers: bool = True) -> Counter[str]:
    """The engine follows the case's open rows, and each row says what became of it. Safe to repeat.
    `ctx` is `within` the transaction of whoever holds the case's repair lock. `timers` False: only
    the due dates, of a case that is awake for a moment."""
    out: Counter[str] = Counter()
    async with ctx.db.connect() as conn:
        rows = await open_rows(conn, case.id)
        if not rows:
            return out
        now = datetime.now(UTC)
        found = {
            t["id"]: t
            for t in await ctx.operaton.all_tasks({"processInstanceBusinessKey": case.code})
        }
        groups: dict[tuple[str, ...], list[Json]] = {}
        for x in rows:
            if open_ := [found[t] for t in x.task_ids if t in found]:
                groups.setdefault(tuple(sorted(t["id"] for t in open_)), open_)
            else:
                out += await _ended(ctx, conn, case, x)
        for step in await _steps(ctx, conn, case, list(groups.values()), rows, now):
            was = await _set(ctx, conn, step, timers=timers)
            out["time_set"] += was is not None
            if not timers or step.agreed is None or step.agreed.state != "agreed":
                continue
            sure = step.tasks[0].get("suspended")  # nothing of a held case fires
            if was is None:
                sure = sure or now - (step.agreed.decided_at or now) > CLOSE
                sure = sure or step.ending_job() is None
            else:
                sure = sure or was - now > CLOSE
            if sure:
                await _close(conn, step.agreed.id, "done", ended=False)
                out["time_done"] += 1
    return out


async def _close(conn: AsyncConnection, row: UUID, state: State, *, ended: bool = True) -> None:
    await conn.execute(
        text(
            "update app.deadline_extensions set state = :s,"
            " closed_at = case when :ended then now() end where id = :i"
        ),
        {"s": state, "ended": ended, "i": row},
    )


async def _ended(
    ctx: ClientContext, conn: AsyncConnection, case: tasks.Case, x: Extension
) -> Counter[str]:
    """The step of an open row is gone. Done by somebody, what was agreed held; ended otherwise,
    time that wasn't sure yet came too late, and whoever asked or gave it hears so."""
    submitted = (
        await conn.execute(
            text(
                "select exists (select from app.submissions"
                " where operaton_task_id = any(:t) and status <> 'refused')"
            ),
            {"t": x.task_ids},
        )
    ).scalar_one()
    if x.state == "done" or (x.state == "agreed" and submitted):
        await _close(conn, x.id, "done")
        return Counter()
    await _close(conn, x.id, "too_late")
    if submitted:  # a request its holder no longer needs
        return Counter()
    who = {x.asked_by, *([x.decided_by] if x.decided_by else [])}
    await _tell(conn, notifications.TIME_TOO_LATE, case, x, who, None)
    return Counter(time_too_late=1)


async def _tell(
    conn: AsyncConnection,
    kind: str,
    case: tasks.Case,
    x: Extension,
    who: Iterable[UUID],
    actor: UUID | None,
    *,
    performer: bool = False,
    again: str = "",
) -> None:
    await notifications.emit(
        conn,
        kind,
        case.id,
        f"{kind}:{x.id}{again}",
        task_id=x.task_ids[0],
        task_key=x.task_key,
        actor=actor,
        payload={
            "tell": sorted(str(u) for u in who),
            "performer": performer,
            "name": x.step_name,
            "due": x.new_due.isoformat(),
            "was": x.old_due.isoformat(),
            "days": x.days,
            "reason": x.answer if kind == notifications.TIME_REFUSED else x.reason,
        },
    )


# --- who decides ---------------------------------------------------------------------------------

Rung = Mapping[str, Any]
"""`{who, max_days}`, as `ExtendRung`; `who` may be a list, and None is whoever may reassign."""
ADMINS: Rung = {"who": "client_admins"}


def rungs_of(workflow: Mapping[str, Any], step: Step) -> list[Rung]:
    """Who decides on a step's time, in order; of a held case, the hold's stakeholders alone."""
    flow = tasks._flow(workflow, step.case.flow) or {}
    if step.on_hold:
        named = ((flow.get("controls") or {}).get("hold") or {}).get("extend_by")
        return [{"who": named} if named else ADMINS]
    if (policy := flow.get("extend_by")) is None:
        return [{"who": None}]
    stage = tasks.stage_of(workflow, step.key) or {}
    task = step.key.partition("__appr_")[0]
    found = policy.get("exceptions") or []
    own = next((x for x in found if x.get("step") == task), None)
    own = own or next((x for x in found if x.get("stage") and x["stage"] == stage.get("key")), None)
    return list((own or policy)["rungs"])


@dataclass(frozen=True)
class Who:
    """A person, for what a rung asks."""

    id: UUID
    levels: Mapping[str, int]
    roles: Collection[str]
    admin: bool


@dataclass
class Ladder:
    """Who may decide on one step now."""

    ctx: ClientContext
    workflow: Mapping[str, Any]
    step: Step
    rungs: list[Rung]
    holder_levels: Mapping[str, int]
    barred: set[UUID]
    """They hold the step."""
    everyone: dict[UUID, Who] | None = None

    async def on(self, rung: Rung, who: Who) -> bool:
        if who.id in self.barred:
            return False
        flow, key, by = tasks._flow(self.workflow, self.step.case.flow), self.step.key, rung["who"]
        stage = tasks.stage_of(self.workflow, key) or {}
        mine = who.levels.get(stage.get("department", ""), 0)
        if by is None:
            facts = await reassign.facts(self.ctx, who.id, self.workflow, flow, self.step.case.id)
            return reassign.may_reassign(
                self.workflow, flow, key, who.levels, who.roles, self.holder_levels, facts
            )
        if by == "client_admins":
            return who.admin
        if by == "level_above":
            return mine > reassign.step_level(self.workflow, flow or {}, key, self.holder_levels)
        if by == "top_level":
            org = self.workflow["org"]["departments"]
            levels = next((d["levels"] for d in org if d["key"] == stage.get("department")), [])
            return bool(levels) and mine >= max(lv["n"] for lv in levels)
        named = by if isinstance(by, list) else [by]
        return any(takeover._names(e, who.levels, who.roles) for e in named)

    async def of(self, who: Who) -> list[int]:
        """The rungs the person is on."""
        return [i for i, r in enumerate(self.rungs) if await self.on(r, who)]

    def covers(self, i: int, total: int) -> bool:
        most = self.rungs[i].get("max_days")
        return most is None or total <= most

    async def _all(self) -> dict[UUID, Who]:
        if self.everyone is None:
            async with self.ctx.db.connect() as conn:
                found = await conn.execute(
                    text("select id from app.users where is_client_admin and not is_system")
                )
                admins = set(found.scalars())
            self.everyone = {
                uid: Who(uid, levels, roles, uid in admins)
                for uid, (_, levels, roles, _) in (await reassign.people(self.ctx)).items()
            }
        return self.everyone

    async def members(self, rung: Rung, but: Collection[UUID] = ()) -> set[UUID]:
        """Everyone on a rung who may see the case."""
        # shortcut: the case's scope is read for each of them; in bulk if a rung has hundreds
        return {
            uid
            for uid, who in (await self._all()).items()
            if uid not in but
            and await self.on(rung, who)
            and (who.admin or await cases.visible(self.ctx, uid, self.step.case, dict(who.levels)))
        }

    async def first(
        self, total: int, start: int = 0, but: Collection[UUID] = ()
    ) -> tuple[int, set[UUID]]:
        """The first rung from `start` on that may give `total` days and has somebody, and who they
        are; past the last one, the client admins."""
        for i in range(start, len(self.rungs)):
            if self.covers(i, total) and (found := await self.members(self.rungs[i], but)):
                return i, found
        return len(self.rungs), await self.members(ADMINS, but)

    def most(self) -> int | None:
        """The most days anyone may give; None: no limit."""
        found = [r.get("max_days") for r in self.rungs]
        return None if None in found else max(m for m in found if m is not None)


async def ladder(ctx: ClientContext, workflow: Mapping[str, Any], step: Step) -> Ladder:
    holder = next((u for t in step.tasks if (u := reassign._uuid(t.get("assignee")))), None)
    levels = await reassign._memberships(ctx, holder) if holder else {}
    return Ladder(ctx, workflow, step, rungs_of(workflow, step), levels, step.holders)


def ladder_of(
    ctx: ClientContext,
    workflow: Mapping[str, Any],
    case: tasks.Case,
    open_: list[Json],
    on_hold: bool,
    levels: Mapping[str, int] = MappingProxyType({}),
) -> Ladder:
    """`ladder` for the lists: of a step whose dates aren't asked for, so nothing is read. `levels`:
    its holder's."""
    now, cals = datetime.now(UTC), Calendars(ctx)
    step = Step(case, open_, {}, None, None, WorkCalendar(), cals, now, on_hold=on_hold)
    return Ladder(ctx, workflow, step, rungs_of(workflow, step), levels, step.holders)


async def offered(
    ctx: ClientContext,
    case: tasks.Case,
    workflow: Mapping[str, Any],
    who: Who,
    lines: Iterable[Any],
    on_hold: bool,
) -> set[str]:
    """The tasks of `lines` (`holders.Line`) the person is on a rung for: who may give them time,
    beside whoever may act on them. What they then may is `look`'s to say."""
    out: set[str] = set()
    for line in lines:
        if line.due is None:
            continue
        task = {"id": line.id, "taskDefinitionKey": line.key, "assignee": line.holder.user_id}
        steps = ladder_of(ctx, workflow, case, [task], on_hold)
        # who may reassign the step (no name on the rung) may act on it, and is offered it already
        if any([await steps.on(r, who) for r in steps.rungs if r["who"] is not None]):
            out.add(line.id)
    return out


# --- one date ------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Ask:
    """The date somebody picked: so many days from today, or a day."""

    skip_days_off: bool
    days: int | None = None
    day: date | None = None


@dataclass(frozen=True)
class New:
    due: datetime
    days: int
    """How much more it is: from today or the current due date, whichever is later."""
    ending: datetime | None
    """When the step's ending happens then."""


def day_of(ask: Ask, now: datetime, cal: WorkCalendar) -> date:
    """The day asked for: today and so many days, or working days, more."""
    if ask.day is not None:
        return ask.day
    day = now.astimezone(cal.tz).date()
    for _ in range(ask.days or 0):
        day = workdays._step(cal, day, 1) if ask.skip_days_off else day + timedelta(days=1)
    return day


def size(due: datetime, new: datetime, now: datetime, skip: bool, cal: WorkCalendar) -> int:
    start, end = max(due, now).astimezone(cal.tz).date(), new.astimezone(cal.tz).date()
    days = (start + timedelta(days=n + 1) for n in range((end - start).days))
    return max(1, sum(1 for d in days if not skip or cal.working(d)))


async def new_date(step: Step, ask: Ask) -> New:
    """The exact dates an extension makes; 422 for one that gives no more time."""
    due = await step.due()
    assert due is not None  # `why_not` says so first
    at, now = workdays.date_due(day_of(ask, step.now, step.cal), "calendar", step.cal), step.now
    where = "/date" if ask.day is not None else "/days"
    if at <= max(now, due):
        why = "Pick a date after the one it is due now" if at > now else "Pick a date still to come"
        raise UnprocessableContent(why, errors=[FieldError(path=where, message=why)])
    if at - now > FURTHEST:
        why = "Pick a date within two years"
        raise UnprocessableContent(why, errors=[FieldError(path=where, message=why)])
    then = Extension(
        UUID(int=0), step.case.id, step.ids, step.key, "", None, "done", due, due, at, 1, False,
        None, UUID(int=0), now, "", False, 0, now, None, False, False, [], None, now, None,
    )  # fmt: skip
    return New(
        at,
        size(due, at, now, ask.skip_days_off, step.cal),
        await replace(step, agreed=then, asked=None).ending(),
    )


def why_not(step: Step, due: datetime | None, labels: Mapping[str, Any]) -> str | None:
    """Why a step can't be given more time at all."""
    if step.sla is not None and isinstance(step.sla.due, DueField) and step.agreed is None:
        name = step.sla.due.field
        return ON_A_DATE.format((labels.get(name) or {}).get("label", name))
    return NO_DUE if due is None else None


# --- giving and asking ---------------------------------------------------------------------------


@dataclass
class Open:
    """A step as one person sees it."""

    step: Step
    item: tasks.TaskItem
    workflow: dict[str, Any]
    me: Who
    ladder: Ladder
    due: datetime | None
    why_not: str | None
    may_ask: bool
    hidden: set[str]
    """The fields they may not see."""
    rungs: list[int] = field(default_factory=list)
    """Those the person is on."""

    @property
    def left(self) -> int | None:
        """How many more days they may give themselves; None: no limit."""
        most = [self.ladder.rungs[i].get("max_days") for i in self.rungs]
        if None in most:
            return None
        return max(0, max((m for m in most if m is not None), default=0) - self.step.used)


async def who_is(conn: AsyncConnection, user_id: UUID) -> tuple[tasks.Person, Who]:
    me = await tasks.person(conn, user_id)
    admin = await conn.execute(
        text("select is_client_admin from app.users where id = :u"), {"u": user_id}
    )
    return me, Who(user_id, me.levels, me.roles, bool(admin.scalar_one_or_none()))


async def look(ctx: ClientContext, user_id: UUID, task_id: str) -> Open:
    """An open step and what the person may do about its time; 404 for a case they may not see."""
    task = await ctx.operaton.get_task(task_id)
    found = await tasks._items(ctx, [task], None)
    if not found:
        raise NotFound("No such task")
    item, case, _ = found[0]
    async with ctx.db.connect() as conn:
        person, me = await who_is(conn, user_id)
    if not await cases.visible(ctx, user_id, case, me.levels):
        raise NotFound("No such task")
    async with ctx.db.connect() as conn:
        workflow = (await tasks._workflows(conn, [case.release_version]))[case.release_version]
        one = within(ctx, conn)
        step = await read_step(one, conn, case, task_id)
        steps = await ladder(one, workflow, step)
        hidden = tasks.hidden_fields(workflow, me.levels)
        due = await step.due()
        why = why_not(step, due, workflow.get("fields") or {})
        # issue 463: when a step is due on a date they may not see is a secret too
        if step.agreed is None and step.sla and isinstance(step.sla.due, DueField):
            if step.sla.due.field in hidden:
                due, why = None, SECRET_DATE
        out = Open(
            step,
            item,
            workflow,
            me,
            steps,
            due,
            why,
            False,
            hidden,
            await steps.of(me),
        )
    steps.ctx = ctx
    links = await ctx.operaton.identity_links(task_id)
    offered = {x.get("groupId") for x in links} & person.groups
    offered |= {x.get("userId") for x in links} & {str(user_id)}
    flow = tasks._flow(workflow, case.flow)
    known = await reassign.facts(ctx, user_id, workflow, flow, case.id)
    out.may_ask = (
        user_id in step.holders
        or bool(offered)
        or bool(out.rungs)
        or me.admin
        or reassign.may_reassign(
            workflow, flow, step.key, me.levels, me.roles, steps.holder_levels, known
        )
    )
    return out


@dataclass(frozen=True)
class Chosen:
    """What sending a date would do."""

    new: New
    total: int
    gives: bool
    """They may give it themselves; else it goes to `deciders`."""
    rung: int
    deciders: set[UUID]


async def choose(seen: Open, ask: Ask, *, answers: bool = False) -> Chosen:
    """Whether the person may give that date, or who will be asked. 403, 409 or 422 otherwise.
    `answers`: they answer the open request with it."""
    if not seen.may_ask:
        raise Forbidden("You can't ask for more time on this step")
    if seen.why_not is not None:
        raise Conflict(seen.why_not)
    if seen.step.asked is not None and not answers:
        raise Conflict("Someone asked for more time already: that is answered first")
    new = await new_date(seen.step, ask)
    steps, total = seen.ladder, seen.step.used + new.days
    _within_limit(steps, total)
    for i in seen.rungs:
        if steps.covers(i, total):
            return Chosen(new, total, True, i, set())
    rung, deciders = await steps.first(total, 0, {seen.me.id})
    if not deciders or rung == len(steps.rungs):
        # nobody on any rung: a client admin decides, this one too unless it is their step
        if seen.me.admin and seen.me.id not in steps.barred and rung == len(steps.rungs):
            return Chosen(new, total, True, rung, set())
        if not deciders:
            raise Conflict("Nobody else can decide on more time for this step")
    return Chosen(new, total, False, rung, deciders)


async def names(conn: AsyncConnection, people: Iterable[UUID]) -> dict[UUID, str]:
    found = await conn.execute(
        text("select id, name from app.users where id = any(:ids)"), {"ids": sorted(set(people))}
    )
    return {r.id: r.name for r in found}


def _within_limit(steps: Ladder, total: int) -> None:
    most, used = steps.most(), steps.step.used
    if most is not None and total > most:
        left = max(0, most - used)
        given = f" It was given {used} already." if used else ""
        why = f"At most {left} more day{'' if left == 1 else 's'} can be given.{given}"
        raise UnprocessableContent(why, errors=[FieldError(path="/days", message=why)])


def _same(before: Step, now: Step) -> None:
    """409 when the step changed since the person looked at it."""
    if (
        before.on_hold != now.on_hold
        or before.used != now.used
        or (before.asked and before.asked.id) != (now.asked and now.asked.id)
    ):
        raise Conflict(CHANGED)


async def _again(ctx: ClientContext, seen: Open, decides: bool) -> Step:
    """Within the locks: the step as it is now; 409 when it isn't what the person saw, or is their
    own by now and they decide."""
    async with ctx.db.connect() as conn:
        try:
            now = await read_step(ctx, conn, seen.step.case, seen.item.id)
        except NotFound:
            raise Conflict(ENDED) from None
    _same(seen.step, now)
    if decides and seen.me.id in now.holders:
        raise Conflict(CHANGED)
    return now


_ADD = text(
    "insert into app.deadline_extensions (case_id, task_ids, task_key, step_name, item, state,"
    " first_due, old_due, asked_due, new_due, days, skip_days_off, ending_at, asked_by,"
    " reason, on_hold, rung, answer_by, waits, told, decided_by, decided_at)"
    " values (:case, :tasks, :key, :name, :item, :state, :first, :old, :new, :new, :days, :skip,"
    " :ending, :by, :reason, :held, :rung, :answer_by, :waits, :told, :decided_by,"
    " case when cast(:decided_by as uuid) is not null then now() end) returning id"
)


async def _row(conn: AsyncConnection, row: UUID) -> Extension:
    found = await conn.execute(
        text(f"select {_COLUMNS} from app.deadline_extensions x where x.id = :i"), {"i": row}
    )
    if (one := found.mappings().one_or_none()) is None:
        raise NotFound("No such request")
    return Extension(**one)


async def give(
    ctx: ClientContext, user_id: UUID, task_id: str, ask: Ask, reason: str
) -> tuple[Extension, bool]:
    """Gives the step that date when the person may, else asks whoever decides for it. True: given,
    and `state` says whether the engine surely has it."""
    seen = await look(ctx, user_id, task_id)
    chosen = await choose(seen, ask)
    below = (
        set[UUID]().union(*[await seen.ladder.members(r) for r in seen.ladder.rungs[: chosen.rung]])
        if chosen.gives
        else set[UUID]()
    )
    case = seen.step.case
    async with _locked(ctx, case) as held:
        step = await _again(held, seen, chosen.gives)
        due = await step.due()
        assert due is not None
        ending = await step.ending()
        async with held.db.connect() as conn:
            added = await conn.execute(
                _ADD,
                {
                    "case": case.id,
                    "tasks": step.ids,
                    "key": step.key,
                    "name": seen.item.name,
                    "item": seen.item.item,
                    "state": "agreed" if chosen.gives else "asked",
                    "first": step.agreed.first_due if step.agreed else due,
                    "old": due,
                    "new": chosen.new.due,
                    "days": chosen.new.days,
                    "skip": ask.skip_days_off,
                    "ending": ending,
                    "by": user_id,
                    "reason": reason,
                    "held": step.on_hold,
                    "rung": chosen.rung,
                    "answer_by": None if chosen.gives else workdays.add(step.now, "P1D", step.cal),
                    # one made once it is late holds nothing back
                    "waits": not chosen.gives and due > step.now,
                    "told": sorted(chosen.deciders),
                    "decided_by": user_id if chosen.gives else None,
                },
            )
            row = await _row(conn, added.scalar_one())
            if chosen.gives:
                who = below | step.holders
                unheld = not step.holders
                await _tell(
                    conn, notifications.TIME_GIVEN, case, row, who, user_id, performer=unheld
                )
            else:
                await _tell(conn, notifications.TIME_ASKED, case, row, chosen.deciders, user_id)
    return await _carry_out(ctx, case, row.id), chosen.gives


async def _carry_out(ctx: ClientContext, case: tasks.Case, row: UUID) -> Extension:
    """`settle`, right after what it is to follow was saved. What fails here the worker does on its
    next pass: the row reads as not sure yet."""
    try:
        async with _locked(ctx, case) as held:
            await settle(held, case)
    except Exception:
        _log.warning("more time not in the engine yet", exc_info=True)
    async with ctx.db.connect() as conn:
        return await _row(conn, row)


@dataclass(frozen=True)
class Answer:
    yes: bool
    ask: Ask | None = None
    """Another date than the one asked for."""
    note: str | None = None


async def may_answer(seen: Open) -> bool:
    """Whether the person may answer the step's open request."""
    return seen.step.asked is not None and await decides(seen.ladder, seen.me, seen.step.asked)


async def decides(steps: Ladder, me: Who, asked: Extension) -> bool:
    if asked.asked_by == me.id or me.id in steps.barred:
        return False
    return bool(await steps.of(me)) or (me.admin and asked.rung >= len(steps.rungs))


async def answer(ctx: ClientContext, user_id: UUID, row: UUID, said: Answer) -> Extension:
    """Yes, yes to another date, or no with a reason. 404 for a request on a step they may not see,
    403 when it isn't theirs to answer, 409 once it was answered or the step ended."""
    async with ctx.db.connect() as conn:
        asked = await _row(conn, row)
        code = text("select code from app.cases where id = :c")
        on = (await conn.execute(code, {"c": asked.case_id})).scalar_one()
        case = (await tasks._cases_by_code(conn, [on]))[on]
        levels = (await tasks.person(conn, user_id)).levels
    if not await cases.visible(ctx, user_id, case, levels):
        raise NotFound("No such request")
    if asked.state != "asked":
        raise Conflict(
            ENDED if asked.state == "too_late" else "This request has been answered already"
        )
    try:
        seen = await look_any(ctx, user_id, asked.task_ids)
    except NotFound:
        raise NotFound("No such request") from None
    if seen.step.asked is None or seen.step.asked.id != row:
        raise Conflict(CHANGED)
    if not await may_answer(seen):
        raise Forbidden("This request isn't yours to answer")
    case = seen.step.case
    if not said.yes:
        if not said.note:
            why = "Say why"
            raise UnprocessableContent(why, errors=[FieldError(path="/note", message=why)])
        last = seen.me.admin and asked.rung >= len(seen.ladder.rungs)
        wanted = seen.step.used + asked.days
        if not last and not any(seen.ladder.covers(i, wanted) for i in seen.rungs):
            raise Forbidden("So many days are for someone higher up to refuse. Give fewer instead")
        return await _refuse(ctx, seen, asked, user_id, said.note)
    fits = seen.due is not None and asked.new_due > max(seen.step.now, seen.due)
    ask = said.ask or Ask(
        asked.skip_days_off, day=asked.new_due.astimezone(seen.step.cal.tz).date()
    )
    if not fits and said.ask is None:
        raise Conflict("The date asked for has passed: pick another one")
    new = await new_date(replace(seen.step, asked=None), ask)
    total = seen.step.used + new.days
    _within_limit(seen.ladder, total)
    mine = [i for i in seen.rungs if seen.ladder.covers(i, total)]
    if not mine and not (seen.me.admin and asked.rung >= len(seen.ladder.rungs)):
        left = seen.left or 0
        why = f"You can give {left} more day{'' if left == 1 else 's'} at most"
        raise UnprocessableContent(why, errors=[FieldError(path="/days", message=why)])
    async with _locked(ctx, case) as held:
        step = await _again(held, seen, True)
        async with held.db.connect() as conn:
            await conn.execute(
                text(
                    "update app.deadline_extensions set state = 'agreed', new_due = :new,"
                    " days = :days, skip_days_off = :skip, answer = :note, decided_by = :by,"
                    " decided_at = now() where id = :i"
                ),
                {
                    "new": new.due,
                    "days": new.days,
                    "skip": ask.skip_days_off,
                    "note": said.note,
                    "by": user_id,
                    "i": row,
                },
            )
            given = await _row(conn, row)
            who = {*step.holders, *given.told, given.asked_by}
            await _tell(
                conn,
                notifications.TIME_GIVEN,
                case,
                given,
                who,
                user_id,
                performer=not step.holders,
            )
    return await _carry_out(ctx, case, row)


async def look_any(ctx: ClientContext, user_id: UUID, ids: Sequence[str]) -> Open:
    """`look` at the first of an approval's tasks that is open still."""
    for task in ids:
        try:
            return await look(ctx, user_id, task)
        except NotFound:
            continue
    raise NotFound("No such task")


async def _refuse(
    ctx: ClientContext, seen: Open, asked: Extension, by: UUID, note: str
) -> Extension:
    """No: the due date stands, and the ending goes back to where it was. The engine first: one that
    fails leaves the request open."""
    case = seen.step.case
    async with _locked(ctx, case) as held:
        step = await _again(held, seen, True)
        async with held.db.connect() as conn:
            # not waited for any more, its row still holds where the ending was. Of a held case
            # without this hold: the resume moves it on by all of it
            alone = replace(step, asked=replace(step.asked or asked, waits=False))
            await _set(held, conn, alone, back=step.stood if step.agreed is None else timedelta(0))
            await conn.execute(
                text(
                    "update app.deadline_extensions set state = 'refused', answer = :note,"
                    " decided_by = :by, decided_at = now(), waits = false where id = :i"
                ),
                {"note": note, "by": by, "i": asked.id},
            )
            refused = await _row(conn, asked.id)
            await _tell(conn, notifications.TIME_REFUSED, case, refused, {asked.asked_by}, by)
    return refused


# --- the worker ----------------------------------------------------------------------------------


async def follow(ctx: ClientContext) -> Counter[str]:
    """Every open row of the client, each pass: a request nobody answered goes up, one of a case
    that was held or resumed since goes to whoever decides now, and the engine has every agreed
    date. Counts `time_set`, `time_done`, `time_too_late`, `time_asked_on` and `time_failed` (the
    next pass tries again)."""
    out: Counter[str] = Counter()
    async with ctx.db.connect() as conn:
        rows = await open_rows(conn)
        if not rows:
            return out
        codes = await conn.execute(
            text("select code from app.cases where id = any(:ids) and archived_at is null"),
            {"ids": sorted({x.case_id for x in rows})},
        )
        found = await tasks._cases_by_code(conn, list(codes.scalars()))
        holds = await pauses.holds(conn, [c.id for c in found.values()])
    # shortcut: some engine calls for each case with an open row; read them all at once if a client
    # has hundreds
    for case in found.values():
        try:
            for x in rows:
                if x.case_id == case.id and x.state == "asked":
                    out["time_asked_on"] += await _ask_on(ctx, case, x, case.code in holds)
            if case.code in holds:  # nothing fires: the resume sets its dates
                continue
            async with _locked(ctx, case) as held:
                out += await settle(held, case)
        except Exception:
            _log.warning("more time not followed (%s)", case.code, exc_info=True)
            out["time_failed"] += 1
    return out


async def _ask_on(ctx: ClientContext, case: tasks.Case, x: Extension, stopped: bool) -> bool:
    """A request goes to the next who decide, once, when its first ones didn't answer in time; after
    that the step ends as its SLA says. To others at once when the case was held or resumed."""
    async with ctx.db.connect() as conn:
        one = within(ctx, conn)
        found = await one.operaton.all_tasks({"processInstanceBusinessKey": case.code})
        if not (open_ := [t["id"] for t in found if t["id"] in x.task_ids]):
            return False  # `settle` closes it
        step = await read_step(one, conn, case, open_[0])
        workflow = (await tasks._workflows(conn, [case.release_version]))[case.release_version]
        steps = await ladder(one, workflow, step)
    steps.ctx = ctx
    other = step.on_hold != x.on_hold
    by = step.later(x.answer_by, x.rung_at) if x.answer_by else None
    late = by is not None and by <= step.now and not stopped
    if not other and not late:
        return False
    rung, who, total = x.rung, set[UUID](), step.used + x.days
    if other:
        rung, who = await steps.first(total, 0, {x.asked_by})
    elif not x.raised and x.rung < len(steps.rungs):
        rung, who = await steps.first(total, x.rung + 1, {x.asked_by, *x.told})
    async with _locked(ctx, case) as held, held.db.connect() as conn:
        changed = await conn.execute(
            text(
                "update app.deadline_extensions set rung = :rung, rung_at = now(), on_hold = :held,"
                " raised = raised or :late, waits = waits and :asks, told = told || :who,"
                " answer_by = :by where id = :i and state = 'asked' and rung_at = :was"
                " returning id"
            ),
            {
                "rung": rung if who else x.rung,
                "held": step.on_hold,
                "late": late,
                "asks": bool(who) or not late,
                "who": sorted(who),
                "by": workdays.add(step.now, "P1D", step.cal) if who else None,
                "i": x.id,
                "was": x.rung_at,
            },
        )
        if changed.scalar_one_or_none() is None:  # answered meanwhile
            return False
        if who:
            again = f":{step.now.isoformat()}"
            await _tell(conn, notifications.TIME_ASKED, case, x, who, x.asked_by, again=again)
    return bool(who)
