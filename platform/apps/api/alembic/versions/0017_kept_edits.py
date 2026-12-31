"""Whether a rejected change request's edits stayed in the draft (issue 700): the client's admin
then reads that part of it was used.

Revision ID: 0017
Revises: 0016
Create Date: 2026-12-31
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0017"
down_revision: str | None = "0016"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        "alter table platform.change_requests add column edits_kept boolean not null default false"
    )


def downgrade() -> None:
    op.execute("alter table platform.change_requests drop column edits_kept")
