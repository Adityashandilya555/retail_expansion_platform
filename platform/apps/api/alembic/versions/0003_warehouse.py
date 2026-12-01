"""Warehouse (S2-27, #50): every client's facts, copied by the worker's relay from `app.wh_v1_*`.

Revision ID: 0003_wh
Revises: 0002
Create Date: 2026-12-01
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0003_wh"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


# asyncpg runs one statement per execute, so each is its own string.
UPGRADE = [
    "create schema if not exists wh",
    """
        -- whether a client's facts may appear in the cross-client benchmarks (off until it agrees)
        alter table platform.clients add column share_benchmarks boolean not null default false
    """,
    """
        -- the columns of app.wh_v1_cases plus the client; one row per case
        create table wh.cases (
            client_id       uuid not null references platform.clients (id) on delete cascade,
            case_id         uuid not null,
            flow_key        text not null,
            release_version int not null,
            started_at      timestamptz not null,
            ended_at        timestamptz,
            end_state       text check (end_state in ('completed', 'closed')),
            current_stage   text,
            changed_at      timestamptz not null,
            primary key (client_id, case_id)
        )
    """,
    """
        -- the columns of app.wh_v1_tasks plus the client; one row per Operaton task
        create table wh.tasks (
            client_id       uuid not null references platform.clients (id) on delete cascade,
            task_id         text not null,
            case_id         uuid not null,
            task_def_key    text not null,
            stage           text,
            department      text,
            level           int,
            created_at      timestamptz not null,
            ended_at        timestamptz,
            duration_ms     bigint,
            outcome         text,
            send_back_count int not null,
            changed_at      timestamptz not null,
            primary key (client_id, task_id)
        )
    """,
    "create index on wh.tasks (client_id, case_id)",
    """
        -- per client and fact function, the newest `changed_at` copied so far
        create table wh.watermarks (
            client_id uuid not null references platform.clients (id) on delete cascade,
            view      text not null,
            last_at   timestamptz not null,
            primary key (client_id, view)
        )
    """,
    """
        -- cross-client benchmarks: only clients that opted in
        create view wh.v_benchmarks_cases as
        select c.* from wh.cases c join platform.clients k on k.id = c.client_id
        where k.share_benchmarks
    """,
    """
        create view wh.v_benchmarks_tasks as
        select t.* from wh.tasks t join platform.clients k on k.id = t.client_id
        where k.share_benchmarks
    """,
]

DOWNGRADE = [
    "drop schema wh cascade",
    "alter table platform.clients drop column share_benchmarks",
]


def upgrade() -> None:
    for statement in UPGRADE:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWNGRADE:
        op.execute(statement)
