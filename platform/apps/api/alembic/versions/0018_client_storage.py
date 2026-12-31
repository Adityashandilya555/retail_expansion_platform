"""A client's storage (issue 752): how big one upload may be on its Supabase project and the plan
that decides it, on its registry row, so a draft can be checked against them; what Publish asks the
worker for; and how much its files take.

Revision ID: 0018
Revises: 0015
Create Date: 2026-12-31
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0018"
# 0016 and 0017 are in open pull requests: whichever merges later chains after the other
down_revision: str | None = "0015"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

UPGRADE = [
    # null: a local client, or one the worker hasn't read yet
    "alter table platform.clients add column upload_limit_mb int, add column storage_plan text",
    """
    create table platform.client_storage (
        client_id uuid primary key references platform.clients (id) on delete cascade,
        wanted_mb int,             -- a Publish waits for uploads this big; null: none does
        wanted_at timestamptz,
        refused_mb int,            -- what the plan didn't allow when last asked
        problem text,              -- why the last asking had no answer
        used_bytes bigint,
        growth_bytes_30d bigint,
        measured_at timestamptz
    )
    """,
    "create index on platform.client_storage (wanted_at) where wanted_mb is not null",
]
DOWNGRADE = [
    "drop table platform.client_storage",
    "alter table platform.clients drop column upload_limit_mb, drop column storage_plan",
]


def upgrade() -> None:
    for statement in UPGRADE:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWNGRADE:
        op.execute(statement)
