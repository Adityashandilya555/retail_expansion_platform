"""Due-soon reminders (#219): email whoever a task is waiting on before it is due.

A window `w` of a task's SLA (`remind`) fires once, when `due - w <= now < due`. The pass claims
(Operaton task id, `remind:<w>`) in `app.sla_notices` before sending, so the next pass skips it;
a failed send deletes the claim, so the next pass retries. Escalation notices ("escalated to
you") aren't sent here (#231 reads the same identity-link history).
"""

import logging
import os
from collections import Counter
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from sqlalchemy import text

from zm_api import releases
from zm_api.context import ClientContext
from zm_api.errors import NotFound
from zm_compiler.compile import _Compiler
from zm_schema import WorkflowV1
from zm_schema.semantics import LEVEL_GROUP, ROLE_GROUP, duration_seconds, stage_tasks
from zm_schema.subflows import flat_stage_models
from zm_schema.versioning import upgrade
from zm_worker import invites

log = logging.getLogger("zm_worker.reminders")


def windows(wf: WorkflowV1) -> dict[str, list[int]]:
    """Task definition key -> reminder windows in seconds, for tasks whose SLA has a due."""
    out: dict[str, list[int]] = {}
    for flow in wf.flows:
        for stage in flat_stage_models(wf, flow):  # a shared sub-flow's stages too (#252)
            for t, _, _ in stage_tasks(stage, ""):
                if t.sla and t.sla.due is not None and t.sla.remind:
                    out[t.id] = [duration_seconds(w) for w in t.sla.remind]
                sla = t.approval.sla if t.approval else None
                if sla and sla.due is not None and sla.remind:
                    for aid in _Compiler.approval_ids(t):
                        out[aid] = [duration_seconds(w) for w in sla.remind]
    return out


def _operaton_time(at: datetime) -> str:
    return at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.000+0000")


async def recipients(ctx: ClientContext, task: dict[str, Any]) -> list[str]:
    """Emails of the assignee, else of the candidate users and the members of the candidate
    groups (`<dept>__L<n>` from `app.memberships`, `role__<key>` from `app.role_holders`)."""
    active = "select u.email from app.users u {} and u.status = 'active'"
    queries: list[tuple[str, dict[str, Any]]] = []
    if task.get("assignee"):
        queries.append(("where u.id::text = :a", {"a": task["assignee"]}))
    else:
        for link in await ctx.operaton.identity_links(task["id"]):
            group = link.get("groupId") or ""
            if link.get("userId"):
                queries.append(("where u.id::text = :a", {"a": link["userId"]}))
            elif LEVEL_GROUP.fullmatch(group):
                dept, _, level = group.rpartition("__L")
                join = "join app.memberships m on m.user_id = u.id where m.department = :a"
                queries.append((f"{join} and m.level = :b", {"a": dept, "b": int(level)}))
            elif ROLE_GROUP.fullmatch(group):
                join = "join app.role_holders h on h.user_id = u.id where h.role = :a"
                queries.append((join, {"a": group.removeprefix("role__")}))
    emails: list[str] = []
    async with ctx.db.connect() as conn:
        for where, params in queries:
            for email in (await conn.execute(text(active.format(where)), params)).scalars():
                if str(email) not in emails:
                    emails.append(str(email))
    return emails


async def send(
    ctx: ClientContext, mail: httpx.AsyncClient, now: datetime | None = None
) -> Counter[str]:
    """Remind for every due task inside a window: counts `reminded`, `remind_failed`."""
    now = now or datetime.now(UTC)
    out: Counter[str] = Counter()
    # A task is reminded by the windows of its own release (its process definition's deployment),
    # not the active one's: a case on an older release keeps that release's SLA. Cached per
    # release within the pass; a task with no release or no windows is left alone.
    wins_of: dict[int, dict[str, list[int]]] = {}
    release_of: dict[str, int | None] = {}

    async def wins_for(task: dict[str, Any]) -> dict[str, list[int]]:
        definition = task.get("processDefinitionId") or ""
        if definition not in release_of:
            try:
                release = await releases.release_for_task(ctx, definition)
            except NotFound:
                release_of[definition] = None
            else:
                release_of[definition] = release.version
                if release.version not in wins_of:
                    doc = WorkflowV1.model_validate(
                        upgrade(dict(release.workflow)), context={"structural_only": True}
                    )
                    wins_of[release.version] = windows(doc)
        version = release_of[definition]
        return {} if version is None else wins_of[version]

    # every task with a due still ahead: which windows apply depends on its release
    found = await ctx.operaton.all_tasks({"dueAfter": _operaton_time(now)})
    base = os.environ.get("CLIENT_APP_BASE_URL", "").rstrip("/")
    for task in found:
        if not task.get("due"):
            continue
        due = datetime.fromisoformat(task["due"])
        for w in (await wins_for(task)).get(task["taskDefinitionKey"], []):
            if not due - timedelta(seconds=w) <= now < due:
                continue
            kind = f"remind:{w}"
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
            try:
                for to in await recipients(ctx, task):
                    await invites.email(
                        mail,
                        to,
                        f"Due soon: {task['name']}",
                        f"{task['name']} is due {due.astimezone(UTC):%d %b %Y %H:%M} UTC."
                        f" Open it: {base}\n",
                        f"{task['id']}:{kind}:{to}",
                    )
            except httpx.HTTPError as e:
                status = e.response.status_code if isinstance(e, httpx.HTTPStatusError) else None
                log.warning(
                    "reminder not sent (%s)",
                    status or type(e).__name__,
                    extra={"client": ctx.client.slug},
                )
                async with ctx.db.begin() as conn:
                    await conn.execute(
                        text(
                            "delete from app.sla_notices where operaton_task_id = :t and kind = :k"
                        ),
                        {"t": task["id"], "k": kind},
                    )
                out["remind_failed"] += 1
                continue
            out["reminded"] += 1
    return out
