"""Changed flows: a client admin draws a changed workflow on a private copy, alone or with their own
Claude, and sends it as a change request (`zm_api.flow_requests`, `zm_api.client_mcp`).

Revision ID: 0008
Revises: 0007
Create Date: 2026-12-14
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0008"
down_revision: str | None = "0007"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


# asyncpg runs one statement per execute, so each is its own string.
UPGRADE = [
    "alter type platform.change_request_kind add value if not exists 'change_flow'",
    """
        -- A client admin's personal tokens for their own assistant (`/app/mcp`). Only the sha256
        -- is stored; the token itself is shown once, when made.
        create table platform.client_tokens (
            id           uuid primary key default gen_random_uuid(),
            client_id    uuid not null references platform.clients (id) on delete cascade,
            user_id      uuid not null,  -- app.users.id in the client's own database
            name         text not null,
            token_hash   text not null unique,
            created_at   timestamptz not null default now(),
            last_used_at timestamptz,
            revoked_at   timestamptz
        )
    """,
    "create index on platform.client_tokens (client_id, user_id)",
    """
        -- What each client admin is changing, until they send it: their edits on top of a release.
        create table platform.flow_copies (
            client_id    uuid not null references platform.clients (id) on delete cascade,
            user_id      uuid not null,  -- app.users.id in the client's own database
            base_version int not null,   -- the release the edits are made on
            edits        jsonb not null default '[]',  -- [{summary, patch}], in order
            updated_at   timestamptz not null default now(),
            primary key (client_id, user_id)
        )
    """,
]

# Postgres can't drop an enum's value: it stays, unused
DOWNGRADE = [
    "drop table platform.flow_copies",
    "drop table platform.client_tokens",
    "delete from platform.change_requests where kind::text = 'change_flow'",
]


def upgrade() -> None:
    for statement in UPGRADE:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWNGRADE:
        op.execute(statement)
