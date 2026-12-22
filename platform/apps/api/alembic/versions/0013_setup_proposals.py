"""What an assistant proposes while setting a client up (issue 559), and the right to create one.

Revision ID: 0013
Revises: 0010
Create Date: 2026-12-22

0011 and 0012 belong to branches that merge first: chain this one after them then.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0013"
down_revision: str | None = "0010"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


UPGRADE = [
    # Off for every token and signed-in assistant, old and new; only the console turns it on.
    """
        alter table platform.owner_tokens
            add column may_create_clients boolean not null default false
    """,
    """
        alter table platform.mcp_oauth_grants
            add column may_create_clients boolean not null default false
    """,
    """
        -- A client or a person an assistant proposed. Nothing reads it but the console and /mcp:
        -- the worker never sees a proposal. `payload` is emptied once it is decided, so a
        -- person's name and email stay here no longer than they wait.
        create table platform.setup_proposals (
            id          uuid primary key default gen_random_uuid(),
            kind        text not null check (kind in ('client', 'person')),
            client_id   uuid references platform.clients (id) on delete cascade,
            key         text not null,  -- the client's slug, or the person's email in lower case
            payload     jsonb not null,
            status      text not null default 'proposed'
                        check (status in ('proposed', 'confirmed', 'dismissed', 'replaced')),
            proposed_by uuid not null references platform.owners (id) on delete cascade,
            via         text not null,  -- the token's or assistant's name
            created_at  timestamptz not null default now(),
            decided_by  uuid references platform.owners (id) on delete set null,
            decided_at  timestamptz,
            check (kind = 'client' or client_id is not null)
        )
    """,
    """
        -- proposing the same client or person again replaces the one that waits
        create unique index setup_proposals_waiting on platform.setup_proposals
            (kind, client_id, key) nulls not distinct where status = 'proposed'
    """,
]

DOWNGRADE = [
    "drop table platform.setup_proposals",
    "alter table platform.mcp_oauth_grants drop column may_create_clients",
    "alter table platform.owner_tokens drop column may_create_clients",
]


def upgrade() -> None:
    for statement in UPGRADE:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWNGRADE:
        op.execute(statement)
