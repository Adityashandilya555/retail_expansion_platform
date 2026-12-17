"""Client lifecycle from the owner console: revoke (access off, every byte kept) and delete
(the worker removes the client's Railway service, Supabase project and registry row).

Revision ID: 0009
Revises: 0008
Create Date: 2026-12-15
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0009"
down_revision: str | None = "0008"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


UPGRADE = [
    # access off until the owner resumes it; data, engine and vault stay as they are
    "alter type platform.client_status add value if not exists 'revoked'",
    # queued for the worker's `delete` step, which removes the row last
    "alter type platform.client_status add value if not exists 'deleting'",
]
# Postgres can't drop an enum value: the rows go back to the closest older status instead.
DOWNGRADE = [
    "update platform.clients set status = 'suspended'"
    " where status::text in ('revoked', 'deleting')",
    "delete from platform.provisioning_steps where step = 'delete'",
]


def upgrade() -> None:
    for statement in UPGRADE:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWNGRADE:
        op.execute(statement)
