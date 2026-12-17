"""The rehearsal outbox (issue 361): the mail the worker held back while a client rehearses
(issue 358), so the owner sees what would have gone without anyone's made-up address getting it."""

from datetime import datetime
from uuid import UUID

from fastapi import Request
from pydantic import BaseModel
from sqlalchemy import text

from zm_api.context import owner_router
from zm_api.errors import NotFound
from zm_api.registry import get_client

LIMIT = 200

owner_routes = owner_router()


class OutboxMail(BaseModel):
    id: int
    to: str
    subject: str
    suppressed_at: datetime


@owner_routes.get("/clients/{client_id}/rehearsal/outbox")
async def rehearsal_outbox(client_id: UUID, request: Request) -> list[OutboxMail]:
    """The newest suppressed mail first (at most 200): recipient, subject and when."""
    async with request.app.state.platform.engine().connect() as conn:
        row = await get_client(conn, "id", client_id)
    if row is None:
        raise NotFound("No such client")
    ctx = await request.app.state.resolver.context(row)  # 503 until it's provisioned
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
