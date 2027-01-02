"""A second step at an owner's sign-in (issue 727): the sealed secret their authenticator app has,
the last code it gave (each works once), and recovery codes, of which only the hash is kept.

Revision ID: 0021
Revises: 0020
Create Date: 2027-01-03
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0021"
down_revision: str | None = "0020"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

UPGRADE = [
    "alter table platform.owners add column step_secret bytea",
    "alter table platform.owners add column step_last bigint not null default 0",
    """
        create table platform.owner_recovery_codes (
            owner_id  uuid not null references platform.owners (id) on delete cascade,
            code_hash text not null,
            primary key (owner_id, code_hash)
        )
    """,
]
DOWNGRADE = [
    "drop table platform.owner_recovery_codes",
    "alter table platform.owners drop column step_last",
    "alter table platform.owners drop column step_secret",
]


def upgrade() -> None:
    for statement in UPGRADE:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWNGRADE:
        op.execute(statement)
