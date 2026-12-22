"""The checks a person let a release through with (issue 539): a list of `{step, rule, title,
summary, problems, reason, by, by_name, passed_at}`, `step` being `publish` or `release` (to the
client). Empty for a release older than this column.

Revision ID: 0012
Revises: 0011
Create Date: 2026-12-22
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0012"
down_revision: str | None = "0011"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("alter table platform.releases add column checks_passed jsonb not null default '[]'")


def downgrade() -> None:
    op.execute("alter table platform.releases drop column checks_passed")
