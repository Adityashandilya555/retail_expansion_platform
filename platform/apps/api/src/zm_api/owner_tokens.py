"""Owner personal access tokens (S3-05, #179): `Authorization: Bearer zmpat_…` on `/mcp`.

A token is `zmpat_` and 32 random bytes; `platform.owner_tokens` keeps only its sha256, so a
leaked table can't be replayed. It works until revoked, for an active owner only. `zm-api owners
token` makes, lists (`--list`) and revokes (`--revoke <id or id prefix>`) them; the console's AI
assistants page (#181) will too.
"""

import hashlib
import secrets
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

PREFIX = "zmpat_"
MIN_ID_PREFIX = 8
"""`revoke` takes at least this much of a token's id: an empty one would match every id."""


@dataclass(frozen=True)
class TokenOwner:
    owner_id: UUID
    email: str
    token_id: UUID | None = None


@dataclass(frozen=True)
class Listed:
    id: UUID
    name: str
    created_at: datetime
    last_used_at: datetime | None


def _sha(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


async def create(conn: AsyncConnection, email: str, name: str) -> str | None:
    """A new token for the active owner with `email`, shown only now; None without one."""
    raw = PREFIX + secrets.token_urlsafe(32)
    made = await conn.execute(
        text(
            "insert into platform.owner_tokens (owner_id, name, token_hash)"
            " select id, :name, :hash from platform.owners"
            " where email operator(extensions.=) cast(:email as extensions.citext)"
            " and status = 'active' returning id"
        ),
        {"name": name, "hash": _sha(raw), "email": email},
    )
    return raw if made.one_or_none() else None


async def verify(conn: AsyncConnection, raw: str) -> TokenOwner | None:
    """The owner a live token belongs to; None for anything else. Its use is noted at most once a
    minute, so a busy assistant doesn't write (and queue on the row) on every request."""
    if not raw.startswith(PREFIX):
        return None
    row = (
        await conn.execute(
            text(
                "select t.id, o.id, o.email::text from platform.owner_tokens t"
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
    return TokenOwner(row[1], row[2], row[0])


async def listed(conn: AsyncConnection, email: str) -> list[Listed] | None:
    """The live tokens of the owner with `email`, newest first; None when no owner has it."""
    rows = (
        await conn.execute(
            text(
                "select t.id, t.name, t.created_at, t.last_used_at from platform.owners o"
                " left join platform.owner_tokens t on t.owner_id = o.id and t.revoked_at is null"
                " where o.email operator(extensions.=) cast(:email as extensions.citext)"
                " order by t.created_at desc"
            ),
            {"email": email},
        )
    ).all()
    return [Listed(*r) for r in rows if r[0] is not None] if rows else None


async def revoke(conn: AsyncConnection, email: str, token: str) -> list[UUID]:
    """Revoke the live token of the owner with `email` whose id is `token` or starts with it
    (MIN_ID_PREFIX characters at least); `/mcp` refuses it from the next request. Answers what
    matched: nothing is revoked unless exactly one did."""
    if len(token) < MIN_ID_PREFIX:
        return []
    live = await listed(conn, email) or []
    found = [t.id for t in live if str(t.id).startswith(token.lower())]
    if len(found) == 1:
        await conn.execute(
            text("update platform.owner_tokens set revoked_at = now() where id = :id"),
            {"id": found[0]},
        )
    return found
