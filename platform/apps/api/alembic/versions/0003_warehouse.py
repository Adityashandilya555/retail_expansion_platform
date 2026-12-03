"""Warehouse (S2-27, #50): every client's facts, copied by the worker's relay from `app.wh_v1_*`.

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-01
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


# asyncpg runs one statement per execute, so each is its own string.
UPGRADE = [
    "create schema if not exists wh",
    """
        -- which clients agreed to appear in the cross-client benchmarks; no row = no. Its own
        -- table, not a column on platform.clients: the running API reads that table with
        -- `select *` while preDeploy migrates, and a new column would break it mid-deploy
        create table wh.benchmark_consent (
            client_id  uuid primary key references platform.clients (id) on delete cascade,
            agreed_at  timestamptz not null default now()
        )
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
        -- cross-client benchmarks: only clients that opted in. No read role yet: owners query
        -- `wh` through the platform connection; a benchmarks-only role comes with its first reader
        create view wh.v_benchmarks_cases with (security_invoker = true) as
        select c.* from wh.cases c join wh.benchmark_consent k using (client_id)
    """,
    """
        create view wh.v_benchmarks_tasks with (security_invoker = true) as
        select t.* from wh.tasks t join wh.benchmark_consent k using (client_id)
    """,
]

DOWNGRADE = ["drop schema wh cascade"]


def upgrade() -> None:
    for statement in UPGRADE:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWNGRADE:
        op.execute(statement)
