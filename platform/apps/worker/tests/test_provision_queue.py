"""Provisioning queue (S2-02a, #24) on local pg-platform: `uv run pytest -m integration`.

Steps here are fakes with test-only names, so a running compose worker never claims these rows.
"""

import argparse
import os
import threading
import uuid
from collections.abc import Iterator
from datetime import datetime, timedelta
from pathlib import Path

import httpx
import psycopg
import pytest
import respx
from alembic import command
from alembic.config import Config
from cryptography.fernet import Fernet
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from zm_api import secrets as sealed
from zm_worker import provision, vault_migrate
from zm_worker.provision import railway, runner, supabase
from zm_worker.provision.runner import Context, NeedsHuman, Settings

pytestmark = pytest.mark.integration

PORT = os.environ.get("PG_PLATFORM_PORT", 5433)
URL = f"postgresql://postgres:postgres@localhost:{PORT}/postgres"
INI = Path(__file__).resolve().parents[2] / "api/alembic.ini"
SETTINGS = Settings("t", "org", "ap-southeast-1", "micro", "zm-test-")


@pytest.fixture(autouse=True)
def platform_db(monkeypatch) -> None:
    monkeypatch.setenv("PLATFORM_DATABASE_URL", URL.replace("postgresql", "postgresql+asyncpg"))
    monkeypatch.setenv("SECRETS_ENCRYPTION_KEY", Fernet.generate_key().decode())
    cfg = Config(str(INI))
    cfg.cmd_opts = argparse.Namespace(x=["db=platform"])
    command.upgrade(cfg, "head")


PREFIX = "pytest-"  # only rows of clients with this slug prefix are ever touched or removed


@pytest.fixture
def conn() -> Iterator[psycopg.Connection]:
    with psycopg.connect(URL, autocommit=True, row_factory=dict_row) as c:
        cleanup = "delete from platform.clients where slug like %s"  # steps cascade
        c.execute(cleanup, (PREFIX + "%",))
        yield c
        c.execute(cleanup, (PREFIX + "%",))


def new_client(conn: psycopg.Connection, *steps: str) -> uuid.UUID:
    slug = f"{PREFIX}{uuid.uuid4().hex[:8]}"
    client_id = conn.execute(
        "insert into platform.clients (slug, name, workspace_code, template_key, status)"
        " values (%s, 'Test', %s, 'qsr', 'provisioning') returning id",  # as POST /owner/clients
        (slug, slug.upper()),
    ).fetchone()["id"]
    for seq, step in enumerate(steps, start=1):
        conn.execute(
            "insert into platform.provisioning_steps (client_id, step, seq) values (%s, %s, %s)",
            (client_id, f"{step}_{client_id.hex[:8]}", seq),
        )
    return client_id


def names(client_id: uuid.UUID, *steps: str) -> list[str]:
    return [f"{step}_{client_id.hex[:8]}" for step in steps]


def state(conn: psycopg.Connection, client_id: uuid.UUID) -> dict[str, dict]:
    rows = conn.execute(
        "select step, status::text, attempts, last_error from platform.provisioning_steps"
        " where client_id = %s order by seq",
        (client_id,),
    ).fetchall()
    return {row["step"].rsplit("_", 1)[0]: row for row in rows}


def client(conn: psycopg.Connection, client_id: uuid.UUID) -> dict:
    return conn.execute("select * from platform.clients where id = %s", (client_id,)).fetchone()


def rewind(conn: psycopg.Connection, client_id: uuid.UUID, hours: int = 1) -> None:
    """Pretend the backoff, lease or recheck interval has passed."""
    conn.execute(
        "update platform.provisioning_steps"
        " set updated_at = updated_at - make_interval(hours => %s) where client_id = %s",
        (hours, client_id),
    )


def run(conn: psycopg.Connection, steps: dict, client: uuid.UUID | None = None) -> int:
    with httpx.Client(base_url=supabase.API) as mgmt, httpx.Client() as http:
        return runner.run_pending(conn, steps, SETTINGS, mgmt, http, None, client)


def test_runs_steps_in_seq_order_and_persists_what_they_seal(conn) -> None:
    order: list[str] = []
    client_id = new_client(conn, "one", "two")
    one, two = names(client_id, "one", "two")

    def first(ctx: Context) -> None:
        order.append("one")
        ctx.seal(supabase_ref="ref1")

    def second(ctx: Context) -> None:
        order.append("two")
        assert ctx.secrets["supabase_ref"] == "ref1"
        ctx.register(supabase_ref="ref1", bucket="files")

    run(conn, {two: second, one: first})

    assert order == ["one", "two"]
    assert {s: r["status"] for s, r in state(conn, client_id).items()} == {
        "one": "done",
        "two": "done",
    }
    row = client(conn, client_id)
    assert row["status"] == "provisioning"  # ready only after S2-02b's last step
    assert (row["supabase_ref"], row["bucket"]) == ("ref1", "files")
    assert sealed.unseal(row["secrets"]) == {"supabase_ref": "ref1"}


def test_two_writers_on_one_client_keep_each_others_secrets(conn) -> None:
    """A step and a rotation (#58), each on a Context opened before the other wrote: a seal
    merges into the row as it is now, under a row lock, instead of reverting the other's keys."""
    client_id = new_client(conn, "one")
    with httpx.Client() as http, psycopg.connect(URL, autocommit=True) as other:
        step = runner.open_context(conn, client_id, SETTINGS, http, http)
        rotation = runner.open_context(other, client_id, SETTINGS, http, http)
        rotation.seal(service_account_password="old", service_account_password_next="new")
        step.seal(service_role_key="from-the-step")
        rotation.seal(service_account_password="new", service_account_password_next=None)
        step.seal(deploy_pending=False)
        expected = {
            "service_role_key": "from-the-step",
            "service_account_password": "new",
            "deploy_pending": False,
        }
        assert sealed.unseal(client(conn, client_id)["secrets"]) == expected
        assert step.secrets == expected  # read back from the row, the rotation's keys included

        # while another transaction holds the row, a seal waits for it rather than racing it
        sealed_it = threading.Event()
        with conn.transaction():
            conn.execute("select 1 from platform.clients where id = %s for update", (client_id,))
            writer = threading.Thread(
                target=lambda: (rotation.seal(late="1"), sealed_it.set()), daemon=True
            )
            writer.start()
            assert not sealed_it.wait(1)
        writer.join(10)
        assert sealed_it.is_set()
    assert sealed.unseal(client(conn, client_id)["secrets"]) == {**expected, "late": "1"}


def test_a_step_waits_for_the_one_before_it(conn) -> None:
    client_id = new_client(conn, "one", "two")
    one, two = names(client_id, "one", "two")
    ran: list[str] = []
    run(conn, {one: lambda ctx: ran.append("one"), two: lambda ctx: ran.append("two")})
    assert ran == ["one", "two"]

    # unknown steps (S2-02b's, until that worker code exists) are never claimed and block later ones
    other = new_client(conn, "later", "two")
    _, two_other = names(other, "later", "two")
    assert run(conn, {two_other: lambda ctx: ran.append("blocked")}) == 0
    assert state(conn, other)["later"]["status"] == "pending"


def test_killed_mid_step_resumes_after_the_lease(conn) -> None:
    client_id = new_client(conn, "one")
    (one,) = names(client_id, "one")
    calls: list[int] = []

    claimed = runner.claim(conn, [one])  # the worker took it, then was killed
    assert claimed is not None and state(conn, client_id)["one"]["status"] == "running"

    assert run(conn, {one: lambda ctx: calls.append(1)}) == 0  # lease still held
    conn.execute(
        "update platform.provisioning_steps set updated_at = now() - %s where client_id = %s",
        (runner.LEASE + runner.LEASE / 10, client_id),
    )
    assert run(conn, {one: lambda ctx: calls.append(1)}) == 1
    assert calls == [1]
    assert state(conn, client_id)["one"]["status"] == "done"


def test_heartbeat_keeps_the_lease(conn) -> None:
    client_id = new_client(conn, "one")
    (one,) = names(client_id, "one")
    seen: list[object] = []

    def slow(ctx: Context) -> None:
        before = conn.execute(
            "select updated_at from platform.provisioning_steps where step = %s", (one,)
        ).fetchone()["updated_at"]
        ctx.heartbeat()
        after = conn.execute(
            "select updated_at from platform.provisioning_steps where step = %s", (one,)
        ).fetchone()["updated_at"]
        seen.append(after > before)
        seen.append(runner.claim(conn, [one]))  # a second worker must not take it
        ctx.heartbeat()  # the refreshed token still matches

    run(conn, {one: slow})
    assert seen == [True, None]
    assert state(conn, client_id)["one"]["status"] == "done"


def test_a_worker_whose_lease_ran_out_cannot_overwrite_the_new_owner(conn) -> None:
    client_id = new_client(conn, "one")
    (one,) = names(client_id, "one")
    heartbeat: list[str] = []

    def stalled(ctx: Context) -> None:
        conn.execute(  # stalled past the lease, and worker B took the step over
            "update platform.provisioning_steps set updated_at = now() - interval '1 hour'"
            " where step = %s",
            (one,),
        )
        assert runner.claim(conn, [one]) is not None
        try:
            ctx.heartbeat()
        except runner.LeaseLost:
            heartbeat.append("lost")

    run(conn, {one: stalled})
    assert heartbeat == ["lost"]
    row = state(conn, client_id)["one"]
    assert (row["status"], row["attempts"]) == ("running", 0)  # B's claim stands


def test_secrets_that_dont_open_are_the_steps_error(conn) -> None:
    """E.g. SECRETS_ENCRYPTION_KEY changed: recorded on the step, and the pass goes on."""
    broken = new_client(conn, "one")
    fine = new_client(conn, "one")
    conn.execute(
        "update platform.clients set secrets = %s where id = %s",
        (Fernet(Fernet.generate_key()).encrypt(b"{}"), broken),
    )
    (b,), (f,) = names(broken, "one"), names(fine, "one")
    ran: list[str] = []
    assert run(conn, {b: lambda ctx: ran.append("b"), f: lambda ctx: ran.append("f")}) == 2
    assert ran == ["f"]
    row = state(conn, broken)["one"]
    assert (row["status"], row["attempts"], row["last_error"]) == ("pending", 1, "InvalidToken")


def test_stopping_hands_the_step_back_without_an_attempt(conn) -> None:
    client_id = new_client(conn, "one", "two")
    one, two = names(client_id, "one", "two")
    stop = threading.Event()

    def waits(ctx: Context) -> None:
        stop.set()  # SIGTERM arrives while the step waits
        ctx.sleep(600)

    with httpx.Client() as mgmt, httpx.Client() as http:
        ran = runner.run_pending(conn, {one: waits, two: waits}, SETTINGS, mgmt, http, stop)
    assert ran == 1
    row = state(conn, client_id)["one"]
    assert (row["status"], row["attempts"], row["last_error"]) == ("pending", 0, None)


def test_a_step_failing_5_times_is_failed_with_last_error(conn) -> None:
    client_id = new_client(conn, "one", "two")
    one, two = names(client_id, "one", "two")

    def boom(ctx: Context) -> None:
        raise RuntimeError("Management API said no")

    steps = {one: boom, two: lambda ctx: None}
    for attempt in range(1, runner.MAX_ATTEMPTS + 1):
        assert run(conn, steps) == 1
        assert run(conn, steps) == 0  # backing off
        assert state(conn, client_id)["one"]["attempts"] == attempt
        rewind(conn, client_id)

    steps_now = state(conn, client_id)
    assert steps_now["one"]["status"] == "failed"
    assert steps_now["one"]["last_error"] == "Management API said no"
    assert steps_now["two"]["status"] == "pending"
    assert client(conn, client_id)["status"] == "failed"
    assert run(conn, steps) == 0  # failed waits for a person (S2-01 retry)


def test_a_releasing_client_stays_as_it_was_when_its_step_fails(conn) -> None:
    """Issue 363: a release that fails 5 times waits for a retry; the client isn't `failed`."""
    client_id = new_client(conn, "one")
    conn.execute(
        "update platform.clients set status = 'ready', stage = 'releasing' where id = %s",
        (client_id,),
    )
    (one,) = names(client_id, "one")

    conn.execute(
        "update platform.provisioning_steps set delete_lists = '{vendors}' where client_id = %s",
        (client_id,),
    )
    chosen: list[list[str]] = []

    def boom(ctx: Context) -> None:
        chosen.append(ctx.delete_lists())
        raise RuntimeError("Still there after the purge: process-instance 1")

    for _ in range(runner.MAX_ATTEMPTS):
        rewind(conn, client_id)
        run(conn, {one: boom}, client_id)
    assert chosen == [["vendors"]] * runner.MAX_ATTEMPTS  # issue 736: every retry does the same
    assert state(conn, client_id)["one"]["status"] == "failed"
    assert (client(conn, client_id)["status"], client(conn, client_id)["stage"]) == (
        "ready",
        "releasing",
    )


def test_go_live_makes_a_releasing_client_live_and_drops_its_warehouse_cases(conn) -> None:
    released, other = new_client(conn), new_client(conn)
    conn.execute("update platform.clients set stage = 'releasing' where id = %s", (released,))
    for client_id in (released, other):
        conn.execute(
            "insert into wh.cases (client_id, case_id, flow_key, release_version, started_at,"
            " changed_at) values (%s, gen_random_uuid(), 'f', 1, now(), now())",
            (client_id,),
        )
        conn.execute(
            "insert into wh.tasks (client_id, task_id, case_id, task_def_key, created_at,"
            " send_back_count, changed_at)"
            " values (%s, gen_random_uuid()::text, gen_random_uuid(), 't', now(), 0, now())",
            (client_id,),
        )
    with httpx.Client() as http:
        ctx = runner.open_context(conn, released, SETTINGS, http, http)
        assert (ctx.client().id, ctx.client().stage) == (released, "releasing")
        ctx.go_live()
    assert client(conn, released)["stage"] == "live"

    def warehouse(client_id: uuid.UUID) -> tuple[int, int]:
        return tuple(
            conn.execute(
                f"select count(*) from wh.{t} where client_id = %s", (client_id,)
            ).fetchone()["count"]
            for t in ("cases", "tasks")
        )

    assert (warehouse(released), warehouse(other)) == ((0, 0), (1, 1))
    with httpx.Client() as http:  # a rehearsal isn't made live by it
        runner.open_context(conn, other, SETTINGS, http, http).go_live()
    assert client(conn, other)["stage"] == "rehearsal"


def test_go_live_changes_nothing_once_another_worker_took_the_step_over(conn) -> None:
    """issue 363: a worker whose claim ran out (it stalled past LEASE) doesn't make the client live,
    or drop its warehouse rows, while the worker that took the step over may still be purging."""
    client_id = new_client(conn)
    step = f"release_{client_id.hex[:8]}"
    conn.execute("update platform.clients set stage = 'releasing' where id = %s", (client_id,))
    conn.execute(
        "insert into platform.provisioning_steps (client_id, step, seq, status)"
        " values (%s, %s, 1, 'running')",
        (client_id, step),
    )
    conn.execute(
        "insert into wh.cases (client_id, case_id, flow_key, release_version, started_at,"
        " changed_at) values (%s, gen_random_uuid(), 'f', 1, now(), now())",
        (client_id,),
    )
    [lease] = (
        conn.execute(
            "select updated_at from platform.provisioning_steps where client_id = %s", (client_id,)
        )
        .fetchone()
        .values()
    )

    def cases() -> int:
        sql = "select count(*) from wh.cases where client_id = %s"
        return conn.execute(sql, (client_id,)).fetchone()["count"]

    with httpx.Client() as http:
        stale = runner.open_context(
            conn, client_id, SETTINGS, http, http, step, [lease - timedelta(seconds=1)]
        )
        with pytest.raises(runner.LeaseLost):
            stale.go_live()
        assert (client(conn, client_id)["stage"], cases()) == ("releasing", 1)
        runner.open_context(conn, client_id, SETTINGS, http, http, step, [lease]).go_live()
    assert (client(conn, client_id)["stage"], cases()) == ("live", 0)


def test_no_other_worker_claims_a_held_step_however_long_it_runs(conn) -> None:
    """issue 363 (Greptile on #395): a release that runs past LEASE keeps its step, so no second
    worker purges alongside it or goes live under it. A held block that fails leaves the token on
    what the row holds again, so the failure is still this worker's to record."""
    client_id = new_client(conn)
    step = f"release_{client_id.hex[:8]}"
    conn.execute(
        "insert into platform.provisioning_steps (client_id, step, seq, status, updated_at)"
        " values (%s, %s, 1, 'running', now() - interval '1 day')",  # long past its lease
        (client_id, step),
    )

    def token() -> datetime:
        sql = "select updated_at from platform.provisioning_steps where client_id = %s"
        return conn.execute(sql, (client_id,)).fetchone()["updated_at"]

    lease = [token()]
    with psycopg.connect(URL, autocommit=True) as other, httpx.Client() as http:
        ctx = runner.open_context(conn, client_id, SETTINGS, http, http, step, lease)
        with ctx.held():
            assert runner.claim(other, [step], client_id) is None  # past LEASE, but locked
        assert lease == [token()]
        with pytest.raises(RuntimeError), ctx.held():
            raise RuntimeError("the purge failed")
        assert lease == [token()]


def test_needs_human_is_rechecked_and_clears(conn) -> None:
    client_id = new_client(conn, "one")
    (one,) = names(client_id, "one")
    answers = [NeedsHuman("Dashboard → x → off"), None]

    def probe(ctx: Context) -> None:
        answer = answers.pop(0)
        if answer:
            raise answer

    run(conn, {one: probe})
    row = state(conn, client_id)["one"]
    assert (row["status"], row["last_error"], row["attempts"]) == (
        "needs_human",
        "Dashboard → x → off",
        0,
    )
    assert run(conn, {one: probe}) == 0  # not before the recheck interval
    rewind(conn, client_id)
    run(conn, {one: probe})
    assert state(conn, client_id)["one"]["status"] == "done"
    assert state(conn, client_id)["one"]["last_error"] is None


def test_two_workers_never_claim_the_same_step(conn) -> None:
    client_id = new_client(conn, "one")
    (one,) = names(client_id, "one")
    with psycopg.connect(URL, row_factory=dict_row) as other:
        # the other worker is mid-claim: it holds the row lock inside its transaction
        other.execute(
            "select 1 from platform.provisioning_steps where step = %s for update", (one,)
        )
        assert runner.claim(conn, [one]) is None
        other.rollback()
    assert runner.claim(conn, [one]) is not None


@respx.mock
def test_full_supabase_chain_survives_a_kill_after_the_project_post(conn, monkeypatch) -> None:
    """The real steps through the queue, Management API mocked: killed right after the POST,
    the restarted worker finds the project instead of creating a second one."""
    slug = f"{PREFIX}{uuid.uuid4().hex[:8]}"
    client_id = conn.execute(
        "insert into platform.clients (slug, name, workspace_code, template_key, status)"
        " values (%s, 'Test', %s, 'qsr', 'provisioning') returning id",  # as POST /owner/clients
        (slug, slug.upper()),
    ).fetchone()["id"]
    for seq, step in enumerate([*supabase.STEPS, "operaton_service"], start=1):
        conn.execute(
            "insert into platform.provisioning_steps (client_id, step, seq) values (%s, %s, %s)",
            (client_id, step, seq),
        )
    name, ref, api = f"zm-test-{slug}", "r" * 20, supabase.API
    project = f"https://{ref}.supabase.co"
    org: list[dict] = []

    def create(request: httpx.Request) -> httpx.Response:
        org.append({"ref": ref, "name": name, "status": "COMING_UP"})
        raise KeyboardInterrupt  # the worker dies before it hears the answer

    respx.get(f"{api}/v1/organizations/org/projects").mock(
        side_effect=lambda request: httpx.Response(200, json={"projects": org})
    )
    respx.post(f"{api}/v1/projects").mock(side_effect=create)
    respx.get(f"{api}/v1/projects/{ref}").mock(
        return_value=httpx.Response(200, json={"ref": ref, "status": "ACTIVE_HEALTHY"})
    )
    respx.get(f"{api}/v1/projects/{ref}/config/database/pooler").mock(
        return_value=httpx.Response(200, json=[{"database_type": "PRIMARY", "db_host": "pooler"}])
    )
    respx.get(f"{api}/v1/projects/{ref}/api-keys").mock(
        return_value=httpx.Response(
            200,
            json=[
                {"name": "anon", "type": "legacy", "api_key": "anon"},
                {"name": "service_role", "type": "legacy", "api_key": "service"},
            ],
        )
    )
    respx.route(url=f"{api}/v1/projects/{ref}/postgrest").mock(
        return_value=httpx.Response(200, json={"db_schema": supabase.NO_EXPOSED_SCHEMAS})
    )
    respx.get(url__startswith=f"{project}/rest/v1/").mock(return_value=httpx.Response(404))
    respx.post(f"{project}/storage/v1/bucket").mock(return_value=httpx.Response(200))
    migrated: list[str] = []
    monkeypatch.setattr(vault_migrate, "apply", lambda dsn, pw: migrated.append(dsn) or [])

    with pytest.raises(KeyboardInterrupt):
        run(conn, supabase.STEPS, client_id)
    assert state(conn, client_id)["supabase"]["status"] == "running"  # step "supabase_project"

    rewind(conn, client_id)  # the lease ran out
    assert run(conn, supabase.STEPS, client_id) == 5

    assert len(org) == 1  # one POST in all: the one the kill cut off
    steps_now = {s: r["status"] for s, r in state(conn, client_id).items()}
    assert steps_now == {
        "supabase": "done",
        "vault": "done",
        "data_api": "done",
        "bucket": "done",
        "registry": "done",
        "operaton": "pending",  # S2-02b
    }
    row = client(conn, client_id)
    assert (row["status"], row["supabase_ref"], row["bucket"]) == ("provisioning", ref, "files")
    secrets = sealed.unseal(row["secrets"])
    assert secrets["supabase_ref"] == ref
    assert secrets["service_role_key"] == "service"
    assert secrets["zm_api_dsn"].startswith(f"postgresql://zm_api.{ref}:")
    assert {"db_password", "zm_api_password", "zm_engine_password"} <= secrets.keys()
    assert migrated == [
        f"postgresql://postgres.{ref}:{secrets['db_password']}@pooler:5432/postgres"
    ]


def test_seed_writes_the_first_draft_and_keeps_an_edited_one() -> None:
    """railway.seed on the migrated pg-iso vault, as the zm_api role the API uses. pg-iso is the
    qsr-local isolation client's vault, so its draft is put back afterwards."""
    iso = os.environ.get("PG_ISO_PORT", 5434)
    password = os.environ.get("ZM_ISO_API_DB_PASSWORD", "zm-api-iso-local")
    admin = f"postgresql://postgres:postgres@localhost:{iso}/postgres"
    dsn = f"postgresql+asyncpg://zm_api:{password}@localhost:{iso}/postgres"
    with psycopg.connect(admin, autocommit=True) as c:
        before = c.execute("select workflow, template_key, updated_by from app.drafts").fetchall()
        try:
            c.execute("delete from app.drafts")
            railway.seed(dsn, {"v": 1}, "qsr")
            railway.seed(dsn, {"v": 2}, "matrix-retail")  # a re-run must not overwrite edits
            rows = c.execute("select workflow, template_key from app.drafts").fetchall()
            assert rows == [({"v": 1}, "qsr")]
        finally:
            c.execute("delete from app.drafts")
            for workflow, key, by in before:
                c.execute(
                    "insert into app.drafts (id, workflow, template_key, updated_by)"
                    " values (1, %s, %s, %s)",
                    (Jsonb(workflow), key, by),
                )


def test_a_deprovisioned_client_is_never_rebuilt(conn, monkeypatch) -> None:
    """Its unfinished steps leave the queue, and a suspended client's steps are never claimed,
    not even after a console Retry re-queues one."""
    client_id = new_client(conn, "one", "two")
    one, two = names(client_id, "one", "two")
    run(conn, {one: lambda ctx: None}, client_id)  # one done, two pending
    slug = client(conn, client_id)["slug"]

    def deleted(ctx: Context) -> list[str]:
        ctx.register(status="suspended")
        return ["Railway service"]

    monkeypatch.setattr(railway, "deprovision", deleted)
    assert provision.deprovision(URL, SETTINGS, slug) == ["Railway service"]

    steps_now = state(conn, client_id)
    assert (steps_now["one"]["status"], steps_now["two"]["status"]) == ("done", "failed")
    assert steps_now["two"]["last_error"] == "deprovisioned"
    conn.execute(  # what the console's Retry does
        "update platform.provisioning_steps set status = 'pending', attempts = 0 where step = %s",
        (two,),
    )
    assert run(conn, {two: lambda ctx: None}, client_id) == 0
    assert client(conn, client_id)["status"] == "suspended"


def test_a_delete_step_removes_the_client_and_everything_about_it(conn) -> None:
    """The console's Delete queues `delete` alone; once it ran, the row is gone and its steps,
    releases and the rest went with it (on delete cascade)."""
    client_id = new_client(conn)
    conn.execute("update platform.clients set status = 'deleting' where id = %s", (client_id,))
    conn.execute(
        "insert into platform.provisioning_steps (client_id, step, seq) values (%s, 'delete', 1)",
        (client_id,),
    )
    conn.execute(
        "insert into platform.releases (client_id, version, deployment_id, workflow_sha256)"
        " values (%s, 1, 'd1', 'sha')",
        (client_id,),
    )
    ran: list[str] = []

    def delete(ctx: Context) -> None:
        ran.append(ctx.slug)
        ctx.forget()

    assert run(conn, {"delete": delete}, client_id) == 1
    assert ran and client(conn, client_id) is None
    for table in ("provisioning_steps", "releases"):
        left = conn.execute(
            f"select count(*) as n from platform.{table} where client_id = %s", (client_id,)
        ).fetchone()
        assert left["n"] == 0, table


def test_a_failing_delete_stays_a_delete(conn) -> None:
    client_id = new_client(conn)
    conn.execute("update platform.clients set status = 'deleting' where id = %s", (client_id,))
    conn.execute(
        "insert into platform.provisioning_steps (client_id, step, seq, attempts)"
        " values (%s, 'delete', 1, 4)",
        (client_id,),
    )

    def broken(ctx: Context) -> None:
        raise RuntimeError("Railway is down")

    rewind(conn, client_id)  # past the backoff of its 4 earlier attempts
    run(conn, {"delete": broken}, client_id)
    assert state(conn, client_id)["delete"]["status"] == "failed"
    assert client(conn, client_id)["status"] == "deleting"  # not `failed`: Retry finishes the job
