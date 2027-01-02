"""What the nightly copies need to remember (issue 701), and that a client's database went back in
time: until a person allows it, nothing of that client is cleaned up.

0023 is in #871: whichever merges later is chained after the other.

Revision ID: 0024
Revises: 0022
Create Date: 2027-01-03
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0024"
down_revision: str | None = "0022"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

UPGRADE = [
    "alter table platform.client_copies add column braked_at timestamptz",
    "alter table platform.client_copies add column told_at timestamptz",
    # the newest mark written into the client's own database; an older one there: it was restored
    "alter table platform.client_copies add column mark bigint not null default 0",
    "alter table platform.client_copies add column held_since timestamptz",
    """
        create table platform.own_copy (
            id      int primary key default 1 check (id = 1),
            dump_at timestamptz,
            error   text,
            told_at timestamptz
        )
    """,
    "insert into platform.own_copy default values",
]
DOWNGRADE = [
    "drop table platform.own_copy",
    "alter table platform.client_copies drop column held_since",
    "alter table platform.client_copies drop column mark",
    "alter table platform.client_copies drop column told_at",
    "alter table platform.client_copies drop column braked_at",
]


def upgrade() -> None:
    for statement in UPGRADE:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWNGRADE:
        op.execute(statement)
