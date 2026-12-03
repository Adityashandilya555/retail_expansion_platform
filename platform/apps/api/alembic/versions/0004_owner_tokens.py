"""Owner personal access tokens (S3-05, #179): how an outside assistant signs in to `/mcp`.

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-01
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0004"
down_revision: str | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


# asyncpg runs one statement per execute, so each is its own string.
UPGRADE = [
    """
        -- Only the sha256 of a token is stored; the token itself is shown once, when made.
        create table platform.owner_tokens (
            id           uuid primary key default gen_random_uuid(),
            owner_id     uuid not null references platform.owners (id) on delete cascade,
            name         text not null,
            token_hash   text not null unique,
            created_at   timestamptz not null default now(),
            last_used_at timestamptz,
            revoked_at   timestamptz
        )
    """,
    """
        create index on platform.owner_tokens (owner_id)
    """,
]

DOWNGRADE = ["drop table platform.owner_tokens"]


def upgrade() -> None:
    for statement in UPGRADE:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWNGRADE:
        op.execute(statement)
