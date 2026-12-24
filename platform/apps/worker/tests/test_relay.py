"""The warehouse relay (#50).

Unit: the tick runs it at most once an hour and survives it failing. Integration (`-m
integration`, the local stack): two cases on the pilot vault with Operaton history written as
the engine would, two registered clients (one sharing benchmarks), then relay passes.
"""

import argparse
import asyncio
import json
import logging
import os
import threading
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from cryptography.fernet import Fernet
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

import zm_worker.__main__ as worker_main
from zm_worker import relay, vault_migrate

# --- unit ----------------------------------------------------------------------------------------


class Stop:
    """A stop event that ends the relay loop after `passes` passes, without waiting."""

    def __init__(self, passes: int) -> None:
        self.left = passes

    def is_set(self) -> bool:
        return self.left <= 0

    def wait(self, _seconds: float) -> None:
        self.left -= 1


def test_the_relay_loop_runs_a_full_pass_first_and_then_every_24th(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fulls: list[bool] = []
    monkeypatch.setattr(relay, "run_once", lambda full=False: fulls.append(full))
    worker_main.relay_loop(Stop(26))  # type: ignore[arg-type]
    assert [i for i, full in enumerate(fulls) if full] == [0, 24]
    assert len(fulls) == 26


def test_a_failing_relay_pass_is_logged_and_the_loop_goes_on(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    calls: list[bool] = []

    def boom(full: bool = False) -> None:
        calls.append(full)
        raise RuntimeError("registry down")

    monkeypatch.setattr(relay, "run_once", boom)
    with caplog.at_level(logging.ERROR, logger="zm_worker"):
        worker_main.relay_loop(Stop(2))  # type: ignore[arg-type]
    assert len(calls) == 2
    assert caplog.records[-1].getMessage() == "relay pass failed"


@pytest.mark.parametrize("missing", ["PLATFORM_DATABASE_URL", "SECRETS_ENCRYPTION_KEY"])
def test_the_relay_thread_waits_until_configured(
    monkeypatch: pytest.MonkeyPatch, missing: str
) -> None:
    monkeypatch.setenv("PLATFORM_DATABASE_URL", "postgresql://unused/postgres")
    monkeypatch.setenv("SECRETS_ENCRYPTION_KEY", "unused")
    monkeypatch.delenv(missing)
    assert worker_main.start_relay(threading.Event()) is None


def test_client_migration_numbers_are_unique() -> None:
    names = [p.name for p in vault_migrate.MIGRATIONS_DIR.glob("*.sql")]
    numbers = [n.split("_", 1)[0] for n in names]
    assert len(numbers) == len(set(numbers)), sorted(names)


def test_the_upsert_writes_only_changed_rows_of_allowed_columns() -> None:
    sql = relay._upsert("wh.cases", "case_id", relay.FACTS["wh_v1_cases"][2])
    assert "on conflict (client_id, case_id) do update" in sql
    assert "is distinct from" in sql and "case_id = excluded.case_id" not in sql


def test_relay_all_goes_on_past_a_failing_client_and_closes_everything(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from collections import Counter
    from types import SimpleNamespace

    class Conn:
        async def __aenter__(self) -> "Conn":
            return self

        async def __aexit__(self, *_: object) -> None:
            return None

    engine = SimpleNamespace(connect=Conn)
    closed: list[bool] = []

    class Resolver:
        def __init__(self, _registry: object) -> None:
            pass

        async def context(self, row: SimpleNamespace) -> SimpleNamespace:
            if row.slug == "broken":
                raise OSError("vault down")
            return SimpleNamespace(slug=row.slug)

        async def aclose(self) -> None:
            closed.append(True)

    async def ready(_conn: object) -> list[SimpleNamespace]:
        return [SimpleNamespace(slug=s) for s in ("broken", "pilot", "qsr")]

    async def copy(platform: object, ctx: SimpleNamespace, full: bool) -> Counter[str]:
        assert platform is engine
        return Counter(wh_v1_tasks=3) if ctx.slug == "pilot" else Counter()

    monkeypatch.setattr(relay, "PlatformRegistry", lambda: SimpleNamespace(engine=lambda: engine))
    monkeypatch.setattr(relay, "Resolver", Resolver)
    monkeypatch.setattr(relay, "ready_clients", ready)
    monkeypatch.setattr(relay, "relay_client", copy)
    with caplog.at_level(logging.INFO, logger="zm_worker.relay"):
        out = asyncio.run(relay.relay_all())
    assert out == {"broken": Counter(error=1), "pilot": Counter(wh_v1_tasks=3), "qsr": Counter()}
    assert closed == [True]
    said = [r.getMessage() for r in caplog.records]
    assert "relay failed" in said and "relayed nothing new" in said


# --- integration: the pilot vault and the platform database --------------------------------------

VAULT = "postgresql://postgres:postgres@localhost:54322/postgres"  # superuser: history as Operaton
ZM_API_PASSWORD = os.environ.get("ZM_API_DB_PASSWORD", "zm-api-local")
PLATFORM_URL = (
    f"postgresql+asyncpg://postgres:postgres@localhost:{os.environ.get('PG_PLATFORM_PORT', 5433)}"
    "/postgres"
)
INI = Path(__file__).resolve().parents[2] / "api" / "alembic.ini"
ALLOWED = {
    "client_id",
    *relay.FACTS["wh_v1_cases"][2],
    *relay.FACTS["wh_v1_tasks"][2],
}
"""Every column the warehouse may hold: ids, keys, times, outcomes and counts. A new column is a
deliberate change here, after checking it carries no name, email, free text, value or file key."""

MAIN = "zm_pilot__site"  # the main process key; stages are `<main>__<stage>`
WORKFLOW = {
    "flows": [
        {
            "key": "site",
            "stages": [{"key": "bd", "department": "bd"}, {"key": "legal", "department": "legal"}],
        }
    ]
}


@dataclass
class World:
    sharing: Any  # client rows: (id, slug)
    private: Any
    cases: list[uuid.UUID]
    tasks: dict[str, str]  # name → Operaton task id
    release: int


def utc(minutes_ago: float) -> datetime:
    """Operaton's `timestamp`: UTC without a zone."""
    return (datetime.now(UTC) - timedelta(minutes=minutes_ago)).replace(tzinfo=None)


def vault(statement: str, *params: Any) -> list[tuple]:
    with psycopg.connect(VAULT, autocommit=True) as conn:
        cur = conn.execute(statement, params)
        return cur.fetchall() if cur.description else []


async def platform_sql(statement: str, **params: Any) -> list[dict]:
    engine = create_async_engine(PLATFORM_URL)
    try:
        async with engine.begin() as conn:
            result = await conn.execute(text(statement), params)
            return [dict(r) for r in result.mappings()] if result.returns_rows else []
    finally:
        await engine.dispose()


def history(case: uuid.UUID, pid: str, release: int, tasks: dict[str, str], done: bool) -> None:
    """One case as Operaton leaves it: the main process, a finished `bd` stage with one task done
    twice (sent back once), and an open `legal` stage whose task waits for Legal L2."""
    vault(
        "insert into app.cases (id, flow_key, code, release_version, process_instance_id,"
        " created_by) values (%s, 'site', %s, %s, %s, %s)",
        case, f"WH-{pid}", release, pid, uuid.uuid4(),
    )  # fmt: skip
    procs = [
        (pid, MAIN, utc(60), utc(1) if done else None, "COMPLETED" if done else "ACTIVE"),
        (f"{pid}-bd", f"{MAIN}__bd", utc(59), utc(30), "COMPLETED"),
        (f"{pid}-legal", f"{MAIN}__legal", utc(29), utc(1) if done else None, "ACTIVE"),
    ]
    for id_, key, start, end, state in procs:
        vault(
            "insert into operaton.act_hi_procinst (id_, proc_inst_id_, proc_def_id_,"
            " proc_def_key_, start_time_, end_time_, state_, root_proc_inst_id_)"
            " values (%s, %s, %s, %s, %s, %s, %s, %s)",
            id_, id_, f"{key}:1", key, start, end, state, pid,
        )  # fmt: skip
    rows = [
        ("bd1", "bd_details", f"{pid}-bd", f"{MAIN}__bd", utc(58), utc(50), "bd__L1"),
        ("bd2", "bd_details", f"{pid}-bd", f"{MAIN}__bd", utc(40), utc(31), "bd__L1"),
        ("legal", "legal_review", f"{pid}-legal", f"{MAIN}__legal", utc(28), None, "legal__L2"),
    ]
    for name, key, proc, def_key, start, end, group in rows:
        task = tasks[name] = f"{pid}-{name}"
        ms = int((end - start).total_seconds() * 1000) if end else None
        vault(
            "insert into operaton.act_hi_taskinst (id_, task_def_key_, proc_def_key_,"
            " proc_inst_id_, root_proc_inst_id_, start_time_, end_time_, duration_, name_,"
            " assignee_) values (%s, %s, %s, %s, %s, %s, %s, %s, 'Some name', 'a-person')",
            task, key, def_key, proc, pid, start, end, ms,
        )  # fmt: skip
        vault(
            "insert into operaton.act_hi_identitylink (id_, timestamp_, type_, group_id_, task_id_,"
            " root_proc_inst_id_, operation_type_) values (%s, %s, 'candidate', %s, %s, %s, 'add')",
            f"{task}-g", start, group, task, pid,
        )  # fmt: skip
        if end:
            vault(
                "insert into app.submissions (case_id, task_def_key, operaton_task_id, form_key,"
                " release_version, values, outcome, comment, status, submitted_by,"
                " idempotency_key) values (%s, %s, %s, %s, %s, %s, %s, 'a private comment',"
                " 'committed', %s, %s)",
                case, key, task, key, release, json.dumps({"site_name": "Indiranagar"}),
                "send_back" if name == "bd1" else "approve", uuid.uuid4(), uuid.uuid4().hex,
            )  # fmt: skip


@pytest.fixture(scope="module")
def world() -> Iterator[World]:
    saved = dict(os.environ)
    os.environ["PLATFORM_DATABASE_URL"] = PLATFORM_URL
    os.environ["SECRETS_ENCRYPTION_KEY"] = Fernet.generate_key().decode()
    cfg = Config(str(INI))
    cfg.cmd_opts = argparse.Namespace(x=["db=platform"])
    command.upgrade(cfg, "head")
    from zm_api import secrets

    dsn = f"postgresql://zm_api:{ZM_API_PASSWORD}@localhost:54322/postgres"
    sealed = secrets.seal({"zm_api_dsn": dsn, "service_account_password": "unused"})
    run = uuid.uuid4().hex[:8]

    async def register(name: str, share: bool) -> dict:
        [row] = await platform_sql(
            "insert into platform.clients (slug, name, workspace_code, template_key, status,"
            " operaton_url, bucket, secrets) values (:slug, :name, :code, 'matrix-retail',"
            " 'ready', 'http://unused:8080/engine-rest', 'files', :sealed) returning id, slug",
            slug=f"wh-{name}-{run}", code=f"WH-{name}-{run}", name=name, sealed=sealed,
        )  # fmt: skip
        if share:
            await platform_sql(
                "insert into wh.benchmark_consent (client_id) values (:c)", c=row["id"]
            )
        return row

    sharing, private = (
        asyncio.run(register("sharing", True)),
        asyncio.run(register("private", False)),
    )
    [(release,)] = vault("select coalesce(max(version), 0) + 100 from app.releases")
    vault(
        "insert into app.releases (version, deployment_id, workflow, forms, ui, routing_vars,"
        " process_keys, sha256) values (%s, %s, %s, '{}', '{}', '{}', '{}', 'x')",
        release, f"wh-{run}", json.dumps(WORKFLOW),
    )  # fmt: skip
    cases, tasks = [uuid.uuid4(), uuid.uuid4()], {}
    for i, case in enumerate(cases):
        history(case, f"wh-{run}-{i}", release, tasks, done=i == 0)
    yield World(sharing, private, cases, tasks, release)
    pids = [f"wh-{run}-{i}" for i in range(2)]
    for table in ("act_hi_identitylink", "act_hi_taskinst", "act_hi_procinst"):
        vault(f"delete from operaton.{table} where root_proc_inst_id_ = any(%s)", pids)
    vault("delete from app.cases where id = any(%s)", cases)
    vault("delete from app.releases where version = %s", release)
    asyncio.run(platform_sql("delete from platform.clients where slug like :p", p=f"wh-%-{run}"))
    os.environ.clear()
    os.environ.update(saved)


def relay_once(client: dict, full: bool = False) -> dict[str, int]:
    async def go() -> dict[str, int]:
        from zm_api.context import PlatformRegistry, Resolver
        from zm_api.registry import get_client

        registry = PlatformRegistry()
        resolver = Resolver(registry)
        try:
            async with registry.engine().connect() as conn:
                row = await get_client(conn, "id", client["id"])
            ctx = await resolver.context(row)
            return dict(await relay.relay_client(registry.engine(), ctx, full))
        finally:
            await resolver.aclose()

    return asyncio.run(go())


def facts(client: dict, table: str) -> list[dict]:
    return asyncio.run(
        platform_sql(f"select * from wh.{table} where client_id = :c", c=client["id"])
    )


@pytest.mark.integration
def test_two_cases_are_copied_with_their_client_then_a_second_run_copies_nothing(
    world: World,
) -> None:
    first = relay_once(world.sharing)
    assert first["wh_v1_cases"] >= 2 and first["wh_v1_tasks"] >= 6
    cases = {c["case_id"]: c for c in facts(world.sharing, "cases") if c["case_id"] in world.cases}
    done, running = cases[world.cases[0]], cases[world.cases[1]]
    assert (done["end_state"], done["current_stage"]) == ("completed", None)
    assert (running["end_state"], running["current_stage"], running["ended_at"]) == (
        None,
        "legal",
        None,
    )
    tasks = {t["task_id"]: t for t in facts(world.sharing, "tasks")}
    bd2 = tasks[world.tasks["bd2"]]
    assert (bd2["stage"], bd2["department"], bd2["level"]) == ("bd", "bd", 1)
    assert (bd2["outcome"], bd2["send_back_count"]) == ("approve", 1)
    assert tasks[world.tasks["bd1"]]["outcome"] == "send_back"
    legal = tasks[world.tasks["legal"]]
    assert (legal["level"], legal["ended_at"], legal["outcome"]) == (2, None, None)
    assert relay_once(world.sharing) == {}  # nothing changed, nothing copied


@pytest.mark.integration
def test_a_task_completed_after_a_run_is_the_only_row_copied_next(world: World) -> None:
    relay_once(world.sharing)
    vault(
        "update operaton.act_hi_taskinst set end_time_ = %s, duration_ = 1000 where id_ = %s",
        utc(0), world.tasks["legal"],
    )  # fmt: skip
    assert relay_once(world.sharing) == {"wh_v1_tasks": 1}
    [legal] = [t for t in facts(world.sharing, "tasks") if t["task_id"] == world.tasks["legal"]]
    assert legal["duration_ms"] == 1000 and legal["ended_at"] is not None


@pytest.mark.integration
def test_no_column_holds_names_emails_free_text_values_or_file_keys(world: World) -> None:
    columns = asyncio.run(
        platform_sql(
            "select table_name, column_name from information_schema.columns"
            " where table_schema = 'wh'"
        )
    )
    assert {c["column_name"] for c in columns} - {
        "view",
        "last_at",
        "agreed_at",
    }  # bookkeeping: watermarks, consent <= ALLOWED
    results = vault(
        "select pg_get_function_result(p.oid) from pg_proc p join pg_namespace n"
        " on n.oid = p.pronamespace where n.nspname = 'app' and p.proname like 'wh\\_v1\\_%%'"
    )
    for (result,) in results:
        names = {
            part.strip().split(" ")[0] for part in result.removeprefix("TABLE(")[:-1].split(",")
        }
        assert names <= ALLOWED, result
    copied = json.dumps(facts(world.sharing, "tasks") + facts(world.sharing, "cases"), default=str)
    for private in ("Some name", "a-person", "Indiranagar", "a private comment"):
        assert private not in copied


@pytest.mark.integration
def test_a_full_pass_copies_a_row_a_lagging_clock_put_behind_the_watermark(world: World) -> None:
    relay_once(world.sharing)
    # a watermark ahead of the task's own times, as a database clock running ahead of the JVM's
    asyncio.run(
        platform_sql(
            "update wh.watermarks set last_at = now() + interval '1 day' where client_id = :c",
            c=world.sharing["id"],
        )
    )
    vault("update operaton.act_hi_taskinst set duration_ = 4242 where id_ = %s", world.tasks["bd1"])
    assert relay_once(world.sharing) == {}
    assert relay_once(world.sharing, full=True) == {"wh_v1_tasks": 1}
    [bd1] = [t for t in facts(world.sharing, "tasks") if t["task_id"] == world.tasks["bd1"]]
    assert bd1["duration_ms"] == 4242


@pytest.mark.integration
@pytest.mark.parametrize(
    ("status", "end_state"),
    [
        ("rejected:legal", "rejected"),
        ("closed:legal", "closed"),
        ("closed", "closed"),  # a person closed it (#526)
        ("withdrawn", "closed"),
    ],
)
def test_the_copy_says_how_a_case_ended(world: World, status: str, end_state: str) -> None:
    """Issue 552: each ends at an end event, so Operaton calls the process COMPLETED;
    `case_status` says which it was. The case still running has no end state."""
    [(pid,)] = vault("select process_instance_id from app.cases where id = %s", world.cases[0])
    vault(
        "insert into operaton.act_hi_varinst (id_, proc_inst_id_, execution_id_,"
        " root_proc_inst_id_, name_, var_type_, text_) values (%s, %s, %s, %s, 'case_status',"
        " 'string', %s)",
        f"{pid}-cs", pid, pid, pid, status,
    )  # fmt: skip
    try:
        relay_once(world.sharing, full=True)
        cases = {c["case_id"]: c["end_state"] for c in facts(world.sharing, "cases")}
    finally:
        vault("delete from operaton.act_hi_varinst where id_ = %s", f"{pid}-cs")
    assert [cases[c] for c in world.cases] == [end_state, None]


@pytest.mark.integration
def test_a_client_that_doesnt_share_never_appears_in_the_benchmarks(world: World) -> None:
    relay_once(world.sharing)
    relay_once(world.private)
    assert facts(world.private, "cases")  # its own facts are in the warehouse
    for view in ("v_benchmarks_cases", "v_benchmarks_tasks"):
        seen = {
            r["client_id"] for r in asyncio.run(platform_sql(f"select client_id from wh.{view}"))
        }
        assert world.sharing["id"] in seen and world.private["id"] not in seen


@pytest.mark.integration
def test_a_copy_read_before_a_release_changed_the_stage_writes_nothing(world: World) -> None:
    """issue 363: the relay listed the client, then a release moved it on; the rows it read may be
    the rehearsal's, read before the purge, so none are written. With the stage it listed, they
    are."""
    client = world.private

    async def relay_after_the_release() -> dict[str, int]:
        from zm_api.context import PlatformRegistry, Resolver
        from zm_api.registry import get_client

        registry = PlatformRegistry()
        resolver = Resolver(registry)
        try:
            async with registry.engine().connect() as conn:
                row = await get_client(conn, "id", client["id"])
            ctx = await resolver.context(row)
            async with registry.engine().begin() as conn:
                for table in ("tasks", "cases"):
                    await conn.execute(
                        text(f"delete from wh.{table} where client_id = :c"), {"c": client["id"]}
                    )
                await conn.execute(
                    text("update platform.clients set stage = 'releasing' where id = :c"),
                    {"c": client["id"]},
                )
            try:
                return dict(await relay.relay_client(registry.engine(), ctx, full=True))
            finally:
                async with registry.engine().begin() as conn:
                    await conn.execute(
                        text("update platform.clients set stage = :s where id = :c"),
                        {"s": row.stage, "c": client["id"]},
                    )
        finally:
            await resolver.aclose()

    assert asyncio.run(relay_after_the_release()) == {}
    assert facts(client, "cases") == facts(client, "tasks") == []
    assert relay_once(client, full=True)["wh_v1_cases"] >= 2
