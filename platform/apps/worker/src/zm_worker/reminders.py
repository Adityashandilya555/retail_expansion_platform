"""Due-soon reminders (#219): email whoever a task is waiting on before it is due.

A reminder of a task's SLA (`remind`) fires once its time has come: `w` before due until the due
date, or (issue 514) some time after it or after the step opened. The pass claims (Operaton task
id, `remind:<w>`, or `remind:<from>+<w>` for one after) in `app.sla_notices` before sending, so
the next pass skips it (a claim a dead worker left lapses, issue 707); a failed send turns the
claim into an unsent mail with its reason (0063, the owner's list; #472), so the next pass
retries. A due date that moves deletes the claim (`working_days.follow_dates`). Escalation
notices ("escalated to you") aren't sent here: `zm_worker.notify` reads the same identity-link
history (#231), which also gives a claimed reminder an in-app `due_soon` event. A step whose due
date passed is an `overdue` event, once, in a flow that tells someone of it (issue 516).
"""

import logging
import os
from collections import Counter
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any
from uuid import UUID
from zoneinfo import ZoneInfo

import httpx
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from zm_api import notifications, pauses
from zm_api.context import ClientContext
from zm_api.words import deadline_words
from zm_schema.models import DEFAULT_TIMEZONE, Calendar, DueField, Escalation, Sla
from zm_schema.semantics import (
    LEVEL_GROUP,
    REGION_GROUP,
    ROLE_GROUP,
)
from zm_worker import invites, stopping, working_days

log = logging.getLogger("zm_worker.reminders")


_CLAIM = text(
    "insert into app.sla_notices as s"
    " (operaton_task_id, kind, user_ids, subject, tried_at, claimed_at, first_claimed_at)"
    " values (:t, :k, cast(:who as uuid[]), :subject, :now, now(), now())"
    " on conflict (operaton_task_id, kind) do update set user_ids = excluded.user_ids,"
    " subject = excluded.subject, send_error = null, tried_at = excluded.tried_at,"
    " claimed_at = excluded.claimed_at,"
    " first_claimed_at = coalesce(s.first_claimed_at, excluded.first_claimed_at)"
    f" where (s.user_ids is not null and s.claimed_at is null or s.claimed_at {invites.LAPSED})"
    f" and (s.first_claimed_at {invites.EXPIRED}) is not true returning claimed_at"
)
# only the claim this worker made: another may have claimed the same reminder of a moved date since
_MINE = " where operaton_task_id = :t and kind = :k and claimed_at = :claimed"
_SENT = text(
    "update app.sla_notices set user_ids = null, subject = null, tried_at = null,"
    " claimed_at = null, first_claimed_at = null" + _MINE
)
_BACK = text(
    "update app.sla_notices set user_ids = cast(:who as uuid[]), send_error = :why,"
    f" {invites.GIVE_BACK}{_MINE}"
)
# email isn't set up; one that was sent stays so
_WAITS = text(
    "insert into app.sla_notices as s"
    " (operaton_task_id, kind, user_ids, subject, tried_at)"
    " values (:t, :k, cast(:who as uuid[]), :subject, :now)"
    " on conflict (operaton_task_id, kind) do update set user_ids = excluded.user_ids,"
    " subject = excluded.subject, send_error = null, tried_at = excluded.tried_at"
    " where s.user_ids is not null and s.claimed_at is null"
)
_ACTIVE = "select u.id::text, u.email from app.users u {} and u.status = 'active'"


async def recipients_for(ctx: ClientContext, target: Mapping[str, Any]) -> list[tuple[str, str]]:
    """(user id, email) of the active people a target names: `{user: id}`, `{department, level}`
    (that level's members, `app.memberships`), `{role: key}` (`app.role_holders`) or
    `{client_admins: true}`. The one
    resolution reminders (#219) and notifications (#231) share."""
    if "user" in target:
        where, params = "where u.id::text = :a", {"a": target["user"]}
    elif "department" in target:
        join = "join app.memberships m on m.user_id = u.id where m.department = :a"
        where, params = (
            f"{join} and m.level = :b",
            {"a": target["department"], "b": target["level"]},
        )
        if target.get("region"):  # issue 256: the level's members in one region
            where, params = f"{where} and m.region = :c", params | {"c": target["region"]}
    elif "role" in target:
        join = "join app.role_holders h on h.user_id = u.id where h.role = :a"
        where, params = join, {"a": target["role"]}
    elif target.get("client_admins"):  # #423: steps no one can take
        where, params = "where u.is_client_admin and not u.is_system", {}
    else:
        return []
    async with ctx.db.connect() as conn:
        rows = (await conn.execute(text(_ACTIVE.format(where)), params)).all()
    return [(str(uid), str(email)) for uid, email in rows]


def group_target(group: str) -> dict[str, Any] | None:
    """The target an Operaton candidate group stands for (`<dept>__L<n>`, `role__<key>`,
    `<dept>__L<n>__r_<region>`)."""
    if REGION_GROUP.fullmatch(group):  # issue 256
        level, _, region = group.partition("__r_")
        dept, _, n = level.rpartition("__L")
        return {"department": dept, "level": int(n), "region": region}
    if LEVEL_GROUP.fullmatch(group):
        dept, _, level = group.rpartition("__L")
        return {"department": dept, "level": int(level)}
    if ROLE_GROUP.fullmatch(group):
        return {"role": group.removeprefix("role__")}
    return None


async def people(
    ctx: ClientContext, task: dict[str, Any], links: list[dict[str, Any]] | None = None
) -> list[tuple[str, str]]:
    """The assignee, else the candidate users and the members of the candidate groups (`links`: an
    ended task's, which the engine no longer has)."""
    targets: list[Mapping[str, Any]] = []
    if task.get("assignee"):
        targets.append({"user": task["assignee"]})
    else:
        for link in await ctx.operaton.identity_links(task["id"]) if links is None else links:
            if link.get("userId"):
                targets.append({"user": link["userId"]})
            elif found := group_target(link.get("groupId") or ""):
                targets.append(found)
    out: dict[str, str] = {}
    for target in targets:
        for uid, email in await recipients_for(ctx, target):
            out.setdefault(email, uid)
    return [(uid, email) for email, uid in out.items()]


async def recipients(ctx: ClientContext, task: dict[str, Any]) -> list[str]:
    """Emails of the assignee, else of the candidate users and the members of the candidate
    groups (`<dept>__L<n>` from `app.memberships`, `role__<key>` from `app.role_holders`)."""
    return [email for _, email in await people(ctx, task)]


async def manager_of(conn: AsyncConnection, user: str) -> str | None:
    """The active person `user` reports to."""
    return (
        await conn.execute(
            text(
                "select m.id::text from app.users u join app.users m"
                " on m.id = u.reports_to and m.status = 'active'"
                " where u.id::text = :a"
            ),
            {"a": user},
        )
    ).scalar_one_or_none()


async def _emit_overdue(
    conn: AsyncConnection, case_id: UUID, task: dict[str, Any], who: list[tuple[str, str]]
) -> bool:
    return await notifications.emit(
        conn,
        "overdue",
        case_id,
        f"overdue:{task['id']}",
        task_id=task["id"],
        task_key=task["taskDefinitionKey"],
        payload={
            "users": [uid for uid, _ in who],
            "name": task["name"],
            "holder": task.get("assignee"),
        },
    )


def _did(sla: Sla, e: Escalation, task: dict[str, Any]) -> dict[str, Any]:
    """The payload of the `deadline_action` event of an escalation the worker does."""
    return {
        "do": e.action,
        "to": e.model_dump(mode="json")["to"],
        "channel": e.channel or "in_app",
        "name": task["name"],
        "holder": task.get("assignee"),
        "deadline": deadline_words(
            sla.model_dump(mode="json"), e.model_dump(mode="json", by_alias=True)
        ),
    }


async def missed(
    ctx: ClientContext,
    cals: working_days.Calendars,
    conn: AsyncConnection,
    case_id: UUID,
    task: dict[str, Any],
) -> int:
    """What people were still to be told of `task` (of the engine's history) when its deadline
    ended it: its `notify` escalations and its `overdue` event that came due since the last pass,
    which reads open tasks only. One sent before is there already. The number of new events."""
    plan = await cals.plan(task["processDefinitionId"])
    key = task["taskDefinitionKey"]
    if plan is None or (sla := plan.slas.get(key)) is None:
        return 0
    opened, ended = _time(task["startTime"]), _time(task["endTime"])
    due = _time(task["due"]) if task.get("due") else None
    # shortcut: once its process ended, the case's region holidays are not known; that matters only
    # to a `notify` counted from the opening beside an `on_breach` counted from a date field
    instance = task["processInstanceId"]
    cal = await cals.of(plan, instance)
    stood = (await pauses.of_cases(conn, [case_id])).get(case_id, [])
    cals.stood[instance] = [p for p in stood if p.start < ended]
    late: list[int] = []
    for i, e in enumerate(sla.escalate):
        at = working_days.moment(sla, e, opened, due, cal) if e.action == "notify" else None
        if at is not None and e.from_ == "created":
            at = cals.later(at, opened, instance, sla.counts(e), cal)
        if at is not None and at <= ended:
            late.append(i)
    overdue = key in plan.overdue and due is not None and due <= ended
    if not late and not overdue:
        return 0
    links: dict[tuple[Any, Any], dict[str, Any]] = {}
    for x in await ctx.operaton.identity_link_log_of(task["id"]):
        who = (x.get("userId"), x.get("groupId"))
        if x.get("type") == "candidate" and x["operationType"] == "add":
            links[who] = x
        elif x.get("type") == "candidate" and _time(x["time"]) < ended:
            links.pop(who, None)
    told = await people(ctx, task, list(links.values()))
    new = int(overdue and await _emit_overdue(conn, case_id, task, told))
    for i in late:
        did = _did(sla, sla.escalate[i], task) | {"ended_since": True}
        if sla.escalate[i].to == "performer":
            did["users"] = [uid for uid, _ in told]
        new += await notifications.emit(
            conn,
            "deadline_action",
            case_id,
            f"deadline_action:{task['id']}:esc{i}",
            task_id=task["id"],
            task_key=key,
            payload=did,
        )
    return new


async def _overdue(ctx: ClientContext, late: list[dict[str, Any]], out: Counter[str]) -> None:
    """Issue 516: one `overdue` event for each of these steps that has none yet."""
    if not late:
        return
    async with ctx.db.connect() as conn:
        rows = await conn.execute(
            text("select dedupe from app.events where dedupe = any(:keys)"),
            {"keys": [f"overdue:{t['id']}" for t in late]},
        )
        told = {r.dedupe for r in rows}
    new = [t for t in late if f"overdue:{t['id']}" not in told]
    cases = await _cases_of(ctx, new) if new else {}
    for task in new:
        if (case := cases.get(task["id"])) is None:
            continue
        who = await people(ctx, task)
        async with ctx.db.begin() as conn:
            await _emit_overdue(conn, case.id, task, who)
        out["overdue"] += 1


async def send(
    ctx: ClientContext, mail: httpx.AsyncClient | None, now: datetime | None = None
) -> Counter[str]:
    """Remind for every due task inside a window: counts `reminded`, `remind_failed`,
    `remind_suppressed` (a rehearsal's, issue 361: claimed, never mailed). The
    `due_soon` event (the bell, #231) is emitted every pass, mail or not; the email claim and send
    run only with a mail client, so a reminder missed without one goes out once there is one. What
    didn't go is kept for the owner's list of unsent mail (#472) while it is still tried."""
    now = now or datetime.now(UTC)
    out: Counter[str] = Counter()
    # A task is reminded as its own release says (its process definition's deployment), not the
    # active one: a case on an older release keeps that release's SLA. A task with no release or
    # no reminders is left alone.
    cals = working_days.Calendars(ctx)

    def _local(calendar: Calendar | None, due: datetime) -> str:
        """The due date in the client's timezone (issue 257), e.g. `15 Dec 2026 17:00 IST`."""
        tz = ZoneInfo(calendar.timezone if calendar else DEFAULT_TIMEZONE)
        return f"{due.astimezone(tz):%d %b %Y %H:%M %Z}"

    await cals.read_pauses()
    # not a held case's (issue 220): its tasks are suspended and can't be submitted
    found = await ctx.operaton.all_tasks({"active": "true"})
    await cals.read_cases(found)
    base = os.environ.get("CLIENT_APP_BASE_URL", "").rstrip("/")
    cases: dict[str, Any] | None = None  # task id -> case: read once, when a reminder is claimed
    late: list[dict[str, Any]] = []
    for task in found:
        plan = await cals.plan(task.get("processDefinitionId") or "")
        sla = plan.slas.get(task["taskDefinitionKey"]) if plan else None
        tells = plan is not None and task["taskDefinitionKey"] in plan.overdue
        if plan is None or sla is None or not (sla.remind or tells):
            continue
        instance = task.get("processInstanceId") or ""
        if cals.is_paused(instance):  # a resume or a restore is moving its dates
            continue
        due = _time(task["due"]) if task.get("due") else None
        if tells and due is not None and due <= now:
            late.append(task)
        if not sla.remind:
            continue
        opened = _time(task["created"]) if task.get("created") else None
        cal = await cals.of(plan, instance)
        for r in sla.reminders:
            opens = working_days.moment(sla, r, opened, due, cal)
            if opens is not None and opened is not None and r.from_ == "created":
                opens = cals.later(opens, opened, instance, sla.counts(r), cal)
            if opens is None or now < opens:
                continue
            if due is not None and opens < due <= now:
                continue  # meant for before the due date: too late to send
            which = working_days.remind_key(sla, r)
            kind = f"remind:{which}"
            if due is None:
                head, says = "Reminder", "is still open"
            elif now < due:
                head, says = "Due soon", f"is due {_local(plan.calendar, due)}"
            else:
                head, says = "Overdue", f"was due {_local(plan.calendar, due)}"
            who = await people(ctx, task)
            if cases is None:
                cases = await _cases_of(ctx, found)
            if (case := cases.get(task["id"])) is not None:  # #231: the bell hears of it too
                async with ctx.db.begin() as conn:
                    await notifications.emit(
                        conn,
                        "due_soon",
                        case.id,
                        f"due_soon:{task['id']}:{which}",
                        task_id=task["id"],
                        task_key=task["taskDefinitionKey"],
                        payload={
                            "users": [uid for uid, _ in who],
                            "name": task["name"],
                            "head": head,
                            "holder": task.get("assignee"),
                        },
                    )
            subject = f"{head}: {task['name']}"
            left = [uid for uid, _ in who]
            notice = {"t": task["id"], "k": kind}
            unsent = notice | {"subject": subject, "now": now, "who": left}
            if mail is None:  # nothing claimed: the email goes out once mail is configured
                if who and invites.mails_people(ctx.client):
                    async with ctx.db.begin() as conn:
                        await conn.execute(_WAITS, unsent)
                continue
            async with ctx.db.begin() as conn:
                claimed = (await conn.execute(_CLAIM, unsent)).first()
            if claimed is None:
                continue
            notice["claimed"] = claimed[0]
            if not invites.mails_people(ctx.client):  # issue 361: settled, so counted once
                async with ctx.db.begin() as conn:
                    await conn.execute(_SENT, notice)
                out["remind_suppressed"] += 1
                continue
            # the mail service drops a key it saw within a day: a moved date is another mail
            moves = isinstance(sla.due, DueField)
            mail_key = f"{task['id']}:{kind}:" + (f"{task.get('due')}:" if moves else "")
            try:
                for _, to in who:
                    if stopping.is_set():  # issue 707: the next worker's to send
                        back = {"who": left, "why": None, "untaken": len(left) == len(who)}
                        async with ctx.db.begin() as conn:
                            await conn.execute(_BACK, notice | back)
                        return out
                    await invites.email(
                        mail,
                        to,
                        subject,
                        f"{task['name']} {says}. Open it: {base}\n",
                        mail_key + to,
                    )
                    left.pop(0)
            except httpx.HTTPError as e:
                status = e.response.status_code if isinstance(e, httpx.HTTPStatusError) else None
                log.warning(
                    "reminder not sent (%s)",
                    status or type(e).__name__,
                    extra={"client": ctx.client.slug},
                )
                # the row is everyone's: someone who got it mustn't again once the key is gone
                untaken = invites.untaken(e) and len(left) == len(who)
                back = {"who": left, "why": invites.why(e), "untaken": untaken}
                async with ctx.db.begin() as conn:
                    await conn.execute(_BACK, notice | back)
                out["remind_failed"] += 1
                continue
            async with ctx.db.begin() as conn:
                await conn.execute(_SENT, notice)
            out["reminded"] += 1
    await _overdue(ctx, late, out)
    async with ctx.db.begin() as conn:  # done, too late or on hold: no longer tried
        await conn.execute(
            text(
                "delete from app.sla_notices"
                " where user_ids is not null and claimed_at is null"
                f" and (first_claimed_at {invites.EXPIRED}) is not true"
                " and tried_at is distinct from :now"
            ),
            {"now": now},
        )
        await conn.execute(
            text(
                "update app.sla_notices set send_error = :why"
                f" where first_claimed_at {invites.EXPIRED} and send_error is distinct from :why"
            ),
            {"why": invites.GIVEN_UP},
        )
    return out


def _time(value: str) -> datetime:
    """An Operaton time (`2026-12-05T10:00:00.000+0000`) as an aware datetime."""
    return datetime.strptime(value, "%Y-%m-%dT%H:%M:%S.%f%z")


async def escalate_to_managers(ctx: ClientContext, now: datetime | None = None) -> Counter[str]:
    """Issue 256: when a `holders_manager` escalation of a held task comes due, its holder's
    reporting manager may do it too (`POST /task/{id}/identity-links`, candidate) and hears of it
    (an `escalated` event). Once per (task, escalation), claimed in `app.sla_notices` like a
    reminder; a failed call drops the claim for the next pass. An unheld task waits until someone
    holds it; a holder with no (active) manager is claimed and counted, nothing more.

    Issue 516: an escalation that only tells people (`action: notify`) comes due here too, whoever
    it tells: a `deadline_action` event, which `zm_worker.notify` sends to its `to`; one whose step
    its deadline ended first is told by `missed`. Counts
    `escalated_to_manager`, `no_manager`, `escalate_failed`, `deadline_notified`."""
    now = now or datetime.now(UTC)
    out: Counter[str] = Counter()
    cals = working_days.Calendars(ctx)
    await cals.read_pauses()
    found = await ctx.operaton.all_tasks({"active": "true"})
    await cals.read_cases(found)
    cases: dict[str, Any] | None = None
    for task in found:
        if not task.get("created"):
            continue
        plan = await cals.plan(task.get("processDefinitionId") or "")
        sla = plan.slas.get(task["taskDefinitionKey"]) if plan else None
        for i, e in enumerate(sla.escalate if sla else []):
            if plan is None or sla is None or not e.by_worker:
                continue
            if e.to == "holders_manager" and not task.get("assignee"):
                continue
            opened, due = _time(task["created"]), _time(task["due"]) if task.get("due") else None
            instance = task.get("processInstanceId") or ""
            if cals.is_paused(instance):
                break
            cal = await cals.of(plan, instance)
            at = working_days.moment(sla, e, opened, due, cal)
            if at is not None and e.from_ == "created":
                at = cals.later(at, opened, instance, sla.counts(e), cal)
            if at is None or at > now:
                continue
            kind = f"escalate_manager:{i}"
            step = {"task_id": task["id"], "task_key": task["taskDefinitionKey"]}
            did = _did(sla, e, task)
            acted = f"deadline_action:{task['id']}:esc{i}"
            async with ctx.db.begin() as conn:
                claimed = (
                    await conn.execute(
                        text(
                            "insert into app.sla_notices (operaton_task_id, kind)"
                            " values (:t, :k) on conflict do nothing returning 1"
                        ),
                        {"t": task["id"], "k": kind},
                    )
                ).first()
                if claimed is None:
                    continue
                if e.action == "notify":  # with its claim: told once, or tried again
                    if e.to == "performer":
                        did["users"] = [uid for uid, _ in await people(ctx, task)]
                    if cases is None:
                        cases = await _cases_of(ctx, found)
                    if (case := cases.get(task["id"])) is not None:
                        await notifications.emit(
                            conn, "deadline_action", case.id, acted, **step, payload=did
                        )
                        out["deadline_notified"] += 1
                    continue
                manager = await manager_of(conn, task["assignee"])
            if manager is None:
                out["no_manager"] += 1
                continue
            try:
                links = await ctx.operaton.identity_links(task["id"])
                if manager not in {k.get("userId") for k in links}:  # each call inserts a link
                    await ctx.operaton.add_candidate_user(task["id"], manager)
            except Exception:  # engine down: the next pass tries again
                log.warning("manager escalation not added", extra={"client": ctx.client.slug})
                async with ctx.db.begin() as conn:
                    await conn.execute(
                        text(
                            "delete from app.sla_notices where operaton_task_id = :t and kind = :k"
                        ),
                        {"t": task["id"], "k": kind},
                    )
                out["escalate_failed"] += 1
                continue
            if cases is None:
                cases = await _cases_of(ctx, found)
            if (case := cases.get(task["id"])) is not None:
                told = {"user": manager, "name": task["name"], "deadline": did["deadline"]}
                async with ctx.db.begin() as conn:
                    await notifications.emit(
                        conn,
                        "escalated",
                        case.id,
                        f"escalated:{task['id']}:{kind}",
                        **step,
                        payload=told,
                    )
                    await notifications.emit(
                        conn, "deadline_action", case.id, acted, **step, payload=did
                    )
            out["escalated_to_manager"] += 1
    return out


async def _cases_of(ctx: ClientContext, found: list[dict[str, Any]]) -> dict[str, Any]:
    """Task id -> its case: a task of a stage process finds it through its instance's business
    key; a task of no case of ours is left out."""
    from zm_api import tasks

    instances = await ctx.operaton.process_instances(
        sorted({t["processInstanceId"] for t in found if t.get("processInstanceId")})
    )
    business = {i["id"]: i.get("businessKey") for i in instances}
    async with ctx.db.connect() as conn:
        by_code = await tasks._cases_by_code(conn, [k for k in business.values() if k])
    return {
        t["id"]: by_code[key]
        for t in found
        if (key := business.get(t.get("processInstanceId"))) in by_code
    }
