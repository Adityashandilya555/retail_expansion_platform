"""A live client's change is tried on a copy first (issue 748): the copy, which is a client of its
own in rehearsal, what was tried on it, and, on a release, who tried it or why nobody did.

0023 is in another open change: whichever merges later is chained after the other.

Revision ID: 0025
Revises: 0024
Create Date: 2027-01-03
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0025"
down_revision: str | None = "0024"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

UPGRADE = [
    """
        create table platform.client_trials (
            id           uuid primary key default gen_random_uuid(),
            -- null once the client is gone: the copy still has to be removed
            client_id    uuid references platform.clients (id) on delete set null,
            -- null once the copy is gone
            copy_id      uuid unique references platform.clients (id) on delete set null,
            lists        boolean not null,
            started_by   uuid references platform.owners (id) on delete set null,
            created_at   timestamptz not null default now(),
            ready_at     timestamptz,
            tried_sha256  text,        -- the draft that was published on the copy last
            tried_version int,         -- as this version of the copy
            tried_by      text,
            tried_at      timestamptz,
            keep         boolean not null default false,
            over_at      timestamptz,  -- the worker removes the copy from then on
            why_over     text
        )
    """,
    "create unique index on platform.client_trials (client_id) where over_at is null",
    "alter table platform.releases add column tried_by text",
    "alter table platform.releases add column tried_at timestamptz",
    "alter table platform.releases add column urgent_reason text",
]
DOWNGRADE = [
    "alter table platform.releases drop column urgent_reason",
    "alter table platform.releases drop column tried_at",
    "alter table platform.releases drop column tried_by",
    "drop table platform.client_trials",
]


def upgrade() -> None:
    for statement in UPGRADE:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWNGRADE:
        op.execute(statement)
