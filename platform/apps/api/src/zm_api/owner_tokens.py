"""Owner personal access tokens (S3-05, #179): `Authorization: Bearer zmpat_…` on `/mcp`.

A token is `zmpat_` and 32 random bytes; `platform.owner_tokens` keeps only its sha256, so a
leaked table can't be replayed. It works until revoked, for an active owner only. An owner makes,
lists and revokes their own on the console's AI assistants page (#181): `GET/POST/DELETE
/owner/tokens`; `zm-api owners token` does the same from the command line (`--list`, `--revoke`).
"""

import hashlib
import logging
import secrets
from dataclasses import dataclass
from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import Request, Response
from pydantic import BaseModel, StringConstraints
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from zm_api.context import OwnerCtx, owner_router
from zm_api.errors import Conflict, NotFound, Unauthorized

PREFIX = "zmpat_"
MAX_LIVE = 20
"""Live tokens an owner may hold at once; past it, revoke one first (409)."""
MIN_ID_PREFIX = 8
"""`revoke` takes at least this much of a token's id: an empty one would match every id."""
_log = logging.getLogger("zm_api.owner_tokens")


@dataclass(frozen=True)
class TokenOwner:
    owner_id: UUID
    email: str
    token_id: UUID | None = None
    name: str = "an assistant"
    """The token's or signed-in assistant's name: who a proposal came through (issue 559)."""
    may_create_clients: bool = False
    """It may create a client without an owner confirming it; only the console turns it on."""


class OwnerTokenIn(BaseModel):
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]
    """What the token is for, e.g. "Claude Code"."""


class OwnerTokenOut(BaseModel):
    id: UUID
    name: str
    created_at: datetime
    last_used_at: datetime | None
    may_create_clients: bool = False
    """It may create a client without asking (issue 559); off until the owner turns it on."""


class MayCreateIn(BaseModel):
    may_create_clients: bool


class NewOwnerToken(OwnerTokenOut):
    token: str
    """Shown only in this answer: only its sha256 is kept."""


def _sha(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


_COLUMNS = "id, name, created_at, last_used_at, may_create_clients"


async def create(conn: AsyncConnection, owner_id: UUID, name: str) -> NewOwnerToken:
    """A new token for the owner; 401 once they are suspended or gone (a sign-in outlives that
    by up to 15 minutes), 409 once they hold MAX_LIVE live ones. Their row stays locked until the
    transaction ends, so creates at the same moment count one after another."""
    active = await conn.execute(
        text("select 1 from platform.owners where id = :owner and status = 'active' for update"),
        {"owner": owner_id},
    )
    if active.first() is None:
        raise Unauthorized("This owner isn't active")
    live = (
        await conn.execute(
            text(
                "select count(*) from platform.owner_tokens where owner_id = :owner"
                " and revoked_at is null"
            ),
            {"owner": owner_id},
        )
    ).scalar_one()
    if live >= MAX_LIVE:
        raise Conflict(f"You have {MAX_LIVE} live tokens; revoke one you no longer use first")
    raw = PREFIX + secrets.token_urlsafe(32)
    row = await conn.execute(
        text(
            "insert into platform.owner_tokens (owner_id, name, token_hash)"
            f" values (:owner, :name, :hash) returning {_COLUMNS}"
        ),
        {"owner": owner_id, "name": name, "hash": _sha(raw)},
    )
    made = NewOwnerToken(**row.mappings().one(), token=raw)
    _log.info("owner token created", extra={"owner": str(owner_id), "token_id": str(made.id)})
    return made


async def owner_by_email(conn: AsyncConnection, email: str) -> UUID | None:
    """The owner with `email`, suspended ones too, so their tokens can be listed and revoked (the
    CLI names owners by email; `create` refuses an inactive one)."""
    return (
        await conn.execute(
            text(
                "select id from platform.owners"
                " where email operator(extensions.=) cast(:email as extensions.citext)"
            ),
            {"email": email},
        )
    ).scalar_one_or_none()


async def verify(conn: AsyncConnection, raw: str) -> TokenOwner | None:
    """The owner a live token belongs to; None for anything else. Its use is noted at most once a
    minute, so a busy assistant doesn't write (and queue on the row) on every request."""
    if not raw.startswith(PREFIX):
        return None
    row = (
        await conn.execute(
            text(
                "select t.id, o.id, o.email::text, t.name, t.may_create_clients"
                " from platform.owner_tokens t"
                " join platform.owners o on o.id = t.owner_id"
                " where t.token_hash = :hash and t.revoked_at is null and o.status = 'active'"
            ),
            {"hash": _sha(raw)},
        )
    ).one_or_none()
    if row is None:
        return None
    await conn.execute(
        text(
            "update platform.owner_tokens set last_used_at = now() where id = :id"
            " and (last_used_at is null or last_used_at < now() - interval '1 minute')"
        ),
        {"id": row[0]},
    )
    return TokenOwner(row[1], row[2], row[0], row[3], row[4])


async def listed(conn: AsyncConnection, owner_id: UUID) -> list[OwnerTokenOut]:
    """The owner's live tokens, newest first."""
    rows = await conn.execute(
        text(
            f"select {_COLUMNS} from platform.owner_tokens where owner_id = :owner"
            " and revoked_at is null order by created_at desc"
        ),
        {"owner": owner_id},
    )
    return [OwnerTokenOut(**r) for r in rows.mappings()]


async def revoke(conn: AsyncConnection, owner_id: UUID, token: str) -> list[UUID]:
    """Revoke the owner's live token whose id is `token` or starts with it (MIN_ID_PREFIX
    characters at least); `/mcp` refuses it from the next request. Answers what matched: nothing
    is revoked unless exactly one did."""
    if len(token) < MIN_ID_PREFIX:
        return []
    found = [t.id for t in await listed(conn, owner_id) if str(t.id).startswith(token.lower())]
    if len(found) == 1:
        await conn.execute(
            text("update platform.owner_tokens set revoked_at = now() where id = :id"),
            {"id": found[0]},
        )
        _log.info("owner token revoked", extra={"owner": str(owner_id), "token_id": str(found[0])})
    return found


# --- API: /owner/tokens, each owner's own --------------------------------------------------------

routes = owner_router()


@routes.get("/tokens")
async def list_tokens(request: Request, owner: OwnerCtx) -> list[OwnerTokenOut]:
    """The calling owner's tokens that aren't revoked, newest first."""
    async with request.app.state.platform.engine().connect() as conn:
        return await listed(conn, owner.owner_id)


@routes.post("/tokens", status_code=201)
async def create_token(
    body: OwnerTokenIn, request: Request, response: Response, owner: OwnerCtx
) -> NewOwnerToken:
    """A new token for `/mcp`; `token` is in this answer only. 409 once the owner holds 20."""
    response.headers["Cache-Control"] = "no-store"
    async with request.app.state.platform.engine().begin() as conn:
        return await create(conn, owner.owner_id, body.name)


@routes.patch("/tokens/{token_id}", status_code=204)
async def set_token_right(
    token_id: UUID, body: MayCreateIn, request: Request, owner: OwnerCtx
) -> None:
    """Whether one of the calling owner's tokens may create clients without asking (issue 559).
    Only here, signed in to the console: a token can't reach this route. 404 for another owner's."""
    async with request.app.state.platform.engine().begin() as conn:
        found = await conn.execute(
            text(
                "update platform.owner_tokens set may_create_clients = :may"
                " where id = :id and owner_id = :owner and revoked_at is null returning id"
            ),
            {"may": body.may_create_clients, "id": token_id, "owner": owner.owner_id},
        )
        if found.first() is None:
            raise NotFound("No such token")
    _log.info(
        "owner token may%s create clients",
        "" if body.may_create_clients else " not",
        extra={"owner": str(owner.owner_id), "token_id": str(token_id)},
    )


@routes.delete("/tokens/{token_id}", status_code=204)
async def revoke_token(token_id: UUID, request: Request, owner: OwnerCtx) -> None:
    """Revoke one of the calling owner's tokens; `/mcp` refuses it from now on. 404 for another
    owner's, or one already revoked."""
    async with request.app.state.platform.engine().begin() as conn:
        if await revoke(conn, owner.owner_id, str(token_id)) != [token_id]:
            raise NotFound("No such token")
