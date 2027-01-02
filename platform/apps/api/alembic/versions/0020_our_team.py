"""Our own accounts (issue 727): links an owner invites a colleague or sets a new password with,
mail to owners, when each last signed in, and from when a sign-in counts.

0016 to 0019 are in other open changes: whichever merges later is chained after this one.

Revision ID: 0020
Revises: 0015
Create Date: 2027-01-03
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0020"
down_revision: str | None = "0015"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

UPGRADE = [
    # an invited owner has no password yet; a status that isn't one of these would open nothing
    "alter table platform.owners alter column password_hash drop not null",
    "alter table platform.owners add constraint owners_status"
    " check (status in ('active', 'invited', 'suspended')) not valid",
    "alter table platform.owners add column last_sign_in_at timestamptz",
    # a token made before this is refused: switched off, signed out everywhere, a new password
    "alter table platform.owners add column sessions_from timestamptz",
    """
        create table platform.owner_links (
            id         uuid primary key default gen_random_uuid(),
            owner_id   uuid not null references platform.owners (id) on delete cascade,
            kind       text not null check (kind in ('invite', 'password')),
            token_hash text not null unique,
            made_by    uuid references platform.owners (id) on delete set null,  -- null: themselves
            created_at timestamptz not null default now(),
            expires_at timestamptz not null,
            unique (owner_id)  -- a newer link takes the older one's place
        )
    """,
    """
        create table platform.owner_mail (
            id         uuid primary key default gen_random_uuid(),
            owner_id   uuid not null references platform.owners (id) on delete cascade,
            kind       text not null,
            sealed     bytea,  -- a link's token until it is sent
            detail     jsonb not null default '{}',
            created_at timestamptz not null default now(),
            sent_at    timestamptz,
            send_error text
        )
    """,
    "create index on platform.owner_mail (created_at) where sent_at is null",
]
DOWNGRADE = [
    "drop table platform.owner_mail",
    "drop table platform.owner_links",
    "alter table platform.owners drop column sessions_from",
    "alter table platform.owners drop column last_sign_in_at",
    "alter table platform.owners drop constraint owners_status",
    "delete from platform.owners where password_hash is null",
    "alter table platform.owners alter column password_hash set not null",
]


def upgrade() -> None:
    for statement in UPGRADE:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWNGRADE:
        op.execute(statement)
