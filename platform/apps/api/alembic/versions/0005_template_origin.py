"""Templates saved from a client's release (S3-29, #227): `origin` tells them from disk ones.

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-06
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0005"
down_revision: str | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


# asyncpg runs one statement per execute, so each is its own string.
UPGRADE = [
    """
        -- 'disk' rows are synced from packages/templates; 'client' rows are an owner's saved
        -- release and are never touched by the sync.
        alter table platform.templates
            add column origin text not null default 'disk'
                check (origin in ('disk', 'client')),
            add column source_client text,
            add column source_version int,
            add column created_by uuid references platform.owners (id)
    """,
]

DOWNGRADE = [
    """
        delete from platform.templates where origin = 'client'
    """,
    """
        alter table platform.templates
            drop column created_by,
            drop column source_version,
            drop column source_client,
            drop column origin
    """,
]


def upgrade() -> None:
    for statement in UPGRADE:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWNGRADE:
        op.execute(statement)
