"""Owner personal access tokens (S3-05, #179): `Authorization: Bearer zmpat_…` on `/mcp`.

A token is `zmpat_` and 32 random bytes; `platform.owner_tokens` keeps only its sha256, so a
leaked table can't be replayed. It works until revoked, for an active owner only. `zm-api owners
token` makes one; the console's AI assistants page (#181) will list and revoke them.
"""

import hashlib
import secrets
from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

PREFIX = "zmpat_"


@dataclass(frozen=True)
class TokenOwner:
    owner_id: UUID
    email: str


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
    """The owner a live token belongs to, noting its use; None for anything else."""
    if not raw.startswith(PREFIX):
        return None
    row = (
        await conn.execute(
            text(
                "update platform.owner_tokens t set last_used_at = now()"
                " from platform.owners o where t.token_hash = :hash and t.revoked_at is null"
                " and o.id = t.owner_id and o.status = 'active'"
                " returning o.id, o.email::text"
            ),
            {"hash": _sha(raw)},
        )
    ).one_or_none()
    return TokenOwner(row[0], row[1]) if row else None
