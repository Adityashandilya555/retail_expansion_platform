"""Pausing a client (issue 732): who, when and why, and how far the worker is with its cases. A
client that is paused already gets a row, or nothing could resume it.

Revision ID: 0019
Revises: 0015
"""

from alembic import op

revision: str = "0019"
down_revision: str | None = "0015"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        create table platform.client_pauses (
            id         bigint generated always as identity primary key,
            client_id  uuid not null references platform.clients (id) on delete cascade,
            reason     text not null,
            by_owner   uuid references platform.owners (id) on delete set null,
            at         timestamptz not null default now(),
            resumed_by uuid references platform.owners (id) on delete set null,
            resume_at  timestamptz,
            ended_at   timestamptz,
            total      int,
            done       int not null default 0,
            error      text
        )
    """)
    op.execute(
        "create unique index client_pauses_open on platform.client_pauses (client_id)"
        " where ended_at is null"
    )
    op.execute(
        "insert into platform.client_pauses (client_id, reason, at)"
        " select id, 'Paused before reasons were kept', updated_at"
        " from platform.clients where status = 'revoked'"
    )


def downgrade() -> None:
    op.execute("drop table platform.client_pauses")
