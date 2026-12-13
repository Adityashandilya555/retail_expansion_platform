"""Engine history size (S3-60, #259).

Unit: the growth estimate, the statements issued in a vault, the disk lookup, the per-client
loop, the worker's own thread and the command.
Integration (`-m integration`, the local stack): the size query against a seeded schema in the
pilot vault (a throwaway schema, never `operaton` itself), and two registered clients measured
into `platform.engine_history`.
"""

import argparse
import asyncio
import logging
import os
import re
import threading
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import psycopg
import pytest
from alembic import command
from alembic.config import Config
from cryptography.fernet import Fernet
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

import zm_worker.__main__ as worker_main
from zm_worker import history_size, reconcile
from zm_worker.history_size import HistoryTable, Reading

# --- unit: the numbers ---------------------------------------------------------------------------


def test_growth_is_each_tables_size_times_its_share_of_rows_added_in_30_days() -> None:
    reading = Reading(
        operaton_bytes=1_300,
        database_bytes=2_000,
        tables=[
            HistoryTable("act_hi_detail", 800, rows=100, rows_30d=25),  # 200 bytes
            HistoryTable("act_hi_actinst", 300, rows=30, rows_30d=30),  # all new: 300
            HistoryTable("act_hi_op_log", 100, rows=0, rows_30d=0),  # empty: 0
            HistoryTable("act_hi_attachment", 50),  # couldn't be counted: left out
        ],
    )
    assert reading.history_bytes == 1_250
    assert reading.rows_30d == 55
    assert reading.growth_bytes_30d == 500


def test_with_no_table_counted_rows_and_growth_are_unknown_not_zero() -> None:
    reading = Reading(10, 20, [HistoryTable("act_hi_procinst", 8)])
    assert reading.history_bytes == 8
    assert reading.rows_30d is None
    assert reading.growth_bytes_30d is None


class FakeVault:
    """An AsyncConnection that records every statement and answers from canned rows: the sizes,
    three history tables (one without a time column) and each count for WINDOW."""

    def __init__(self, recent: dict[str, Any]) -> None:
        self.recent = recent  # table → its count for WINDOW, or an exception to raise
        self.statements: list[str] = []

    async def execute(self, statement: Any, params: Any = None) -> Any:
        sql = str(statement)
        self.statements.append(sql)
        if "pg_database_size" in sql:
            return Result(mapping={"operaton_bytes": 5_000, "database_bytes": 9_000})
        if "pg_stat_user_tables" in sql:
            return Result(
                rows=[
                    {"name": "act_hi_detail", "bytes": 3_000, "estimated_rows": 1_000,
                     "time_column": "time_"},
                    {"name": "act_hi_varinst", "bytes": 1_000, "estimated_rows": 10,
                     "time_column": "create_time_"},
                    {"name": "act_hi_attachment", "bytes": 100, "estimated_rows": 4,
                     "time_column": None},
                ]
            )  # fmt: skip
        found = re.search(r'from "operaton"\."(act_hi_\w+)"', sql)
        if found:
            answer = self.recent[found.group(1)]
            if isinstance(answer, Exception):
                raise answer
            return Result(scalar=answer)
        return Result()

    def begin_nested(self) -> Any:
        class Savepoint:
            async def __aenter__(self) -> None:
                return None

            async def __aexit__(self, *_: object) -> None:
                return None

        return Savepoint()


class Result:
    def __init__(self, mapping: Any = None, rows: Any = None, scalar: Any = None) -> None:
        self.mapping, self.rows, self.scalar = mapping, rows, scalar

    def mappings(self) -> "Result":
        return self

    def one(self) -> Any:
        return self.mapping

    def all(self) -> Any:
        return self.rows

    def scalar_one(self) -> Any:
        return self.scalar


def test_rows_come_from_the_statistics_and_only_the_30_days_are_counted() -> None:
    conn = FakeVault({"act_hi_detail": 250, "act_hi_varinst": 12})
    reading = asyncio.run(history_size.measure(conn))  # type: ignore[arg-type]
    tables = {t.name: t for t in reading.tables}
    assert (tables["act_hi_detail"].rows, tables["act_hi_detail"].rows_30d) == (1_000, 250)
    # the estimate lags the count: never fewer rows than were added in 30 days
    assert (tables["act_hi_varinst"].rows, tables["act_hi_varinst"].rows_30d) == (12, 12)
    assert (tables["act_hi_attachment"].rows, tables["act_hi_attachment"].rows_30d) == (4, None)
    assert reading.growth_bytes_30d == 750 + 1_000
    [found] = [s for s in conn.statements if "pg_stat_user_tables" in s]
    assert "n_live_tup" in found and "reltuples" in found
    counts = [s for s in conn.statements if "count(" in s]
    assert counts == [
        'select count(*) from "operaton"."act_hi_detail"'
        " where \"time_\" >= localtimestamp - interval '30 days'",
        'select count(*) from "operaton"."act_hi_varinst"'
        " where \"create_time_\" >= localtimestamp - interval '30 days'",
    ]  # one statement per table, each bounded by its time column: none over a whole table
    assert not any("filter" in s for s in conn.statements)


def test_a_table_that_cant_be_counted_keeps_its_rows_and_has_no_30_days(
    caplog: pytest.LogCaptureFixture,
) -> None:
    conn = FakeVault({"act_hi_detail": TimeoutError("slow"), "act_hi_varinst": 3})
    with caplog.at_level(logging.WARNING, logger="zm_worker.history_size"):
        reading = asyncio.run(history_size.measure(conn))  # type: ignore[arg-type]
    detail = reading.tables[0]
    assert (detail.rows, detail.rows_30d) == (1_000, None)
    assert reading.rows_30d == 3
    assert [r.getMessage() for r in caplog.records] == ["history table not counted (TimeoutError)"]


def mgmt(handler: Any) -> httpx.AsyncClient:
    return httpx.AsyncClient(base_url="https://mgmt.test", transport=httpx.MockTransport(handler))


def test_the_disk_comes_from_the_management_apis_disk_utilization() -> None:
    seen: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        metrics = {"fs_size_bytes": 8e9, "fs_avail_bytes": 2e9, "fs_used_bytes": 6e9}
        return httpx.Response(200, json={"timestamp": "now", "metrics": metrics})

    assert asyncio.run(history_size.disk(mgmt(answer), "abcdefghijklmnopqrst")) == (
        8_000_000_000,
        6_000_000_000,
    )
    assert seen == ["/v1/projects/abcdefghijklmnopqrst/config/disk/util"]


def test_a_disk_the_management_api_wont_give_is_unknown(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger="zm_worker.history_size"):
        got = asyncio.run(history_size.disk(mgmt(lambda _: httpx.Response(403)), "ref"))
    assert got == (None, None)
    assert [r.getMessage() for r in caplog.records] == ["disk size unknown (HTTPStatusError)"]


# --- unit: the loop ------------------------------------------------------------------------------


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Two ready clients and a third; measuring, recording and the registry faked."""
    state: dict[str, Any] = {
        "clients": [SimpleNamespace(slug=s, supabase_ref=None) for s in ("alpha", "beta", "gamma")],
        "broken": set(),
        "due": {"alpha", "beta", "gamma"},
        "recorded": [],
        "closed": 0,
    }

    class Conn:
        async def __aenter__(self) -> "Conn":
            return self

        async def __aexit__(self, *_: object) -> None:
            return None

    class Registry:
        def engine(self) -> Any:
            return SimpleNamespace(connect=Conn)

        async def aclose(self) -> None:
            state["closed"] += 1

    async def ready(_conn: object) -> list[Any]:
        return state["clients"]

    async def due(_conn: object) -> set[str]:
        return state["due"]

    async def measure_client(client: Any, _mgmt: object) -> Reading:
        if client.slug in state["broken"]:
            raise OSError("vault down")
        return Reading(100, 200, [HistoryTable("act_hi_procinst", 50, 10, 2)])

    async def record(_platform: object, client: Any, reading: Reading) -> None:
        state["recorded"].append((client.slug, reading.history_bytes))

    monkeypatch.delenv("SUPABASE_ACCESS_TOKEN", raising=False)
    monkeypatch.setattr(history_size, "PlatformRegistry", Registry)
    monkeypatch.setattr(history_size, "ready_clients", ready)
    monkeypatch.setattr(history_size, "_due", due)
    monkeypatch.setattr(history_size, "measure_client", measure_client)
    monkeypatch.setattr(history_size, "record", record)
    return state


def test_every_ready_client_gets_a_reading(world: dict[str, Any]) -> None:
    out = asyncio.run(history_size.measure_all())
    assert out == {"alpha": True, "beta": True, "gamma": True}
    assert world["recorded"] == [("alpha", 50), ("beta", 50), ("gamma", 50)]
    assert world["closed"] == 1


def test_one_client_failing_doesnt_stop_the_others(
    world: dict[str, Any], caplog: pytest.LogCaptureFixture
) -> None:
    world["broken"] = {"alpha"}
    with caplog.at_level(logging.ERROR, logger="zm_worker.history_size"):
        out = asyncio.run(history_size.measure_all())
    assert out == {"alpha": False, "beta": True, "gamma": True}
    assert [r.getMessage() for r in caplog.records] == ["history size failed (OSError)"]
    assert [r.client for r in caplog.records] == ["alpha"]  # type: ignore[attr-defined]


def test_one_client_only_and_the_tick_only_those_due(world: dict[str, Any]) -> None:
    assert asyncio.run(history_size.measure_all("beta")) == {"beta": True}
    world["due"] = {"gamma"}
    assert asyncio.run(history_size.measure_all(due_only=True)) == {"gamma": True}
    assert asyncio.run(history_size.measure_all()) == dict.fromkeys(
        ("alpha", "beta", "gamma"), True
    )


# --- unit: the worker's own thread and the command ---------------------------------------------


@pytest.fixture
def passes(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    calls: list[Any] = []
    monkeypatch.setenv("PLATFORM_DATABASE_URL", "postgresql://unused/postgres")
    monkeypatch.setenv("SECRETS_ENCRYPTION_KEY", "unused")
    monkeypatch.setattr(worker_main, "_last_reconcile", None)
    monkeypatch.setattr(worker_main, "_next_cleanup", 1e12)  # the storage cleanup isn't due
    monkeypatch.setattr(reconcile, "run_once", lambda older_than=120.0: calls.append("reconcile"))

    def run_once(only: str | None = None, due_only: bool = False) -> dict[str, bool]:
        calls.append(("history", only, due_only))
        return {only or "pilot": only != "broken"}

    monkeypatch.setattr(history_size, "run_once", run_once)
    return calls


class Stop:
    """A stop event that ends a loop after `passes` waits, recording each wait."""

    def __init__(self, passes: int) -> None:
        self.left = passes
        self.waits: list[float] = []

    def is_set(self) -> bool:
        return self.left <= 0

    def wait(self, seconds: float) -> None:
        self.waits.append(seconds)
        self.left -= 1


def test_the_thread_measures_the_clients_due_at_start_then_checks_hourly(
    passes: list[Any],
) -> None:
    stop = Stop(2)
    worker_main.history_loop(stop)  # type: ignore[arg-type]
    assert passes == [("history", None, True), ("history", None, True)]
    assert stop.waits == [worker_main.HISTORY_EVERY] * 2


def test_the_tick_no_longer_measures(passes: list[Any]) -> None:
    worker_main.tick()
    assert passes == ["reconcile"]


def test_a_slow_reading_doesnt_hold_up_the_reconciler(
    passes: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    started, release = threading.Event(), threading.Event()

    def slow(only: str | None = None, due_only: bool = False) -> dict[str, bool]:
        started.set()
        release.wait(10)  # a vault taking its time over its counts
        return {}

    monkeypatch.setattr(history_size, "run_once", slow)
    stop = threading.Event()
    thread = worker_main.start_history(stop)
    assert thread is not None and thread.name == "history" and thread.daemon
    try:
        assert started.wait(5)
        worker_main.tick()  # returns while the reading is still running
        assert passes == ["reconcile"] and thread.is_alive()
    finally:
        stop.set()
        release.set()
        thread.join(timeout=5)
    assert not thread.is_alive()


def test_the_thread_waits_until_configured(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SECRETS_ENCRYPTION_KEY", raising=False)
    assert worker_main.start_history(threading.Event()) is None


def test_a_history_pass_that_fails_is_logged(
    passes: list[Any], monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def boom(only: str | None = None, due_only: bool = False) -> dict[str, bool]:
        raise OSError("registry down")

    monkeypatch.setattr(history_size, "run_once", boom)
    with caplog.at_level(logging.ERROR, logger="zm_worker"):
        worker_main.history_pass()
    assert [r.getMessage() for r in caplog.records] == ["history size pass failed"]


def test_the_command_measures_every_client_or_one_and_exits_1_on_a_failure(
    passes: list[Any],
) -> None:
    worker_main.main(["history-size"])
    worker_main.main(["history-size", "--client", "pilot"])
    assert passes == [("history", None, False), ("history", "pilot", False)]
    with pytest.raises(SystemExit) as failed:
        worker_main.main(["history-size", "--client", "broken"])
    assert failed.value.code == 1


@pytest.mark.usefixtures("passes")
def test_the_command_needs_a_ready_client_and_the_registry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(history_size, "run_once", lambda only=None, due_only=False: {})
    with pytest.raises(SystemExit) as unknown:
        worker_main.main(["history-size", "--client", "nobody"])
    assert unknown.value.code == "no ready client 'nobody'"
    monkeypatch.delenv("SECRETS_ENCRYPTION_KEY")
    with pytest.raises(SystemExit) as unset:
        worker_main.main(["history-size"])
    assert unset.value.code == 2


# --- integration: a seeded schema and two registered clients --------------------------------------

VAULT = "postgresql://postgres:postgres@localhost:54322/postgres"  # superuser: seeds as Operaton
ZM_API_PASSWORD = os.environ.get("ZM_API_DB_PASSWORD", "zm-api-local")
PLATFORM_URL = (
    f"postgresql+asyncpg://postgres:postgres@localhost:{os.environ.get('PG_PLATFORM_PORT', 5433)}"
    "/postgres"
)
INI = Path(__file__).resolve().parents[2] / "api" / "alembic.ini"


def vault(statement: str, *params: Any) -> None:
    with psycopg.connect(VAULT, autocommit=True) as conn:
        conn.execute(statement, params)


def utc(days_ago: float) -> datetime:
    """Operaton's `timestamp`: UTC without a zone."""
    return (datetime.now(UTC) - timedelta(days=days_ago)).replace(tzinfo=None)


@pytest.fixture
def seeded() -> Iterator[str]:
    """A throwaway schema shaped like `operaton`: three history tables with old and new rows, one
    without a time column, and a runtime table that isn't history."""
    schema = f"zm_hist_{uuid.uuid4().hex[:8]}"
    vault(f"create schema {schema}")
    vault(f"create table {schema}.act_hi_procinst (id_ text primary key, start_time_ timestamp)")
    vault(f"create table {schema}.act_hi_detail (id_ text primary key, time_ timestamp, b text)")
    vault(f"create table {schema}.act_hi_identitylink (id_ text, timestamp_ timestamp)")
    vault(f"create table {schema}.act_hi_attachment (id_ text)")
    vault(f"create table {schema}.act_ru_task (id_ text, create_time_ timestamp)")
    for i, days in enumerate([400, 40, 10, 1]):  # two of four within 30 days
        vault(f"insert into {schema}.act_hi_procinst values (%s, %s)", f"p{i}", utc(days))
    for i in range(200):  # the largest table: 50 of 200 rows new
        old = utc(90 if i % 4 else 2)
        vault(f"insert into {schema}.act_hi_detail values (%s, %s, %s)", f"d{i}", old, "x" * 500)
    vault(f"insert into {schema}.act_hi_attachment values ('a')")
    vault(f"insert into {schema}.act_ru_task values ('t', %s)", utc(1))
    vault(f"analyze {schema}.act_hi_procinst, {schema}.act_hi_detail, {schema}.act_hi_attachment")
    yield schema
    vault(f"drop schema {schema} cascade")


@pytest.mark.integration
def test_the_size_query_against_a_seeded_schema(seeded: str) -> None:
    async def go() -> Reading:
        engine = create_async_engine(VAULT.replace("postgresql://", "postgresql+asyncpg://"))
        try:
            async with engine.connect() as conn:
                return await history_size.measure(conn, seeded)
        finally:
            await engine.dispose()

    reading = asyncio.run(go())
    tables = {t.name: t for t in reading.tables}
    assert set(tables) == {
        "act_hi_procinst",
        "act_hi_detail",
        "act_hi_identitylink",
        "act_hi_attachment",
    }  # act_ru_task isn't history
    assert reading.tables[0].name == "act_hi_detail"  # largest first
    assert (tables["act_hi_procinst"].rows, tables["act_hi_procinst"].rows_30d) == (4, 2)
    assert (tables["act_hi_detail"].rows, tables["act_hi_detail"].rows_30d) == (200, 50)
    assert (tables["act_hi_identitylink"].rows, tables["act_hi_identitylink"].rows_30d) == (0, 0)
    assert (tables["act_hi_attachment"].rows, tables["act_hi_attachment"].rows_30d) == (1, None)
    assert reading.rows_30d == 52
    assert reading.operaton_bytes > reading.history_bytes > 0  # the runtime table counts too
    assert reading.database_bytes > reading.operaton_bytes
    assert 0 < reading.growth_bytes_30d < reading.history_bytes  # type: ignore[operator]


@pytest.fixture
def two_clients() -> Iterator[list[dict[str, Any]]]:
    saved = dict(os.environ)
    os.environ["PLATFORM_DATABASE_URL"] = PLATFORM_URL
    os.environ["SECRETS_ENCRYPTION_KEY"] = Fernet.generate_key().decode()
    os.environ.pop("SUPABASE_ACCESS_TOKEN", None)
    cfg = Config(str(INI))
    cfg.cmd_opts = argparse.Namespace(x=["db=platform"])
    command.upgrade(cfg, "head")
    from zm_api import secrets

    dsn = f"postgresql://zm_api:{ZM_API_PASSWORD}@localhost:54322/postgres"
    sealed = secrets.seal({"zm_api_dsn": dsn, "service_account_password": "unused"})
    run = uuid.uuid4().hex[:8]
    engine = create_async_engine(PLATFORM_URL)

    async def sql(statement: str, **params: Any) -> list[dict[str, Any]]:
        async with engine.begin() as conn:
            result = await conn.execute(text(statement), params)
            return [dict(r) for r in result.mappings()] if result.returns_rows else []

    async def register() -> list[dict[str, Any]]:
        out = []
        for name in ("one", "two"):
            [row] = await sql(
                "insert into platform.clients (slug, name, workspace_code, template_key, status,"
                " operaton_url, bucket, secrets) values (:slug, :name, :code, 'matrix-retail',"
                " 'ready', 'http://unused:8080/engine-rest', 'files', :sealed) returning id, slug",
                slug=f"hs-{name}-{run}", code=f"HS-{name}-{run}", name=name, sealed=sealed,
            )  # fmt: skip
            out.append(row)
        await engine.dispose()
        return out

    clients = asyncio.run(register())
    yield clients

    async def drop() -> None:
        await sql("delete from platform.clients where slug like :p", p=f"hs-%-{run}")
        await engine.dispose()

    asyncio.run(drop())
    os.environ.clear()
    os.environ.update(saved)


@pytest.mark.integration
def test_two_clients_each_get_a_reading_and_the_tick_doesnt_measure_them_again(
    two_clients: list[dict[str, Any]],
) -> None:
    for client in two_clients:
        assert asyncio.run(history_size.measure_all(client["slug"])) == {client["slug"]: True}
    due = asyncio.run(history_size.measure_all(due_only=True))
    assert not set(due) & {c["slug"] for c in two_clients}  # measured within the day

    async def readings() -> list[dict[str, Any]]:
        engine = create_async_engine(PLATFORM_URL)
        try:
            async with engine.connect() as conn:
                result = await conn.execute(
                    text(
                        "select client_id, operaton_bytes, database_bytes, disk_bytes, largest"
                        " from platform.engine_history where client_id = any(:ids)"
                    ),
                    {"ids": [c["id"] for c in two_clients]},
                )
                return [dict(r) for r in result.mappings()]
        finally:
            await engine.dispose()

    rows = asyncio.run(readings())
    assert sorted(r["client_id"] for r in rows) == sorted(c["id"] for c in two_clients)
    for row in rows:
        assert row["database_bytes"] >= row["operaton_bytes"] > 0
        assert row["disk_bytes"] is None  # a local client: no Management API
        assert len(row["largest"]) <= history_size.TOP
        assert all(t["name"].startswith("act_hi_") for t in row["largest"])

    # #259: the report reads those readings back, one summary per client
    from zm_worker import history_report
    from zm_worker.dsn import libpq

    with psycopg.connect(libpq(PLATFORM_URL), autocommit=True) as conn:
        found = history_report.summarize(history_report.read(conn, 1))
    slugs = {c["slug"] for c in two_clients}
    mine = [s for s in found if s.client in slugs]
    assert sorted(s.client for s in mine) == sorted(slugs)
    assert all(s.history_bytes > 0 and not s.ready for s in mine)
