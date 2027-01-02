"""What a change request needs of the client's own database (issue 699): the name of who writes, and
notices for its admins' bell (`app.request_notices`, listed by `zm_api.notifications`)."""

import logging
from collections.abc import Sequence
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from zm_api.context import ClientContext

log = logging.getLogger("zm_api")


async def name_of(ctx: ClientContext, user_id: UUID) -> str:
    async with ctx.db.connect() as conn:
        found = await conn.execute(text("select name from app.users where id = :u"), {"u": user_id})
        return found.scalar_one_or_none() or "A client admin"


async def tell(ctx: ClientContext, notices: Sequence[tuple[UUID, str]]) -> None:
    """Puts each (request, title) in the bell of every active admin of the client: any of them may
    answer. What it is about is saved by now, so a failure is logged and no more."""
    if not notices:
        return
    try:
        async with ctx.db.begin() as conn:
            await conn.execute(
                text(
                    "insert into app.request_notices (user_id, request_id, title)"
                    " select id, :r, :t from app.users where status = 'active' and is_client_admin"
                ),
                [{"r": request, "t": title[:300]} for request, title in notices],
            )
    except (SQLAlchemyError, OSError):
        log.exception("couldn't tell the client about its change request")
