"""MCP sign-in with OAuth 2.1 (S3-06): connectors (claude.ai, ChatGPT) an owner approved.

Revision ID: 0007
Revises: 0006
Create Date: 2026-12-09
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0007"
down_revision: str | None = "0006"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


# asyncpg runs one statement per execute, so each is its own string.
UPGRADE = [
    """
        -- An assistant that registered itself (RFC 7591). Public clients only: no secret.
        create table platform.mcp_oauth_clients (
            id            uuid primary key default gen_random_uuid(),
            name          text not null,
            redirect_uris text[] not null,
            created_at    timestamptz not null default now()
        )
    """,
    """
        -- An owner's approval of one assistant; revoking it ends every token it issued.
        create table platform.mcp_oauth_grants (
            id           uuid primary key default gen_random_uuid(),
            client_id    uuid not null references platform.mcp_oauth_clients (id) on delete cascade,
            owner_id     uuid not null references platform.owners (id) on delete cascade,
            created_at   timestamptz not null default now(),
            approved_at  timestamptz not null default now(),
            last_used_at timestamptz,
            revoked_at   timestamptz
        )
    """,
    """
        create unique index mcp_oauth_grants_live on platform.mcp_oauth_grants (client_id, owner_id)
        where revoked_at is null
    """,
    """
        create index on platform.mcp_oauth_grants (owner_id)
    """,
    """
        -- Codes, access and refresh tokens of a grant; only their sha256 is stored. A code or a
        -- refresh token is used once (used_at); a second use revokes the grant.
        create table platform.mcp_oauth_tokens (
            token_hash     text primary key,
            grant_id       uuid not null
                           references platform.mcp_oauth_grants (id) on delete cascade,
            kind           text not null check (kind in ('code', 'access', 'refresh')),
            redirect_uri   text,
            code_challenge text,
            created_at     timestamptz not null default now(),
            expires_at     timestamptz not null,
            used_at        timestamptz
        )
    """,
    """
        create index on platform.mcp_oauth_tokens (grant_id)
    """,
    """
        create index on platform.mcp_oauth_tokens (expires_at)
    """,
]

DOWNGRADE = [
    "drop table platform.mcp_oauth_tokens",
    "drop table platform.mcp_oauth_grants",
    "drop table platform.mcp_oauth_clients",
]


def upgrade() -> None:
    for statement in UPGRADE:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWNGRADE:
        op.execute(statement)
