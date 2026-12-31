"""Client registry (S1-04): one row per client in platform.clients."""

import re
from collections.abc import Mapping
from dataclasses import dataclass, fields
from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

Stage = Literal["rehearsal", "releasing", "live"]

SLUG = r"^[a-z0-9](?:[a-z0-9-]{0,38}[a-z0-9])?$"
"""What a client's slug looks like, at most `clients.SLUG_MAX` long."""
_slug = re.compile(SLUG)


def is_slug(name: str) -> bool:
    """Whether a client can have this name; no need to ask the registry about any other."""
    return _slug.fullmatch(name) is not None


# `by` picks one of these fixed queries, so it never reaches the SQL as text.
# citext's case-insensitive `=` lives in schema `extensions`; when that schema is not on the
# search_path a plain `=` silently falls back to case-sensitive text equality, so name it.
_QUERIES = {
    "id": text("select * from platform.clients where id = :value"),
    "slug": text("select * from platform.clients where slug = :value"),
    "workspace_code": text(
        "select * from platform.clients where workspace_code"
        " operator(extensions.=) cast(:value as extensions.citext)"
    ),
}


@dataclass(frozen=True)
class Client:
    id: UUID
    slug: str
    name: str
    workspace_code: str
    template_key: str
    status: str
    supabase_ref: str | None
    operaton_url: str | None
    railway_service_id: str | None
    bucket: str | None
    secrets: bytes | None  # sealed; open with zm_api.secrets.unseal
    created_by: UUID | None
    created_at: datetime
    updated_at: datetime
    stage: Stage = "live"
    """issue 358: `rehearsal` (test users, no invite links), `releasing` (the purge runs; the worker
    skips it), `live`."""
    upload_limit_mb: int | None = None
    """Issue 752: the biggest file its Supabase project takes, as the worker last read it."""
    storage_plan: str | None = None
    """The Supabase plan that decides it, e.g. `free` or `pro`."""


def from_row(row: Mapping[str, Any]) -> "Client":
    """A Client from a `select *` row, ignoring columns it doesn't know: a migration that adds one
    runs while the previous release still serves (Railway preDeploy)."""
    return Client(**{f.name: row[f.name] for f in fields(Client) if f.name in row})


async def get_client(
    conn: AsyncConnection,
    by: Literal["id", "slug", "workspace_code"],
    value: UUID | str,
) -> Client | None:
    """workspace_code matches case-insensitively (citext)."""
    row = (await conn.execute(_QUERIES[by], {"value": value})).mappings().one_or_none()
    return from_row(row) if row else None


async def ready_clients(conn: AsyncConnection) -> list[Client]:
    """Every client whose vault is ready, by slug (the worker's per-client loops walk them). A
    client being released (issue 358) isn't: nothing new starts while the purge runs."""
    rows = await conn.execute(
        text(
            "select * from platform.clients where status = 'ready' and stage <> 'releasing'"
            " order by slug"
        )
    )
    return [from_row(r) for r in rows.mappings()]
