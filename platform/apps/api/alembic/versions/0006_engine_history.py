"""Engine history size readings (S3-60, #259): what `zm-worker history-size` measures per client.

Platform readings, not client data: sizes and row counts only, never a row of the vault. The
owner console's client page shows the newest; the rest are the numbers the retention decision
(amending D7) is made from.

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-07
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0006"
down_revision: str | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


# asyncpg runs one statement per execute, so each is its own string.
UPGRADE = [
    """
        -- One row per client per daily pass. Bytes are pg_total_relation_size (tables with
        -- their indexes and TOAST). growth_bytes_30d estimates what the act_hi_* tables grew
        -- in 30 days from the rows added in that window; null when no row count was readable.
        -- disk_* come from the Supabase Management API; null when unknown (a local client).
        create table platform.engine_history (
            id               bigint generated always as identity primary key,
            client_id        uuid not null references platform.clients (id) on delete cascade,
            measured_at      timestamptz not null default now(),
            operaton_bytes   bigint not null,
            history_bytes    bigint not null,
            database_bytes   bigint not null,
            rows_30d         bigint,
            growth_bytes_30d bigint,
            disk_bytes       bigint,
            disk_used_bytes  bigint,
            largest          jsonb not null default '[]'
        )
    """,
    """
        create index on platform.engine_history (client_id, measured_at desc)
    """,
]

DOWNGRADE = ["drop table platform.engine_history"]


def upgrade() -> None:
    for statement in UPGRADE:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWNGRADE:
        op.execute(statement)
