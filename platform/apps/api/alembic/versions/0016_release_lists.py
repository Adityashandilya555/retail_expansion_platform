"""The data lists whose imported rows Release to client deletes (#736), kept on its `release` step
so that a retry does the same; empty keeps every list the client imported.

Revision ID: 0016
Revises: 0015
Create Date: 2026-12-31
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0016"
down_revision: str | None = "0015"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        "alter table platform.provisioning_steps"
        " add column delete_lists text[] not null default '{}'"
    )


def downgrade() -> None:
    op.execute("alter table platform.provisioning_steps drop column delete_lists")
