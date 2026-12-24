"""Why a release went out without the sandbox engine's check (issue 531): the owner's reason on a
live client, or why the check couldn't run while in rehearsal. Null: it ran, or the release is
older than this column.

Revision ID: 0011
Revises: 0010
Create Date: 2026-12-22
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0011"
down_revision: str | None = "0010"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("alter table platform.releases add column engine_check_skipped text")


def downgrade() -> None:
    op.execute("alter table platform.releases drop column engine_check_skipped")
