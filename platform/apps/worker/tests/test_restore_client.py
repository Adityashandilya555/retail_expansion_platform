"""A paused client on a restored Supabase project (issue 701): the whole move on pretend Supabase,
Railway and engine; then, with `-m integration`, a dump that goes round through a real Postgres and
the registry's side of the move."""

import asyncio
import json
import subprocess
import uuid
from collections.abc import Iterator
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import psycopg
import pytest
import respx
from cryptography.fernet import Fernet

from zm_api import secrets as sealed
from zm_worker import vault_migrate
from zm_worker.copies import commands, nightly
from zm_worker.provision import railway, restore, supabase

from .test_provision_railway import BASE, SETTINGS, FakeRailway
from .test_vault_migrate import ISO_SECRETS, PG_ISO, url

REF = "newnewnewnewnewnewne"
OLD = {
    "supabase_ref": "abcdefghijklmnopqrst", "pooler_host": "old.pooler.test", "db_password": "old",
    "zm_engine_password": "old-engine", "zm_api_password": "old-api", "zm_api_dsn": "old-dsn",
    "service_account_password": "svc", "service_role_key": "old-key",
}  # fmt: skip
ID = uuid.UUID(int=7)


class Platform:
    """The one client's row, as `restore` reads and writes it."""

    def __init__(self, status: str = "revoked", **secrets: Any) -> None:
        self.status, self.secrets = status, {**OLD, **secrets}
        self.resuming, self.taken = False, False
        self.seen: list[str] = []
        self.switched: tuple[Any, ...] | None = None

    def transaction(self) -> Any:
        return nullcontext()

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> Any:
        self.seen.append(sql)
        row: Any = None
        if sql.startswith("select c.id"):
            row = (ID, self.status, sealed.seal(self.secrets), self.resuming)
        elif sql.startswith("select slug from"):
            row = ("other",) if self.taken else None
        elif "set status = 'suspended'" in sql:
            self.status = "suspended"
        elif "status = 'revoked'" in sql:
            self.status, self.secrets, self.switched = "revoked", sealed.unseal(params[0]), params
        return SimpleNamespace(fetchone=lambda: row)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    monkeypatch.setenv("SECRETS_ENCRYPTION_KEY", Fernet.generate_key().decode())
    rail, platform = FakeRailway(), Platform()
    rail.services["operaton-pilot"] = "svc-1"
    rail.variables = {
        "DB_USERNAME": f"zm_engine.{OLD['supabase_ref']}",
        "DB_PASSWORD": "old-engine",
    }
    w = SimpleNamespace(rail=rail, platform=platform, loaded=True, project={}, did=[])
    w.project = {"name": "zm-pilot", "status": "ACTIVE_HEALTHY"}

    class Vault:
        def __enter__(self) -> "Vault":
            return self

        def __exit__(self, *_: object) -> None:
            return None

        def transaction(self) -> Any:
            return nullcontext()

        def execute(self, sql: str) -> Any:
            w.did.append(" ".join(sql.split()))
            row = (w.loaded,) if "to_regclass" in sql else (3, 0)
            return SimpleNamespace(fetchone=lambda: row, rowcount=2)

    def open_context(_conn: Any, _id: Any, settings: Any, mgmt: Any, http: Any) -> Any:
        return restore.Context(
            client_id=ID, slug="pilot", settings=settings, secrets=dict(platform.secrets),
            mgmt=mgmt, http=http, persist_secrets=lambda more: platform.secrets.update(more),
            persist_columns=lambda _c: pytest.fail("the registry is written at the end, at once"),
            heartbeat=lambda: None, sleep=lambda _s: None, clock=lambda: 0.0,
        )  # fmt: skip

    def migrations(ctx: Any) -> None:
        w.did.append("migrations")
        ctx.seal(pooler_host="new.pooler.test", zm_engine_password="new-engine", zm_api_dsn="new")

    monkeypatch.setattr(restore, "open_context", open_context)
    monkeypatch.setattr(restore, "_connect", lambda _ctx: Vault())
    monkeypatch.setattr(supabase, "vault_migrations", migrations)
    monkeypatch.setattr(
        supabase, "data_api_off", lambda ctx: ctx.seal(service_role_key=f"{REF}-key")
    )
    monkeypatch.setattr(supabase, "bucket", lambda _ctx: w.did.append("bucket"))
    with respx.mock(assert_all_called=False) as net:
        w.net = net
        net.post(railway.GRAPHQL).mock(side_effect=rail)
        net.get(f"{supabase.API}/v1/projects/{REF}").mock(
            side_effect=lambda _r: httpx.Response(200, json=w.project)
        )
        w.password = net.patch(f"{supabase.API}/v1/projects/{REF}/database/password").mock(
            return_value=httpx.Response(200, json={})
        )
        net.get(f"{BASE}/health").mock(return_value=httpx.Response(200))
        net.get(f"{BASE}/engine-rest/task").mock(
            side_effect=lambda r: httpx.Response(200 if "authorization" in r.headers else 401)
        )
        net.get(f"{BASE}/engine-rest/external-task").mock(
            return_value=httpx.Response(
                200,
                json=[
                    {"id": "sap", "topicName": "zm.sap"},
                    {"id": "child", "topicName": "zm-start-case"},
                ],
            )
        )
        w.stopped = net.put(f"{BASE}/engine-rest/external-task/sap/retries").mock(
            return_value=httpx.Response(204)
        )
        yield w


def run(w: Any) -> restore.Restored:
    with httpx.Client(base_url=supabase.API) as mgmt, httpx.Client() as http:
        return restore.restore(w.platform, SETTINGS, mgmt, http, "pilot", REF, lambda _s: None)


def test_the_client_goes_on_with_the_restored_project_and_stays_paused(world: Any) -> None:
    done = run(world)
    assert done == restore.Restored(cases=3, missing=0, mails=4, calls=1)
    now = world.platform.secrets
    assert world.platform.status == "revoked" and now["supabase_ref"] == REF
    assert now["service_role_key"] == f"{REF}-key" and now["service_account_password"] == "svc"
    assert "restoring" not in now and now["db_password"] != "old"
    assert json.loads(world.password.calls[0].request.content) == {"password": now["db_password"]}
    engine = world.rail.variables
    assert (engine["DB_USERNAME"], engine["DB_PASSWORD"]) == (f"zm_engine.{REF}", "new-engine")
    assert "new.pooler.test" in engine["DB_URL"]
    assert world.stopped.called  # the connector's call, and only that
    # the clocks stand still before the engine starts on it
    assert any("act_ru_job set suspension_state_ = 2" in d for d in world.did)
    assert any("held_since" in s for s in world.platform.seen)


@pytest.mark.parametrize(
    ("change", "said"),
    [
        (lambda w: setattr(w.platform, "status", "ready"), "pause it in the console"),
        (lambda w: setattr(w.platform, "status", "suspended"), "pause it in the console"),
        (lambda w: setattr(w.platform, "resuming", True), "being resumed"),
        (lambda w: setattr(w.platform, "taken", True), "is other's"),
        (lambda w: w.project.update(name="somebody-else"), "must start zm-"),
        (lambda w: w.project.update(status="RESTORING"), "wait until"),
    ],
)
def test_what_has_to_be_right_first_is_asked_before_anything_changes(
    world: Any, change: Any, said: str
) -> None:
    change(world)
    before = (world.platform.status, dict(world.platform.secrets))
    with pytest.raises(restore.CantRestore, match=said):
        run(world)
    assert (world.platform.status, world.platform.secrets) == before
    assert not world.password.called


def test_a_run_that_failed_leaves_it_closed_on_the_old_project_and_the_next_one_ends_it(
    world: Any,
) -> None:
    world.loaded = False
    with pytest.raises(restore.CantRestore, match="load a dump"):
        run(world)
    assert world.platform.status == "suspended" and world.platform.switched is None
    assert world.platform.secrets["supabase_ref"] == OLD["supabase_ref"]
    assert world.platform.secrets["db_password"] == "old"
    assert world.rail.variables["DB_PASSWORD"] == "old-engine"
    world.loaded = True
    run(world)
    assert world.platform.status == "revoked" and world.platform.secrets["supabase_ref"] == REF


# --- on a real Postgres -----------------------------------------------------------------------


@pytest.fixture
def copied(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[Path, str]]:
    """An empty database beside the isolation client's, and that container's own pg_dump and
    pg_restore on the PATH: a runner's may be older than the server."""
    found = subprocess.run(
        ["docker", "ps", "-q", "--filter", "label=com.docker.compose.service=pg-iso"],
        capture_output=True, text=True, check=True,
    )  # fmt: skip
    container = found.stdout.split()[0]
    for tool in ("pg_dump", "pg_restore"):
        script = tmp_path / tool
        script.write_text(
            "#!/bin/sh\nexec docker exec -i -e PGUSER -e PGPASSWORD -e PGDATABASE"
            f' -e PGHOST=localhost {container} {tool} "$@"\n'
        )
        script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:/usr/local/bin:/usr/bin:/bin")
    name = f"copy_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(url(PG_ISO), autocommit=True) as admin:
        admin.execute(f"create database {name}")  # type: ignore[arg-type]
        target = url(PG_ISO).rsplit("/", 1)[0] + f"/{name}"
        with psycopg.connect(target, autocommit=True) as conn:
            conn.execute("create schema if not exists extensions")
            conn.execute(
                f"alter database {name} set search_path = public, extensions"  # type: ignore[arg-type]
            )
        yield tmp_path, target
        admin.execute(f"drop database {name} with (force)")  # type: ignore[arg-type]


@pytest.mark.integration
def test_a_dump_comes_back_whole_in_a_new_database(copied: tuple[Path, str]) -> None:
    folder, target = copied
    dump = folder / "client.dump"

    async def take() -> dict[str, int]:
        async with await psycopg.AsyncConnection.connect(url(PG_ISO)) as conn:
            await conn.set_isolation_level(psycopg.IsolationLevel.REPEATABLE_READ)
            snapshot = await (await conn.execute("select pg_export_snapshot()")).fetchone()
            assert snapshot is not None
            counts = {}
            for table in nightly.COUNTED:
                n = await (await conn.execute(f"select count(*) from {table}")).fetchone()  # type: ignore[arg-type]
                counts[table] = n[0] if n else 0
            with dump.open("wb") as file:
                async for piece in nightly._dump(url(PG_ISO), ("app", "operaton"), snapshot[0]):
                    file.write(piece)
            return counts

    counts = asyncio.run(take())
    commands.load_copy(dump, target, ISO_SECRETS)  # the roles are the whole server's
    with psycopg.connect(target, autocommit=True) as conn:
        for table, n in counts.items():
            assert conn.execute(f"select count(*) from {table}").fetchone() == (n,), table  # type: ignore[arg-type]
        cases, missing, _ = restore.quiet(conn)
        assert cases >= 0 and missing == 0
        awake = "select count(*) from operaton.act_ru_job where suspension_state_ = 1"
        assert conn.execute(awake + " and process_instance_id_ is not null").fetchone() == (0,)
        account = (
            f"select count(*) from operaton.act_id_user where id_ = '{railway.SERVICE_ACCOUNT}'"
        )
        assert conn.execute(account).fetchone() == (0,)  # the engine makes it anew as it starts
        owner = "select tableowner from pg_tables where schemaname = 'operaton' limit 1"
        assert conn.execute(owner).fetchone() == ("zm_engine",)
    # each role may what it may in a client's own database
    as_api = target.replace("postgres:postgres@", f"zm_api:{ISO_SECRETS['zm_api']}@")
    with psycopg.connect(as_api) as conn:
        conn.execute("select count(*) from app.cases")
        conn.execute("select count(*) from operaton.act_ru_task")
        conn.execute("insert into app.time_mark default values on conflict do nothing")
    with pytest.raises(SystemExit, match="already"):
        commands.load_copy(dump, target, ISO_SECRETS)
    with psycopg.connect(target, autocommit=True) as conn:  # never published, and still a client
        conn.execute("truncate app.releases, app.cases, app.users, app.drafts cascade")
        conn.execute("insert into app.drafts (id, workflow, template_key) values (1, '{}', 'x')")
    with pytest.raises(SystemExit, match="already"):
        commands.load_copy(dump, target, ISO_SECRETS)
    assert vault_migrate.apply(target, ISO_SECRETS) == []


@pytest.mark.integration
def test_the_registrys_side_of_the_move(monkeypatch: pytest.MonkeyPatch) -> None:
    from .test_provision_queue import URL

    monkeypatch.setenv("SECRETS_ENCRYPTION_KEY", Fernet.generate_key().decode())
    slug = f"pytest-{uuid.uuid4().hex[:8]}"
    with psycopg.connect(URL, autocommit=True) as conn:
        made = conn.execute(
            "insert into platform.clients (slug, name, workspace_code, template_key, status, stage,"
            " secrets) values (%s, 'Test', %s, 'qsr', 'revoked', 'live', %s) returning id",
            (slug, slug.upper(), sealed.seal(OLD)),
        ).fetchone()
        assert made is not None
        try:
            conn.execute(
                "insert into platform.client_pauses (client_id, reason, total, done)"
                " values (%s, 'A restore', 5, 5)",
                made,
            )
            client_id, secrets = restore._client(conn, slug, REF)
            assert client_id == made[0] and secrets == OLD
            restore._close(conn, client_id)
            with pytest.raises(restore.CantRestore, match="suspended"):
                restore._client(conn, slug, REF)
            restore._switch(
                conn, client_id, {**OLD, "supabase_ref": REF},
                {"operaton_url": "http://e", "railway_service_id": "svc"},
            )  # fmt: skip
            now = conn.execute(
                "select c.status::text, c.supabase_ref, p.total, k.held_since is not null, l.what,"
                " c.sessions_from is not null"
                " from platform.clients c join platform.client_pauses p on p.client_id = c.id"
                " join platform.client_copies k on k.client_id = c.id"
                " join platform.client_log l on l.client_id = c.id where c.id = %s",
                made,
            ).fetchone()
            assert now == ("revoked", REF, None, True, "restored", True)
        finally:
            conn.execute("delete from platform.clients where id = %s", made)
