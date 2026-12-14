"""A client admin's personal tokens for their own assistant: `Authorization: Bearer zmcat_…` on
`/app/mcp` (`zm_api.client_mcp`).

Like an owner's (`zm_api.owner_tokens`): 32 random bytes, only their sha256 kept, shown once,
valid until revoked. A token is one person's in one client, and works only while they are an
active client admin there (`client_mcp` checks that in the client's database on every request).
"""

import logging
import secrets
from dataclasses import dataclass
from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, ConfigDict, StringConstraints
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from zm_api.context import ClientCtx, UserId, client_context
from zm_api.errors import Conflict, NotFound
from zm_api.owner_tokens import _sha
from zm_api.people import client_admin

PREFIX = "zmcat_"
MAX_LIVE = 10
"""Live tokens one admin may hold; past it, revoke one first (409)."""
_log = logging.getLogger("zm_api.client_tokens")
_COLUMNS = "id, name, created_at, last_used_at"


@dataclass(frozen=True)
class TokenAdmin:
    token_id: UUID
    client_id: UUID
    user_id: UUID


class ClientTokenIn(BaseModel):
    model_config = ConfigDict(extra="forbid", use_attribute_docstrings=True)

    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]
    """What it's for, e.g. "Claude on my laptop"."""


class ClientTokenOut(BaseModel):
    id: UUID
    name: str
    created_at: datetime
    last_used_at: datetime | None


class NewClientToken(ClientTokenOut):
    model_config = ConfigDict(use_attribute_docstrings=True)

    token: str
    """Shown only in this answer: only its sha256 is kept."""


async def verify(conn: AsyncConnection, raw: str) -> TokenAdmin | None:
    """Whose live token this is; None for anything else. Its use is noted at most once a minute."""
    if not raw.startswith(PREFIX):
        return None
    row = (
        await conn.execute(
            text(
                "select id, client_id, user_id from platform.client_tokens"
                " where token_hash = :hash and revoked_at is null"
            ),
            {"hash": _sha(raw)},
        )
    ).one_or_none()
    if row is None:
        return None
    await conn.execute(
        text(
            "update platform.client_tokens set last_used_at = now() where id = :id"
            " and (last_used_at is null or last_used_at < now() - interval '1 minute')"
        ),
        {"id": row[0]},
    )
    return TokenAdmin(*row)


# --- API: /app/admin/assistant-tokens, each admin's own -------------------------------------------

routes = APIRouter(
    prefix="/app/admin", tags=["app"], dependencies=[Depends(client_context), Depends(client_admin)]
)
_MINE = "client_id = :c and user_id = :u and revoked_at is null"


@routes.get("/assistant-tokens")
async def list_tokens(ctx: ClientCtx, uid: UserId, request: Request) -> list[ClientTokenOut]:
    """The calling admin's tokens that aren't revoked, newest first."""
    async with request.app.state.platform.engine().connect() as conn:
        rows = await conn.execute(
            text(
                f"select {_COLUMNS} from platform.client_tokens where {_MINE}"
                " order by created_at desc"
            ),
            {"c": ctx.client.id, "u": uid},
        )
    return [ClientTokenOut(**r) for r in rows.mappings()]


@routes.post("/assistant-tokens", status_code=201)
async def create_token(
    body: ClientTokenIn, ctx: ClientCtx, uid: UserId, request: Request, response: Response
) -> NewClientToken:
    """A new token for `/app/mcp`; `token` is in this answer only. 409 once the admin holds 10."""
    response.headers["Cache-Control"] = "no-store"
    mine = {"c": ctx.client.id, "u": uid}
    raw = PREFIX + secrets.token_urlsafe(32)
    async with request.app.state.platform.engine().begin() as conn:
        # creates at the same moment count one after another
        await conn.execute(text("select pg_advisory_xact_lock(hashtext(:u))"), {"u": str(uid)})
        held = await conn.execute(
            text(f"select count(*) from platform.client_tokens where {_MINE}"), mine
        )
        if held.scalar_one() >= MAX_LIVE:
            raise Conflict(f"You have {MAX_LIVE} tokens; revoke one you no longer use first")
        row = await conn.execute(
            text(
                "insert into platform.client_tokens (client_id, user_id, name, token_hash)"
                f" values (:c, :u, :name, :hash) returning {_COLUMNS}"
            ),
            {**mine, "name": body.name, "hash": _sha(raw)},
        )
        made = NewClientToken(**row.mappings().one(), token=raw)
    _log.info("client token created", extra={"client": ctx.client.slug, "token_id": str(made.id)})
    return made


@routes.delete("/assistant-tokens/{token_id}", status_code=204)
async def revoke_token(token_id: UUID, ctx: ClientCtx, uid: UserId, request: Request) -> None:
    """Revoke one of the calling admin's tokens; `/app/mcp` refuses it from now on. 404 for
    anyone else's, or one already revoked."""
    async with request.app.state.platform.engine().begin() as conn:
        done = await conn.execute(
            text(
                f"update platform.client_tokens set revoked_at = now() where id = :id and {_MINE}"
            ),
            {"id": token_id, "c": ctx.client.id, "u": uid},
        )
    if done.rowcount != 1:
        raise NotFound("No such token")
    _log.info("client token revoked", extra={"client": ctx.client.slug, "token_id": str(token_id)})
