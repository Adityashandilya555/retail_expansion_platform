"""Deleting a client that was ever live waits a week (issue 704).

- The request pauses the client as any pause does (issue 732): access off at once, every running
  case standing still. Everything is kept. Any owner may cancel, and the client is then as it was:
  going on, or paused if it was paused before.
- On the last day the worker queues the removal (`carry_on`): once the client's last copy is there
  (issue 701), and else it waits and says so on the client's page.
- A cancel and the removal lock the client's row, so exactly one of them wins.
- Every owner hears of the request, of the day before, of a cancel and of the end, by mail; the log
  (`client_log`) keeps all of it.

A client that was never live goes at once, as before."""

import json
import logging
from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from zm_api import client_log
from zm_api.errors import Conflict, NotFound

log = logging.getLogger("zm_api.client_deletion")

DAYS = 7
FRESH = "48 hours"
"""How old a client's last copy may be: its cases stand still, so nothing is newer but a file."""
PAUSED = "To be deleted"
NO_COPY = "There is no copy of its data and files from the last two days yet (issue 701)"
COPIES_OFF = "Copies of clients' data aren't set up, and without one nothing is removed (issue 701)"
STEP = "delete"


class DeletionOut(BaseModel):
    """A client that is going to be deleted."""

    model_config = ConfigDict(use_attribute_docstrings=True)

    reason: str
    by_name: str
    asked_at: datetime
    due_at: datetime
    waits_for: str | None
    """Why it is still there though it is due."""


async def waiting(conn: AsyncConnection, client_id: UUID) -> DeletionOut | None:
    rows = await conn.execute(
        text(
            "select reason, by_name, asked_at, due_at, waits_for"
            " from platform.client_deletions where client_id = :c"
        ),
        {"c": client_id},
    )
    return next((DeletionOut(**r) for r in rows.mappings()), None)


async def tell(conn: AsyncConnection, kind: str, **detail: Any) -> None:
    """A mail to every active owner."""
    await conn.execute(
        text(
            "insert into platform.owner_mail (owner_id, kind, detail)"
            " select id, :k, cast(:d as jsonb) from platform.owners where status = 'active'"
        ),
        {"k": kind, "d": json.dumps(detail, default=str)},
    )


async def ask(conn: AsyncConnection, client: Any, reason: str, by: UUID) -> None:
    """`client`: its locked row (`id, name, slug, status`)."""
    pauses = client["status"] != "revoked"
    resuming = await conn.execute(
        text(
            "select 1 from platform.client_pauses"
            " where client_id = :c and ended_at is null and resume_at is not null"
        ),
        {"c": client["id"]},
    )
    if not pauses and resuming.first() is not None:
        # the worker is moving its dates, and lets people in at the end of that
        raise Conflict("This client is being resumed; delete once that ends")
    made = await conn.execute(
        text(
            "insert into platform.client_deletions (client_id, reason, by_name, due_at, paused)"
            " values (:c, :r, coalesce((select name from platform.owners where id = :by), 'An"
            f" owner'), now() + interval '{DAYS} days', :p) on conflict do nothing"
            " returning by_name, due_at"
        ),
        {"c": client["id"], "r": reason, "by": by, "p": pauses},
    )
    found = made.mappings().one_or_none()
    if found is None:
        raise Conflict("This client is already going to be deleted")
    if pauses:
        await conn.execute(
            text(
                "insert into platform.client_pauses (client_id, reason, by_owner)"
                " values (:c, :r, :by) on conflict (client_id) where ended_at is null do update"
                " set reason = excluded.reason, by_owner = excluded.by_owner, at = excluded.at,"
                " resumed_by = null, resume_at = null, total = null, done = 0, error = null"
            ),
            {"c": client["id"], "r": PAUSED, "by": by},
        )
        await conn.execute(
            text(
                "update platform.clients set status = 'revoked', updated_at = now() where id = :c"
            ),
            {"c": client["id"]},
        )
    await client_log.add(conn, client["id"], "delete_asked", by, reason)
    await tell(
        conn, "client_delete_asked", client=client["name"], by=found["by_name"], reason=reason,
        due=found["due_at"],
    )  # fmt: skip


async def at_once(conn: AsyncConnection, client: Any, reason: str, by: UUID) -> None:
    """One that was never live: to the worker now, and the others hear of it now."""
    await queue(conn, client["id"])
    await client_log.add(conn, client["id"], "delete_asked", by, reason)
    who = await conn.execute(text("select name from platform.owners where id = :o"), {"o": by})
    await tell(
        conn, "client_delete_now", client=client["name"], by=who.scalar_one_or_none() or "An owner",
        reason=reason,
    )  # fmt: skip


async def cancel(conn: AsyncConnection, client_id: UUID, by: UUID) -> None:
    row = await conn.execute(
        text("select name, status from platform.clients where id = :c for update"), {"c": client_id}
    )
    client = row.mappings().one_or_none()
    if client is None:
        raise NotFound("No such client")
    gone = await conn.execute(
        text("delete from platform.client_deletions where client_id = :c returning paused"),
        {"c": client_id},
    )
    paused = gone.scalar_one_or_none()
    if paused is None or client["status"] == "deleting":
        raise Conflict("Its deletion can't be cancelled any more, or nobody asked for it")
    if paused:  # as Resume: the worker moves the dates, and then lets people in
        await conn.execute(
            text(
                "update platform.client_pauses set resumed_by = :by, resume_at = now(),"
                " total = null, done = 0, error = null"
                " where client_id = :c and ended_at is null and resume_at is null"
            ),
            {"c": client_id, "by": by},
        )
    await client_log.add(conn, client_id, "delete_cancelled", by)
    who = await conn.execute(text("select name from platform.owners where id = :o"), {"o": by})
    await tell(conn, "client_delete_cancelled", client=client["name"], by=who.scalar_one_or_none())


async def queue(conn: AsyncConnection, client_id: UUID) -> None:
    """Hands the client to the worker's `delete` step; its row is locked by the caller. 409 while a
    provisioning step runs, so nothing is created after the removal has passed it."""
    running = await conn.execute(
        text(
            "select 1 from platform.provisioning_steps where client_id = :id"
            " and status = 'running' limit 1"
        ),
        {"id": client_id},
    )
    if running.first() is not None:
        raise Conflict("A provisioning step is running; delete once it ends")
    await conn.execute(
        text("update platform.clients set status = 'deleting', updated_at = now() where id = :id"),
        {"id": client_id},
    )
    # the provisioning that's left would rebuild what the delete removes
    await conn.execute(
        text("delete from platform.provisioning_steps where client_id = :id"), {"id": client_id}
    )
    await conn.execute(
        text(
            "insert into platform.provisioning_steps (client_id, step, seq) values (:id, :step, 1)"
        ),
        {"id": client_id, "step": STEP},
    )


async def carry_on(engine: AsyncEngine, copies: bool) -> list[UUID]:
    """The worker's part, each pass: the mail of the day before, and the clients whose week is over,
    each in a transaction of its own. Those handed on. `copies`: whether the nightly copy is set
    up."""
    async with engine.begin() as conn:
        soon = await conn.execute(
            text(
                "update platform.client_deletions d set warned_at = now() from platform.clients c"
                " where c.id = d.client_id and d.warned_at is null"
                " and d.due_at <= now() + interval '1 day'"
                " returning c.name, d.by_name, d.reason, d.due_at"
            )
        )
        for row in soon.mappings():
            await tell(
                conn, "client_delete_tomorrow", client=row["name"], by=row["by_name"],
                reason=row["reason"], due=row["due_at"],
            )  # fmt: skip
    async with engine.connect() as conn:
        due = await conn.execute(
            text(
                "select client_id from platform.client_deletions where due_at <= now()"
                " order by due_at"
            )
        )
        found = list(due.scalars())
    gone: list[UUID] = []
    for client_id in found:
        try:
            if await _remove(engine, client_id, copies):
                gone.append(client_id)
        except Conflict as e:
            log.info("deletion waits: %s", e.detail, extra={"client": str(client_id)})
    return gone


async def _remove(engine: AsyncEngine, client_id: UUID, copies: bool) -> bool:
    async with engine.begin() as conn:
        # locked as a cancel locks it, and then read again: whoever is second finds it decided
        locked = await conn.execute(
            text("select status from platform.clients where id = :c for update"), {"c": client_id}
        )
        status = locked.scalar_one_or_none()
        still = await conn.execute(
            text(
                "select d.due_at <= now() as due, coalesce(least(k.files_at, k.dump_at)"
                f" > now() - interval '{FRESH}' and k.files_at is not null"
                " and k.dump_at is not null, false) as copied"
                " from platform.client_deletions d left join platform.client_copies k"
                " on k.client_id = d.client_id where d.client_id = :c"
            ),
            {"c": client_id},
        )
        row = still.mappings().one_or_none()
        if row is None or not row["due"] or status in (None, "deleting"):
            return False
        why = None if row["copied"] else NO_COPY if copies else COPIES_OFF
        await conn.execute(
            text(
                "update platform.client_deletions set waits_for = :w where client_id = :c"
                " and waits_for is distinct from :w"
            ),
            {"w": why, "c": client_id},
        )
        if why is not None:
            return False
        await queue(conn, client_id)
        return True
