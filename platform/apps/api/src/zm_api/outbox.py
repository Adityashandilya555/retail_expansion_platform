"""The mail that didn't go, for the owner. The rehearsal outbox (issue 361): what the worker held
back while a client rehearses (issue 358), so the owner sees what would have gone without anyone's
made-up address getting it. And what is stuck (issue 472): the worker's missing mail settings
(`app.mail_state`), and each unsent mail with its reason."""

from datetime import datetime
from uuid import UUID

from fastapi import Request
from pydantic import BaseModel, ConfigDict
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from zm_api.context import ClientContext, owner_router
from zm_api.errors import NotFound
from zm_api.registry import get_client

LIMIT = 200

owner_routes = owner_router()


class OutboxMail(BaseModel):
    id: int
    to: str
    subject: str
    suppressed_at: datetime


async def _context(client_id: UUID, request: Request) -> ClientContext:
    async with request.app.state.platform.engine().connect() as conn:
        row = await get_client(conn, "id", client_id)
    if row is None:
        raise NotFound("No such client")
    return await request.app.state.resolver.context(row)  # 503 until it's provisioned


@owner_routes.get("/clients/{client_id}/rehearsal/outbox")
async def rehearsal_outbox(client_id: UUID, request: Request) -> list[OutboxMail]:
    """The newest suppressed mail first (at most 200): recipient, subject and when."""
    ctx = await _context(client_id, request)
    async with ctx.db.connect() as conn:
        found = await conn.execute(
            text(
                'select n.id, u.email as "to", n.title as subject, n.suppressed_at'
                " from app.notifications n join app.users u on u.id = n.user_id"
                " where n.suppressed_at is not null"
                " order by n.suppressed_at desc, n.id desc limit :n"
            ),
            {"n": LIMIT},
        )
        return [OutboxMail(**r) for r in found.mappings()]


class UnsentMail(BaseModel):
    id: str
    to: str
    subject: str
    created_at: datetime
    reason: str


class MailOut(BaseModel):
    model_config = ConfigDict(use_attribute_docstrings=True)

    missing: list[str] | None
    """The worker's mail settings that aren't set; none when email is set up. Null until the
    worker's first pass over this client."""
    unsent: list[UnsentMail]


async def missing_settings(conn: AsyncConnection) -> list[str] | None:
    """`MailOut.missing`."""
    return (await conn.execute(text("select missing from app.mail_state"))).scalar_one_or_none()


# what waits for the next pass (no setting missing, never refused) is no trouble: left out
_UNSENT = text(
    "select * from ("
    " select 'invite-' || i.id as id, u.email as \"to\","
    " case u.status when 'active' then 'New password' else 'Invite' end as subject, i.created_at,"
    " i.send_error from app.invites i join app.users u on u.id = i.user_id"
    " where i.sealed is not null and i.expires_at > now() and u.status in ('invited', 'active')"
    " union all"
    " select 'password-' || c.id, u.email, 'Password changed', c.at, c.send_error"
    " from app.password_changes c join app.users u on u.id = c.user_id"
    " where c.mailed_at is null and c.at > now() - interval '1 day'"
    " union all"
    " select 'notice-' || n.id, u.email, n.title, n.created_at, n.send_error"
    " from app.notifications n join app.users u on u.id = n.user_id"
    " where n.channel = 'email' and n.sent_at is null"
    " and u.preferences->>'email_notifications' is distinct from 'off'"
    " union all"
    " select 'reminder-' || s.operaton_task_id || '-' || s.kind || '-' || u.id, u.email, s.subject,"
    " s.sent_at, s.send_error from app.sla_notices s join app.users u on u.id = any(s.user_ids)"
    ") m where :off or m.send_error is not null order by m.created_at desc, m.id limit :n"
)


@owner_routes.get("/clients/{client_id}/mail")
async def client_mail(client_id: UUID, request: Request) -> MailOut:
    """Whether email is set up, and the mail that can't go out, newest first (at most 200)."""
    ctx = await _context(client_id, request)
    async with ctx.db.connect() as conn:
        missing = await missing_settings(conn)
        found = await conn.execute(_UNSENT, {"off": bool(missing), "n": LIMIT})
        unsent = [
            UnsentMail(
                id=r.id,
                to=r.to,
                subject=r.subject,
                created_at=r.created_at,
                reason="Email isn't set up" if missing else r.send_error,
            )
            for r in found
        ]
    return MailOut(missing=missing, unsent=unsent)
