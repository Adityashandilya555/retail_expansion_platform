"""Deleting a client waits a week (issue 704), and what was done to a client keeps a name after the
client is gone: `client_log` links to nothing, so nothing deletes a line of it.

`client_copies` is what the nightly copy (issue 701) writes: without one, no client that was ever
live is removed for good.

Revision ID: 0022
Revises: 0021
Create Date: 2027-01-03
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0022"
down_revision: str | None = "0021"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

UPGRADE = [
    """
        create table platform.client_deletions (
            client_id  uuid primary key references platform.clients (id) on delete cascade,
            reason     text not null,
            by_name    text not null,
            asked_at   timestamptz not null default now(),
            due_at     timestamptz not null,
            paused     boolean not null,  -- by this, so a cancel lets it go on again
            warned_at  timestamptz,       -- the mail of the day before
            waits_for  text               -- why it is still there though it is due
        )
    """,
    """
        create table platform.client_copies (
            client_id uuid primary key references platform.clients (id) on delete cascade,
            files_at  timestamptz,
            dump_at   timestamptz,
            error     text
        )
    """,
    """
        create table platform.client_log (
            id        bigint generated always as identity primary key,
            at        timestamptz not null default now(),
            client_id uuid not null,  -- no reference: the line outlives the client
            name      text not null,
            slug      text not null,
            what      text not null,
            by_owner  uuid,           -- no reference, for the same reason; null: the platform
            by_name   text not null,
            detail    text
        )
    """,
    "create index on platform.client_log (client_id, id desc)",
    "create unique index on platform.client_log (client_id, detail) where what = 'published'",
    """
        create function platform.client_log_stays() returns trigger language plpgsql as $$
        begin
            raise exception 'platform.client_log is only added to';
        end $$
    """,
    """
        create trigger client_log_stays before update or delete on platform.client_log
        for each row execute function platform.client_log_stays()
    """,
]
DOWNGRADE = [
    "drop table platform.client_log",
    "drop function platform.client_log_stays()",
    "drop table platform.client_copies",
    "drop table platform.client_deletions",
]


def upgrade() -> None:
    for statement in UPGRADE:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWNGRADE:
        op.execute(statement)
