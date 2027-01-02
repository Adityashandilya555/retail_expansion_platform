"""How the nightly copies go (issue 701), for the console: which clients have had no good one for
two days and why, and which were restored to an earlier moment and wait for a person."""

from datetime import datetime
from uuid import UUID

from fastapi import Request
from pydantic import BaseModel, ConfigDict
from sqlalchemy import text

from zm_api import client_log
from zm_api.context import OwnerCtx, owner_router
from zm_api.errors import Conflict

LATE = "48 hours"


class CopyOut(BaseModel):
    model_config = ConfigDict(use_attribute_docstrings=True)

    client_id: UUID
    name: str
    files_at: datetime | None
    dump_at: datetime | None
    error: str | None
    late: bool
    """Live, and no whole copy in two days."""
    held_since: datetime | None
    """Its database went back in time then: nothing is cleaned up until a person allows it."""


class CopiesOut(BaseModel):
    model_config = ConfigDict(use_attribute_docstrings=True)

    made: bool
    """One was ever tried, well or not: false while nobody has set them up."""
    platform_late: bool
    platform_error: str | None
    clients: list[CopyOut]
    """Only those somebody has to look at."""


routes = owner_router()


@routes.get("/copies")
async def list_copies(request: Request) -> CopiesOut:
    async with request.app.state.platform.engine().connect() as conn:
        own = (
            await conn.execute(
                text(
                    "select dump_at, error, coalesce(dump_at, now() - interval '1 year')"
                    f" < now() - interval '{LATE}' as late,"
                    " dump_at is not null or error is not null or exists (select 1 from"
                    "  platform.client_copies where files_at is not null or dump_at is not null"
                    "  or error is not null) as tried from platform.own_copy"
                )
            )
        ).one()
        rows = await conn.execute(
            text(
                "select * from (select c.id as client_id, c.name, k.files_at, k.dump_at, k.error,"
                " k.held_since, c.stage = 'live' and c.status in ('ready', 'revoked')"
                " and c.created_at < now() - interval '1 day' * 2"
                " and coalesce(least(k.files_at, k.dump_at) < now()"
                f"  - interval '{LATE}' or k.files_at is null or k.dump_at is null, true) as late"
                " from platform.clients c left join platform.client_copies k on k.client_id = c.id"
                " where c.status <> 'deleting') x where late or held_since is not null"
                " order by name"
            )
        )
        found = [CopyOut(**r) for r in rows.mappings()]
    return CopiesOut(
        made=own.tried,
        platform_late=own.late,
        platform_error=own.error,
        clients=found,
    )


@routes.post("/clients/{client_id}/allow-cleanup", status_code=204)
async def allow_cleanup(client_id: UUID, owner: OwnerCtx, request: Request) -> None:
    """The daily cleanup may go on for a client that was restored: what had to come back is back.
    From then on a file with no record is deleted again, as before."""
    async with request.app.state.platform.engine().begin() as conn:
        # the mark starts again from the database's own, whatever it is
        done = await conn.execute(
            text(
                "update platform.client_copies set held_since = null, mark = 0"
                " where client_id = :c and held_since is not null returning 1"
            ),
            {"c": client_id},
        )
        if done.first() is None:
            raise Conflict("Its cleanup isn't stopped")
        await client_log.add(conn, client_id, "cleanup_allowed", owner.owner_id)
