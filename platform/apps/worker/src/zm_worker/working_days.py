"""Working-day SLAs (issue 257): deadlines counted on the client's working days, in its timezone.

Operaton's business calendars count calendar time (`DueDateBusinessCalendar.resolveDuedate` adds
an ISO period to the start, v2.2.2), and a custom `BusinessCalendar` would need an engine plugin.
So the compiler gives each SLA timer and task due that working days decide a dormant `P3650D`
(`zm_compiler.compile.DORMANT`; an escalation's has its index as seconds), and every pass this
worker:

- finds the dormant timer jobs (`GET /job?timers=true&dueDates=gt_<now + 3000 days>`,
  JobQueryDto at v2.2.2) and tells which SLA each is from its job definition (`timer_key`);
- counts the SLA's durations on working days (`add`, `subtract`), from the job's creation or from
  the task's due date (issue 514, `moment`), and sets it (`PUT /job/{id}/duedate`), and the task's
  `due` likewise (`PUT /task/{id}`);
- records each in `app.sla_adjusted`, with the holidays it was counted with.

Nothing it hasn't adjusted fires: with the worker down the timers stay dormant, and when it is back
a deadline already past is set as it is and fires at the engine's next job acquisition.

`follow_dates` (issue 514) runs before it: a task due on a date field whose date has changed since
gets the new due date, and its timers count from it again. A date is due when its day ends in the
client's timezone (issue 515, `date_due`); the engine sets that itself, and the same pass moves a
`count: working` one off a day off, by holidays only the vault knows.

A reminder, escalation or `on_breach` may count other days than its deadline (issue 518): one of
calendar days that counts from a working-day due date is set here too, and moves with that date.

`follow_holidays` (issue 522) runs after it: when a holiday was added or removed since, the open
deadlines it counts for are counted again from where they started, so once or twice gives the same.

A hold that paused the case's clock (issue 521) moves what counts from a step's opening, or from a
due date that does, by the time held (`Calendars.later`). The resume moves the due dates and the
calendar timers itself (`zm_api.case_controls`); until it is recorded, nothing here touches the
case's deadlines, and `zm_worker.reminders` sends nothing for it.

A step that was given more time (issue 720) has an agreed date: none of these touches it, or what
counts from it. `zm_api.more_time.follow` does, after them.
"""

import json
import logging
import re
from collections import Counter
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from zm_api import case_controls, more_time, reassign
from zm_api.context import ClientContext
from zm_api.deadlines import Calendars, moment, timer_key
from zm_api.workdays import Holidays
from zm_schema.models import DueField
from zm_worker.reminders import _cases_of

log = logging.getLogger("zm_worker.working_days")

DORMANT_AFTER = timedelta(days=3000)
"""A due date further ahead than this is a dormant `P3650D` one, not yet adjusted."""
_STAMP = "%Y-%m-%dT%H:%M:%S.000+0000"
_FROM_DATE = re.compile(r"^DATE: .*\.plusSeconds\((?P<s>-?\d+)\)")
"""A calendar timer that counts from the due date's field (`zm_compiler.compile.sla_timer`)."""


def _time(value: str) -> datetime:
    return datetime.strptime(value, "%Y-%m-%dT%H:%M:%S.%f%z")


def _kept(days_off: Holidays) -> str:
    """As `app.sla_adjusted.holidays` keeps them, in one order: compared as they are."""
    return json.dumps(sorted(([str(d), r] for d, r in days_off), key=lambda x: (x[0], x[1] or "")))


def _read(kept: list[list[Any]]) -> Holidays:
    return [(date.fromisoformat(d), r) for d, r in kept]


async def _record(
    ctx: ClientContext, operaton_id: str, kind: str, due: datetime, days_off: Holidays
) -> None:
    async with ctx.db.begin() as conn:
        await conn.execute(
            text(
                "insert into app.sla_adjusted (operaton_id, kind, due_at, holidays)"
                " values (:i, :k, :d, cast(:h as jsonb)) on conflict (operaton_id, kind)"
                " do update set due_at = excluded.due_at, holidays = excluded.holidays, at = now()"
            ),
            {"i": operaton_id, "k": kind, "d": due, "h": _kept(days_off)},
        )


async def _extended(ctx: ClientContext) -> frozenset[str]:
    """Issue 720: the steps with an agreed date, and its timers: `more_time.follow` sets those."""
    async with ctx.db.connect() as conn:
        return await more_time.owned(more_time.within(ctx, conn), conn)


@asynccontextmanager
async def _unmoved(ctx: ClientContext, task: dict[str, Any]) -> AsyncIterator[AsyncConnection]:
    """To write the due date worked out for `task` while nobody hands the step on: the engine takes
    its holder with it (issue 858). `Busy` at once, for the next pass, when somebody is changing the
    case, or when it was held or its date changed since `task` was read. Yields the one connection
    to use within."""
    case = (await _cases_of(ctx, [task])).get(task["id"])
    async with reassign.moving(ctx, case.id, 0) if case else ctx.db.connect() as held:
        now = await ctx.operaton.get_task(task["id"])
        if now.get("suspended") or now.get("due") != task.get("due"):
            raise reassign.Busy
        yield held


async def _known_dues(ctx: ClientContext, tasks: list[str]) -> dict[str, Any]:
    """Task id -> the due date the worker last counted for it, and the holidays it counted with."""
    async with ctx.db.connect() as conn:
        rows = await conn.execute(
            text(
                "select operaton_id, due_at, holidays from app.sla_adjusted"
                " where kind = 'due' and operaton_id = any(:ids)"
            ),
            {"ids": tasks},
        )
        return {r.operaton_id: r for r in rows.all()}


async def follow_dates(ctx: ClientContext) -> Counter[str]:
    """Issue 514: a task due on a date field follows it when the date is corrected, or filled in
    or cleared later. Its open timers are recalculated (a working-day one is dormant again until
    `adjust`, right after); one counted from the step's opening keeps its time. Reminders and
    manager escalations already sent go out again for the new date. The due date is set last, so
    whatever fails is tried again next pass. A timer that already fired isn't undone. A date that
    is due on another day only because a holiday was added or removed is left to `follow_holidays`.
    Counts `date_followed`, `date_failed` and `busy` (the next pass does it)."""
    out: Counter[str] = Counter()
    cals = Calendars(ctx)
    # shortcut: one variable read per open step due on a date, each pass; a bulk
    # `/variable-instance` query if a client has thousands of them
    found_tasks = await ctx.operaton.all_tasks({"active": "true"})
    known = await _known_dues(ctx, [t["id"] for t in found_tasks])
    extended = await _extended(ctx)
    for task in found_tasks:
        if task["id"] in extended:
            continue
        try:
            found = await cals.plan(task.get("processDefinitionId") or "")
            key, instance = task.get("taskDefinitionKey") or "", task.get("processInstanceId") or ""
            sla = found.slas.get(key) if found else None
            if sla is None or not isinstance(sla.due, DueField):
                continue
            due = await cals.date(instance, sla.due.field, sla, await cals.of(found, instance))
            is_due = _time(task["due"]) if task.get("due") else None
            by_holidays = sla.count == "working" and due is not None
            if by_holidays and (row := known.get(task["id"])) is not None:
                then = await cals.of(found, instance, _read(row.holidays or []))
                if row.due_at == is_due == await cals.date(instance, sla.due.field, sla, then):
                    continue  # the same date as when it was set
            if due == is_due:
                if by_holidays and due is not None:
                    await _record(ctx, task["id"], "due", due, await cals.off())
                continue
            async with _unmoved(ctx, task) as held:
                for activity in (key, f"{key}_breach"):
                    query = {"processInstanceId": instance, "activityId": activity}
                    for job in await ctx.operaton.all_jobs({**query, "timers": "true"}):
                        jd = await ctx.operaton.job_definition(job["jobDefinitionId"])
                        after = _FROM_DATE.search(jd.get("jobConfiguration") or "")
                        if due is not None and after:
                            # not recalculated: a release from before issue 515 reads midnight UTC
                            at = due + timedelta(seconds=int(after["s"]))
                            await ctx.operaton.set_job_due(job["id"], at)
                        elif case_controls.reset_on_recalculate(jd):
                            await ctx.operaton.recalculate_due(job["id"], from_creation=True)
                async with held.begin():  # undone when the due date can't be set
                    await more_time.forget_sent(held, task["id"], sla)
                    await ctx.operaton.set_task_due(task["id"], due)
            if by_holidays and due is not None:
                await _record(ctx, task["id"], "due", due, await cals.off())
            out["date_followed"] += 1
        except reassign.Busy:
            out["busy"] += 1
        except Exception:
            log.warning(
                "due date not followed (task %s)",
                task["id"],
                exc_info=True,
                extra={"client": ctx.client.slug},
            )
            out["date_failed"] += 1
    return out


async def adjust(ctx: ClientContext, now: datetime | None = None) -> Counter[str]:
    """Set the real due date of every dormant working-day timer and task: counts
    `timer_adjusted`, `due_adjusted`, `adjust_failed` and `busy` (retried next pass: still
    dormant)."""
    now = now or datetime.now(UTC)
    out: Counter[str] = Counter()
    dormant = (now + DORMANT_AFTER).astimezone(UTC).strftime(_STAMP)
    cals = Calendars(ctx)
    await cals.read_pauses()
    jobs = await ctx.operaton.all_jobs({"timers": "true", "dueDates": f"gt_{dormant}"})
    # not a held case's (issue 220): a suspended task can't be updated; it waits for the resume
    tasks = await ctx.operaton.all_tasks({"dueAfter": dormant, "active": "true"})
    if not jobs and not tasks:
        return out
    extended = await _extended(ctx)
    jobs, tasks = ([x for x in found if x["id"] not in extended] for found in (jobs, tasks))
    await cals.read_cases(jobs + tasks)
    definitions: dict[str, dict[str, Any]] = {}
    for job in jobs:
        try:
            found = await cals.plan(job.get("processDefinitionId") or "")
            if found is None or not job.get("createTime"):
                continue
            jd = job.get("jobDefinitionId") or ""
            if jd not in definitions:
                definitions[jd] = await ctx.operaton.job_definition(jd)
            key = timer_key(definitions[jd])
            if key not in found.timers:
                continue
            task_key, x = found.timers[key]
            sla, instance = found.slas[task_key], job.get("processInstanceId") or ""
            if not sla.set_by_worker(x):  # the engine's own, dormant while its date is empty
                continue
            if cals.is_paused(instance):  # the resume or restore moves it, then it is set here
                continue
            cal, opened = await cals.of(found, instance), _time(job["createTime"])
            at = await cals.timer(sla, x, opened, instance, cal)
            if at is None:  # no date yet
                continue
            # recorded first: one set and not recorded would never follow a holiday
            await _record(ctx, job["id"], key, at, await cals.off())
            await ctx.operaton.set_job_due(job["id"], at)
            out["timer_adjusted"] += 1
        except Exception:  # the engine or database briefly down: still dormant, next pass
            log.warning("working-day timer not adjusted", extra={"client": ctx.client.slug})
            out["adjust_failed"] += 1
    for task in tasks:
        try:
            found = await cals.plan(task.get("processDefinitionId") or "")
            key = task.get("taskDefinitionKey") or ""
            sla = found.slas.get(key) if found else None
            if found is None or sla is None or not task.get("created"):
                continue
            if sla.count != "working" or not isinstance(sla.due, str):
                continue
            instance, opened = task.get("processInstanceId") or "", _time(task["created"])
            if cals.is_paused(instance):
                continue
            due = await cals.due(sla, opened, instance, await cals.of(found, instance))
            if due is None:  # never: a duration's
                continue
            await _record(ctx, task["id"], "due", due, await cals.off())
            async with _unmoved(ctx, task):
                await ctx.operaton.set_task_due(task["id"], due)
            out["due_adjusted"] += 1
        except reassign.Busy:
            out["busy"] += 1
        except Exception:
            log.warning("working-day due not adjusted", extra={"client": ctx.client.slug})
            out["adjust_failed"] += 1
    return out


async def follow_holidays(ctx: ClientContext, now: datetime | None = None) -> Counter[str]:
    """Issue 522: a holiday added or removed since a working-day deadline was set moves it, and the
    step's timers with it. Each is counted again from where it started, and set only when those
    holidays make a difference to it: a date a restore or a release change left stays otherwise.

    Nothing past is touched, and nothing is moved into the past: a due date that has gone by stays
    (what is still to come counts from it as it stands), and so does one that a holiday taken back,
    or `date_on_day_off: previous`, would put before now. Reminders already sent aren't sent again.
    A paused case waits for its resume or restore, and a suspended task for its resume. Counts
    `holiday_moved`, `holiday_failed` and `busy` (tried again next pass)."""
    now = now or datetime.now(UTC)
    out: Counter[str] = Counter()
    cals = Calendars(ctx)
    current = _kept(await cals.off())
    async with ctx.db.connect() as conn:
        found = await conn.execute(
            text(
                "select operaton_id, holidays from app.sla_adjusted"
                " where holidays is distinct from cast(:h as jsonb)"
            ),
            {"h": current},
        )
        rows = found.all()
    if not rows:
        return out
    # an agreed date, or a request that waits: recounted once it is over, so its row stays as it is
    extended = await _extended(ctx)
    if not (rows := [r for r in rows if r.operaton_id not in extended]):
        return out
    old = {r.operaton_id: _read(r.holidays) for r in rows if r.holidays is not None}
    await cals.read_pauses()
    tasks = await ctx.operaton.all_tasks({})
    jobs = await ctx.operaton.all_jobs({"timers": "true"})
    await cals.read_cases(tasks)
    # done, fired, or set before the holidays were kept: nothing to compare
    settled = {r.operaton_id for r in rows} - ({x["id"] for x in tasks + jobs} & old.keys())
    executions, definitions = {t["executionId"] for t in tasks}, dict[str, dict[str, Any]]()
    timers: dict[Any, list[tuple[dict[str, Any], str]]] = {}
    for job in jobs:
        if job["id"] not in old:
            continue
        if (jd := job["jobDefinitionId"]) not in definitions:
            definitions[jd] = await ctx.operaton.job_definition(jd)
        key, where = timer_key(definitions[jd]), job["executionId"]
        if where not in executions:  # the one breach of an approval by several people (#218)
            where = (job.get("processInstanceId"), key.removesuffix("_breach"))
        timers.setdefault(where, []).append((job, key))
    for task in tasks:
        step = (task.get("processInstanceId"), task.get("taskDefinitionKey"))
        mine = timers.get(task["executionId"], []) + timers.pop(step, [])
        if task["id"] not in old and not mine:
            continue
        if cals.is_paused(task.get("processInstanceId") or ""):
            continue
        try:
            settled |= await _recount(cals, task, mine, old, now, out)
        except Exception:
            log.warning(
                "holiday not followed (task %s)",
                task["id"],
                exc_info=True,
                extra={"client": ctx.client.slug},
            )
            out["holiday_failed"] += 1
    async with ctx.db.begin() as conn:
        await conn.execute(
            text(
                "update app.sla_adjusted set holidays = cast(:h as jsonb)"
                " where operaton_id = any(:ids)"
            ),
            {"h": current, "ids": sorted(settled)},
        )
    return out


async def _recount(
    cals: Calendars,
    task: dict[str, Any],
    jobs: list[tuple[dict[str, Any], str]],
    old: dict[str, Holidays],
    now: datetime,
    out: Counter[str],
) -> set[str]:
    """One step's part of `follow_holidays`: the ids, of the task and its timers, that now follow
    the client's holidays; one dormant, or with no date, does once it is set. `old`: id -> the
    holidays it was counted with; `jobs`: each timer and its `timer_key`."""
    ctx, instance = cals.ctx, task.get("processInstanceId") or ""
    done = {task["id"], *(j["id"] for j, _ in jobs)}
    found = await cals.plan(task.get("processDefinitionId") or "")
    sla = found.slas.get(task.get("taskDefinitionKey") or "") if found else None
    if found is None or sla is None:  # it changed release since
        return done
    cal, dormant = await cals.of(found, instance), now + DORMANT_AFTER
    is_due = _time(task["due"]) if task.get("due") else None
    due = await cals.due(sla, _time(task["created"]), instance, cal)
    stays = is_due is not None and due is not None and min(is_due, due) <= now
    for job, key in jobs:
        if key not in found.timers:
            continue
        x, opened, is_at = found.timers[key][1], _time(job["createTime"]), _time(job["dueDate"])
        if is_at > dormant or not sla.set_by_worker(x):
            continue
        then = await cals.of(found, instance, old[job["id"]])
        was = await cals.timer(sla, x, opened, instance, then)
        at = await cals.timer(sla, x, opened, instance, cal)
        if stays and x.from_ == "due":  # both from the date that stands, or its holidays are missed
            was, at = (moment(sla, x, opened, is_due, c) for c in (then, cal))
        if at is None:
            continue
        differs, at = was != at, at.replace(microsecond=0)  # as the engine is told
        if differs and at != is_at and min(is_at, at) > now:
            await ctx.operaton.set_job_due(job["id"], at)
            out["holiday_moved"] += 1
        await _record(ctx, job["id"], key, at, await cals.off())
    if sla.count != "working" or task["id"] not in old:
        return done
    if due is None or is_due is None or is_due > dormant:
        return done
    then = await cals.of(found, instance, old[task["id"]])
    was = await cals.due(sla, _time(task["created"]), instance, then)
    if isinstance(sla.due, DueField) and is_due != was:  # corrected, and not set yet: that first
        return done - {task["id"]}
    if was != due and stays and isinstance(sla.due, DueField):
        # shortcut: its row keeps the holidays of the date that stands, for `follow_dates` to tell a
        # corrected field by, so every pass comes here until the step is done; keep the field's
        # value in a column if clients have many
        return done - {task["id"]}
    if was != due and not stays:
        if task.get("suspended"):  # the engine refuses: on its resume
            return done - {task["id"]}
        try:
            async with _unmoved(ctx, task):
                await ctx.operaton.set_task_due(task["id"], due)
        except reassign.Busy:
            out["busy"] += 1
            return done - {task["id"]}
        out["holiday_moved"] += 1
    await _record(ctx, task["id"], "due", due, await cals.off())
    return done
