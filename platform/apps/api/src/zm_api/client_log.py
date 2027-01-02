"""What we did to clients (issue 704): who, what, when and why, kept after the client is gone. Only
the client's name and short name are in it, and nothing of theirs. Lines are added in the
transaction of what they tell, and a database trigger refuses to change or remove one."""

from datetime import datetime
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import Query, Request
from pydantic import BaseModel, ConfigDict
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from zm_api.context import owner_router

What = Literal[
    "created",
    "paused",
    "resumed",
    "released",
    "published",
    "delete_asked",
    "delete_cancelled",
    "deleted",
    "cleanup_allowed",
    "restored",
    "try_started",
    "try_given_up",
    "urgent",
]

ADD = (
    "insert into platform.client_log (at, client_id, name, slug, what, by_owner, by_name, detail)"
    " select coalesce(cast(:at as timestamptz), now()), c.id, c.name, c.slug, :what,"
    " cast(:by as uuid), coalesce((select o.name from"
    " platform.owners o where o.id = cast(:by as uuid)), 'The platform'), :detail"
    " from platform.clients c where c.id = :client"
    # a version is published once, however often its publish is tried again
    " on conflict (client_id, detail) where what = 'published' do nothing"
)


async def add(
    conn: AsyncConnection,
    client: UUID,
    what: What,
    by: UUID | None,
    detail: str | None = None,
    at: datetime | None = None,
) -> None:
    """One line, in the caller's transaction. `at`: when it was, if not now."""
    await conn.execute(
        text(ADD), {"client": client, "what": what, "by": by, "detail": detail, "at": at}
    )


class LogLine(BaseModel):
    model_config = ConfigDict(use_attribute_docstrings=True)

    id: int
    at: datetime
    client_id: UUID
    name: str
    slug: str
    what: What
    by_name: str
    """An owner's name as it was, or "The platform"."""
    detail: str | None
    here: bool
    """The client still exists."""


routes = owner_router()


@routes.get("/client-log")
async def list_client_log(
    request: Request,
    client_id: UUID | None = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    before: int | None = None,
) -> list[LogLine]:
    """The newest first, of one client or of all, deleted ones too; `before`: older than a line."""
    where: list[str] = ["true"]
    params: dict[str, Any] = {"n": limit}
    if client_id is not None:
        where.append("l.client_id = :c")
        params["c"] = client_id
    if before is not None:
        where.append("l.id < :b")
        params["b"] = before
    async with request.app.state.platform.engine().connect() as conn:
        rows = await conn.execute(
            text(
                "select l.id, l.at, l.client_id, l.name, l.slug, l.what, l.by_name, l.detail,"
                " exists (select from platform.clients c where c.id = l.client_id) as here"
                f" from platform.client_log l where {' and '.join(where)}"
                " order by l.id desc limit :n"
            ),
            params,
        )
        return [LogLine(**r) for r in rows.mappings()]
