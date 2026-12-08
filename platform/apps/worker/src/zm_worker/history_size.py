"""Engine history size (S3-60, #259): measure how big each client's Operaton history is and how
fast it grows, so keeping everything (D7) stays a measured choice.

Per ready client, read-only in its vault as zm_api (the role the API and the relay use):
- the `operaton` schema's size and the whole database's (`pg_total_relation_size`: tables with
  their indexes and TOAST; `pg_database_size`);
- every `act_hi_*` table's size, its rows and the rows added in the last WINDOW (by its own time
  column: start, create, eval or event time). The rows are Postgres's own estimate
  (`pg_stat_user_tables.n_live_tup`, else `pg_class.reltuples`), never a `count(*)` over the whole
  table; the rows added in WINDOW are counted, one statement per table with only the time bound,
  so Operaton's time index answers it where the table has one (9 of the 18 tables, e.g.
  ACT_IDX_HI_DETAIL_TIME, ACT_IDX_HI_ACT_INST_START_END). A table zm_api can't read (or that
  times out) keeps its size and rows and has no count for WINDOW;
- the 30-day growth, estimated per table as size × rows added in WINDOW / rows;
Not in "history": the history's byte arrays (variable values, job and external task error
details, attachments) live in `act_ge_bytearray` with the runtime's and the repository's, so they
count in the `operaton` schema's size only. Telling them apart needs `TYPE_ = 3` (HISTORY), and
that column has no index: a daily scan of the largest table, which this job avoids. Small under
D5, where only routing variables reach the engine.
- the project's disk, from the Supabase Management API's disk utilization (cloud clients, with
  SUPABASE_ACCESS_TOKEN); unknown otherwise.
One row per client goes into `platform.engine_history`. Sizes and counts only: never a row of the
vault. Nothing here changes the history level, time-to-live or cleanup.

The worker runs it in its own thread (hourly check, a client measured at most once per DUE), so a
slow vault never holds up the reconciler; by hand:

    zm-worker history-size [--client SLUG]
"""

import argparse
import asyncio
import json
import logging
import os
import sys
from dataclasses import asdict, dataclass, field
from datetime import timedelta
from typing import Any

import httpx
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine
from sqlalchemy.pool import NullPool

from zm_api.context import PlatformRegistry, open_context
from zm_api.registry import Client, ready_clients

log = logging.getLogger("zm_worker.history_size")

SCHEMA = "operaton"
WINDOW = timedelta(days=30)
DUE = timedelta(hours=23)
"""The worker measures a client again once its newest reading is this old: daily, give or take."""
TOP = 5
"""The largest act_hi_* tables kept in a reading."""
VAULT_TIMEOUT = 120
"""Seconds one statement may take in a client's vault."""
TIME_COLUMNS = ("start_time_", "create_time_", "eval_time_", "time_", "timestamp_")
"""A history table's row time, in this order of preference (activiti.postgres.create.history.sql:
procinst/actinst/taskinst start_time_, varinst/incident create_time_, decinst eval_time_, detail
and comment time_, identitylink, op_log and job_log timestamp_)."""
MANAGEMENT_API = "https://api.supabase.com"


@dataclass
class HistoryTable:
    name: str
    bytes: int
    rows: int | None = None
    """Postgres's estimate (n_live_tup, else reltuples), never less than rows_30d."""
    rows_30d: int | None = None
    """Rows added in WINDOW; None when the table has no time column or couldn't be read."""

    @property
    def growth(self) -> int | None:
        if self.rows is None or self.rows_30d is None:
            return None
        return round(self.bytes * self.rows_30d / self.rows) if self.rows else 0


@dataclass
class Reading:
    operaton_bytes: int
    database_bytes: int
    tables: list[HistoryTable] = field(default_factory=list)
    """Every act_hi_* table, largest first."""
    disk_bytes: int | None = None
    disk_used_bytes: int | None = None

    @property
    def history_bytes(self) -> int:
        return sum(t.bytes for t in self.tables)

    @property
    def rows_30d(self) -> int | None:
        known = [t.rows_30d for t in self.tables if t.rows_30d is not None]
        return sum(known) if known else None

    @property
    def growth_bytes_30d(self) -> int | None:
        known = [g for t in self.tables if (g := t.growth) is not None]
        return sum(known) if known else None


def _ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


_SIZES = text(
    "select coalesce(sum(pg_total_relation_size(c.oid)), 0) as operaton_bytes,"
    " pg_database_size(current_database()) as database_bytes"
    " from pg_class c join pg_namespace n on n.oid = c.relnamespace"
    " where n.nspname = :schema and c.relkind in ('r', 'p', 'm')"
)
_TABLES = text(  # rows: the statistics' live rows, else the planner's (-1: never analyzed)
    "select c.relname as name, pg_total_relation_size(c.oid) as bytes,"
    " cast(coalesce(nullif(s.n_live_tup, 0), greatest(c.reltuples, 0)) as bigint)"
    "  as estimated_rows,"
    " (select a.attname from pg_attribute a where a.attrelid = c.oid and not a.attisdropped"
    "  and a.attname = any(cast(:columns as text[]))"
    "  order by array_position(cast(:columns as text[]), a.attname::text) limit 1) as time_column"
    " from pg_class c join pg_namespace n on n.oid = c.relnamespace"
    " left join pg_stat_user_tables s on s.relid = c.oid"
    " where n.nspname = :schema and c.relkind = 'r' and c.relname like 'act\\_hi\\_%'"
    " order by bytes desc, name"
)


def recent_count(schema: str, row: Any) -> str:
    """The rows `row`'s table added in WINDOW: a bound on its time column alone, so its time
    index (where Operaton has one) answers it. Operaton writes JVM-local `timestamp` values and
    `localtimestamp` is the session's TimeZone: both UTC on Supabase and in our image."""
    return (
        f"select count(*) from {_ident(schema)}.{_ident(row['name'])}"
        f" where {_ident(row['time_column'])} >= localtimestamp - interval '{WINDOW.days} days'"
    )


async def measure(conn: AsyncConnection, schema: str = SCHEMA) -> Reading:
    """One vault's sizes and history row counts, in a read-only transaction on `conn`."""
    await conn.execute(text("set transaction read only"))
    await conn.execute(text(f"set local statement_timeout = '{VAULT_TIMEOUT}s'"))
    sizes = (await conn.execute(_SIZES, {"schema": schema})).mappings().one()
    found = (
        await conn.execute(_TABLES, {"schema": schema, "columns": list(TIME_COLUMNS)})
    ).mappings()
    reading = Reading(int(sizes["operaton_bytes"]), int(sizes["database_bytes"]))
    for row in found.all():
        table = HistoryTable(row["name"], int(row["bytes"]), int(row["estimated_rows"]))
        if row["time_column"]:
            try:
                async with conn.begin_nested():  # a refused or slow table fails alone
                    recent = (await conn.execute(text(recent_count(schema, row)))).scalar_one()
                table.rows_30d = int(recent)
                table.rows = max(table.rows or 0, table.rows_30d)  # an estimate can lag
            except Exception as exc:
                log.warning(
                    "history table not counted (%s)",
                    type(exc).__name__,
                    extra={"table": table.name},
                )
        reading.tables.append(table)
    return reading


async def disk(mgmt: httpx.AsyncClient, ref: str) -> tuple[int | None, int | None]:
    """The project's disk size and used bytes (Management API `GET /v1/projects/{ref}/config/
    disk/util`, permission infra_disk_config_read); (None, None) when it doesn't answer."""
    try:
        answer = await mgmt.get(f"/v1/projects/{ref}/config/disk/util")
        answer.raise_for_status()
        metrics = answer.json()["metrics"]
        return int(metrics["fs_size_bytes"]), int(metrics["fs_used_bytes"])
    except Exception as exc:  # unknown, not fatal: the reading is kept without the disk
        log.warning("disk size unknown (%s)", type(exc).__name__)
        return None, None


async def record(platform: AsyncEngine, client: Client, reading: Reading) -> None:
    largest = [asdict(t) for t in reading.tables[:TOP]]
    async with platform.begin() as conn:
        await conn.execute(
            text(
                "insert into platform.engine_history (client_id, operaton_bytes, history_bytes,"
                " database_bytes, rows_30d, growth_bytes_30d, disk_bytes, disk_used_bytes,"
                " largest) values (:client, :operaton, :history, :database, :rows, :growth,"
                " :disk, :used, cast(:largest as jsonb))"
            ),
            {
                "client": client.id,
                "operaton": reading.operaton_bytes,
                "history": reading.history_bytes,
                "database": reading.database_bytes,
                "rows": reading.rows_30d,
                "growth": reading.growth_bytes_30d,
                "disk": reading.disk_bytes,
                "used": reading.disk_used_bytes,
                "largest": json.dumps(largest),
            },
        )


async def measure_client(client: Client, mgmt: httpx.AsyncClient | None) -> Reading:
    ctx = open_context(client, poolclass=NullPool)
    try:
        async with ctx.db.connect() as conn:
            reading = await measure(conn)
            await conn.rollback()
    finally:
        await ctx.aclose()
    if mgmt is not None and client.supabase_ref:
        reading.disk_bytes, reading.disk_used_bytes = await disk(mgmt, client.supabase_ref)
    return reading


async def _due(conn: AsyncConnection) -> set[str]:
    rows = await conn.execute(
        text(
            "select c.slug from platform.clients c where c.status = 'ready' and not exists ("
            " select 1 from platform.engine_history h where h.client_id = c.id"
            " and h.measured_at > now() - cast(:due as interval))"
        ),
        {"due": DUE},  # a timedelta: asyncpg binds an interval from it, never from text
    )
    return set(rows.scalars())


async def measure_all(only: str | None = None, due_only: bool = False) -> dict[str, bool]:
    """Client slug → whether its reading was recorded: every ready client, the one with slug
    `only`, or (`due_only`, the worker's thread) those without a reading in DUE. One client
    failing (its vault down) is logged and doesn't stop the others."""
    registry = PlatformRegistry()
    token = os.environ.get("SUPABASE_ACCESS_TOKEN")
    mgmt = (
        httpx.AsyncClient(
            base_url=MANAGEMENT_API, headers={"Authorization": f"Bearer {token}"}, timeout=30
        )
        if token
        else None
    )
    out: dict[str, bool] = {}
    try:
        async with registry.engine().connect() as conn:
            rows = await ready_clients(conn)
            due = await _due(conn) if due_only else None
        for row in rows:
            if only not in (None, row.slug) or (due is not None and row.slug not in due):
                continue
            try:
                reading = await measure_client(row, mgmt)
                await record(registry.engine(), row, reading)
            except Exception as exc:
                log.error(
                    "history size failed (%s)", type(exc).__name__, extra={"client": row.slug}
                )
                out[row.slug] = False
                continue
            out[row.slug] = True
            log.info(
                "history size: operaton %d bytes, act_hi_* %d bytes, +%s bytes in 30 days",
                reading.operaton_bytes,
                reading.history_bytes,
                reading.growth_bytes_30d,
                extra={"client": row.slug},
            )
    finally:
        if mgmt is not None:
            await mgmt.aclose()
        await registry.aclose()
    return out


def run_once(only: str | None = None, due_only: bool = False) -> dict[str, bool]:
    return asyncio.run(measure_all(only, due_only))


def main(argv: list[str]) -> None:
    """`zm-worker history-size [--client SLUG]`: measure now, every ready client or one; exits 1
    when a client's reading failed."""
    parser = argparse.ArgumentParser(prog="zm-worker history-size")
    parser.add_argument("--client", help="only the client with this slug")
    args = parser.parse_args(argv)
    missing = [v for v in ("PLATFORM_DATABASE_URL", "SECRETS_ENCRYPTION_KEY") if not os.getenv(v)]
    if missing:
        parser.error(f"set {', '.join(missing)}")
    out = run_once(args.client)
    if args.client and not out:
        sys.exit(f"no ready client {args.client!r}")
    if not all(out.values()):
        sys.exit(1)
