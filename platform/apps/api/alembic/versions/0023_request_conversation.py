"""A change request is a conversation, about anything (issue 699): messages from both sides, a
question that waits for the client, a withdrawal, a kind for what the others don't cover, and the
name of who sent it. 0016 to 0022 are in other open changes: whichever merges later is chained after.

Revision ID: 0023
Revises: 0017
Create Date: 2027-01-03
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0023"
down_revision: str | None = "0017"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

UPGRADE = [
    "alter type platform.change_request_kind add value if not exists 'other'",
    "alter type platform.change_request_status add value if not exists 'waiting'",
    "alter type platform.change_request_status add value if not exists 'withdrawn'",
    # the person is in the client's own database, which the queue doesn't read
    "alter table platform.change_requests add column submitted_name text",
    """
        create table platform.change_request_messages (
            id         bigint generated always as identity primary key,
            request_id uuid not null references platform.change_requests (id) on delete cascade,
            side       text not null check (side in ('client', 'us')),
            author_id  uuid not null,  -- app.users.id of the client's, or platform.owners.id
            author     text not null,
            body       text not null,
            asks       boolean not null default false,
            created_at timestamptz not null default now()
        )
    """,
    "create index on platform.change_request_messages (request_id, id)",
]

# Postgres can't drop an enum's value: they stay, unused
DOWNGRADE = [
    "drop table platform.change_request_messages",
    "alter table platform.change_requests drop column submitted_name",
    "delete from platform.change_requests where kind::text = 'other'",
    "update platform.change_requests set status = 'submitted' where status::text = 'waiting'",
    "update platform.change_requests set status = 'rejected' where status::text = 'withdrawn'",
]


def upgrade() -> None:
    for statement in UPGRADE:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWNGRADE:
        op.execute(statement)
