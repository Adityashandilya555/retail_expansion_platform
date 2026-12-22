"""A case fact may end `rejected` (issue 552): `app.wh_v1_cases` tells it from `closed`.

Revision ID: 0014
Revises: 0010
Create Date: 2026-12-22
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0014"
down_revision: str | None = "0010"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("alter table wh.cases drop constraint cases_end_state_check")
    op.execute(
        "alter table wh.cases add constraint cases_end_state_check"
        " check (end_state in ('completed', 'rejected', 'closed'))"
    )


def downgrade() -> None:
    op.execute("update wh.cases set end_state = 'closed' where end_state = 'rejected'")
    op.execute("alter table wh.cases drop constraint cases_end_state_check")
    op.execute(
        "alter table wh.cases add constraint cases_end_state_check"
        " check (end_state in ('completed', 'closed'))"
    )
