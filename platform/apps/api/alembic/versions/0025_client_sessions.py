"""From when a client's sign-ins count (issue 701): a restored database no longer knows who was
signed out since, so every access token from before the move is refused.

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


def upgrade() -> None:
    op.execute("alter table platform.clients add column sessions_from timestamptz")


def downgrade() -> None:
    op.execute("alter table platform.clients drop column sessions_from")
