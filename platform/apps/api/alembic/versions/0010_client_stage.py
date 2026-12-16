"""Client stage (#358): a new client is a `rehearsal` (its people are test users with one test
password, no invite links), `releasing` while the purge runs (the worker leaves it alone), then
`live`. Every client that exists before this migration is already live.

Revision ID: 0010
Revises: 0009
Create Date: 2026-12-16
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0010"
down_revision: str | None = "0009"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


UPGRADE = [
    "create type platform.client_stage as enum ('rehearsal', 'releasing', 'live')",
    # added as live, so every existing row is; only then does a new row default to rehearsal
    "alter table platform.clients add column stage platform.client_stage not null default 'live'",
    "alter table platform.clients alter column stage set default 'rehearsal'",
]
DOWNGRADE = [
    "alter table platform.clients drop column stage",
    "drop type platform.client_stage",
]


def upgrade() -> None:
    for statement in UPGRADE:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWNGRADE:
        op.execute(statement)
