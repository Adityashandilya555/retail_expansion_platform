"""The sign-up page's logos: the brands we work with and the technologies we use, kept in the owner
console (`zm_api.signup_page`). Starts with the technologies the platform runs on, from
`../signup_logos` (drawings: Simple Icons, CC0; the names and logos belong to their owners).

Revision ID: 0015
Revises: 0014
Create Date: 2026-12-28
"""

import hashlib
from collections.abc import Sequence
from pathlib import Path

import sqlalchemy as sa
from alembic import op

revision: str = "0015"
down_revision: str | None = "0014"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

LOGOS = Path(__file__).resolve().parents[1] / "signup_logos"
TECHNOLOGIES = (
    *("Claude", "Supabase", "Railway", "Vercel", "GitHub", "Resend", "Sentry", "PostgreSQL"),
    *("Docker", "FastAPI", "React", "MCP"),
)


def upgrade() -> None:
    op.execute(
        """
        create table platform.signup_logos (
            id bigint generated always as identity primary key,
            kind text not null check (kind in ('brands', 'technologies')),
            name text not null check (name <> ''),
            file text not null,
            data bytea not null
        )
        """
    )
    op.execute("create unique index signup_logos_name on platform.signup_logos (kind, lower(name))")
    op.execute("create index signup_logos_file on platform.signup_logos (file)")
    add = sa.text(
        "insert into platform.signup_logos (kind, name, file, data)"
        " values ('technologies', :name, :file, :data)"
    )
    for name in TECHNOLOGIES:
        data = (LOGOS / f"{name}.svg").read_bytes()
        file = f"logo-{hashlib.sha256(data).hexdigest()[:12]}.svg"
        op.get_bind().execute(add, {"name": name, "file": file, "data": data})


def downgrade() -> None:
    op.execute("drop table platform.signup_logos")
