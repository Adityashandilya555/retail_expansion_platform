"""Owner console API (#29): create clients, queue their provisioning, retry a failed step.

Unit tests run anywhere; the `integration` ones use the platform database from
scripts/dev-up.sh (pg-platform only: no engine is needed). Every run makes its own clients.
"""

import argparse
import asyncio
import os
import re
import uuid
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from zm_api import clients, templates
from zm_api.main import create_app
from zm_api.users import create_owner

from .conftest import bearer, token

# --- unit -----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "slug"),
    [
        ("Matrix Retail", "matrix-retail"),
        ("  Burger King (India) ", "burger-king-india"),
        ("Café Coffee Day", "caf-coffee-day"),
        ("x" * 60, "x" * 40),
        ("a" * 39 + " b", "a" * 39),
    ],
)
def test_the_slug_comes_from_the_name(name: str, slug: str) -> None:
    assert clients.slugify(name) == slug


def test_a_name_without_letters_or_digits_has_no_slug() -> None:
    assert clients.slugify("!!! ???") == ""


def test_the_suggested_workspace_code_is_the_slug_plus_four_random_characters() -> None:
    codes = {clients.suggest_code("matrix-retail") for _ in range(20)}
    assert all(re.fullmatch(r"MATRIX-RETAIL-[A-Z0-9]{4}", c) for c in codes)
    assert len(codes) > 1


def test_every_owner_route_refuses_a_client_users_token() -> None:
    app = create_app()
    api = TestClient(app)
    owner_routes = [
        (method.upper(), path)
        for path, operations in app.openapi()["paths"].items()
        if path.startswith("/owner/") and not path.startswith("/owner/auth/")
        for method in operations
    ]
    assert ("POST", "/owner/clients") in owner_routes
    assert ("POST", "/owner/clients/{client_id}/provisioning/retry") in owner_routes
    for method, path in owner_routes:
        url = path.replace("{client_id}", str(uuid.uuid4()))
        response = api.request(method, url, headers=bearer(token("client")), json={})
        assert response.status_code == 403, (method, path)
        assert api.request(method, url, json={}).status_code == 401, (method, path)


GB = 1024**3


def reading(**overrides: Any) -> dict[str, Any]:
    """A `platform.engine_history` row as the worker writes it (S3-60)."""
    return {
        "measured_at": "2026-12-07T03:00:00Z",
        "operaton_bytes": 13 * GB // 10,
        "history_bytes": 12 * GB // 10,
        "database_bytes": 14 * GB // 10,
        "growth_bytes_30d": 80 * 1024**2,
        "rows_30d": 4200,
        "disk_bytes": 8 * GB,
        "disk_used_bytes": 2 * GB,
        "largest": '[{"name": "act_hi_detail", "bytes": 900, "rows": 10, "rows_30d": 3}]',
        **overrides,
    }


def test_the_engine_history_reading_works_out_the_disk_share() -> None:
    out = clients.engine_history(reading())
    assert out.disk_share == 0.25 and not out.disk_warning
    assert out.largest[0].name == "act_hi_detail" and out.largest[0].rows_30d == 3
    assert out.growth_bytes_30d == 80 * 1024**2


@pytest.mark.parametrize(
    ("disk", "used", "database", "share", "warning"),
    [
        (10 * GB, 7 * GB, GB, 0.7, True),  # at 70%: warn
        (10 * GB, 69 * GB // 10, GB, 0.69, False),
        (10 * GB, None, 8 * GB, 0.8, True),  # no used bytes: the database's size
        (None, None, 8 * GB, None, False),  # disk unknown: no share, no warning
    ],
)
def test_the_console_is_warned_at_70_percent_of_the_disk(
    disk: int | None, used: int | None, database: int, share: float | None, warning: bool
) -> None:
    row = reading(disk_bytes=disk, disk_used_bytes=used, database_bytes=database, largest=[])
    out = clients.engine_history(row)
    assert (out.disk_share, out.disk_warning) == (share, warning)


# --- integration: the platform database -----------------------------------------------------

PLATFORM_URL = (
    f"postgresql+asyncpg://postgres:postgres@localhost:{os.environ.get('PG_PLATFORM_PORT', 5433)}"
    "/postgres"
)
INI = Path(__file__).resolve().parents[1] / "alembic.ini"
RUN = uuid.uuid4().hex[:6]


async def sql(statement: str, **params: Any) -> list[dict[str, Any]]:
    engine = create_async_engine(PLATFORM_URL)
    try:
        async with engine.begin() as conn:
            result = await conn.execute(text(statement), params)
            return [dict(r) for r in result.mappings()] if result.returns_rows else []
    finally:
        await engine.dispose()


@pytest.fixture(scope="module")
def owner() -> Iterator[str]:
    """An owner's bearer token; the platform schema migrated and the templates synced."""
    saved = dict(os.environ)
    os.environ["PLATFORM_DATABASE_URL"] = PLATFORM_URL
    cfg = Config(str(INI))
    cfg.cmd_opts = argparse.Namespace(x=["db=platform"])
    command.upgrade(cfg, "head")

    async def setup() -> uuid.UUID:
        from zm_api.context import PlatformRegistry

        registry = PlatformRegistry()
        try:
            async with registry.engine().begin() as conn:
                await templates.sync(conn, templates.load_templates())
            return await create_owner(registry, f"console+{RUN}@zm.demo", "Console", "x" * 16)
        finally:
            await registry.aclose()

    owner_id = asyncio.run(setup())
    yield token("owner", client=None, sub=str(owner_id))  # signed with conftest's JWT_SECRET
    asyncio.run(sql("delete from platform.clients where slug like :p", p=f"%{RUN}%"))
    asyncio.run(sql("delete from platform.owners where id = :id", id=owner_id))
    os.environ.clear()
    os.environ.update(saved)


@pytest.fixture
def api(owner: str) -> Iterator[TestClient]:
    with TestClient(create_app()) as client:
        client.headers["Authorization"] = f"Bearer {owner}"
        yield client


def create(api: TestClient, **body: Any) -> Any:
    return api.post("/owner/clients", json={"template_key": "matrix-retail", **body})


def cache_overview(api: TestClient) -> Any:
    """Put an answer in the owner dashboard's cache (#47), to see a change drop it."""
    cache = api.app.state.overview = clients._Overview(at=clients.clock(), answer=[])  # type: ignore[attr-defined]
    return cache


@pytest.mark.integration
def test_templates_come_from_the_platform_table(api: TestClient) -> None:
    listed = api.get("/owner/templates").json()
    found = {t["key"]: t["name"] for t in listed}
    assert found["matrix-retail"] == templates.TEMPLATE_NAMES["matrix-retail"]
    # #439: Blank first and the default; qsr is a test fixture, not offered
    assert (listed[0]["key"], listed[0]["default"]) == ("blank", True)
    assert not any(t["default"] for t in listed[1:])
    assert "qsr" not in found


@pytest.mark.integration
def test_creating_matrix_retail_queues_its_provisioning(api: TestClient) -> None:
    cache = cache_overview(api)
    response = create(api, name=f"Matrix Retail {RUN}")
    assert response.status_code == 201, response.text
    assert cache.answer is None  # the dashboard shows the new client at once
    body = response.json()
    assert body["slug"] == f"matrix-retail-{RUN}"
    assert re.fullmatch(rf"MATRIX-RETAIL-{RUN.upper()}-[A-Z0-9]{{4}}", body["workspace_code"])
    assert (body["status"], body["template_key"], body["last_release"]) == (
        "provisioning",
        "matrix-retail",
        None,
    )
    assert [(s["seq"], s["step"], s["status"]) for s in body["steps"]] == [
        (i, step, "pending") for i, step in enumerate(clients.STEPS, start=1)
    ]
    assert body["releases"] == []

    rows = asyncio.run(
        sql(
            "select c.created_by, count(s.*) as steps from platform.clients c"
            " join platform.provisioning_steps s on s.client_id = c.id where c.id = :id"
            " group by c.created_by",
            id=body["id"],
        )
    )
    assert rows[0]["steps"] == len(clients.STEPS) and rows[0]["created_by"] is not None
    listed = {c["id"]: c for c in api.get("/owner/clients").json()}
    assert listed[body["id"]]["workspace_code"] == body["workspace_code"]
    assert "steps" not in listed[body["id"]]


@pytest.mark.integration
def test_a_duplicate_workspace_code_or_slug_is_409_on_that_field(api: TestClient) -> None:
    code = f"DUP-{RUN}".upper()
    assert create(api, name=f"First {RUN}", workspace_code=code).status_code == 201

    taken = create(api, name=f"Second {RUN}", workspace_code=code.lower())  # citext
    assert taken.status_code == 409
    assert taken.json()["errors"] == [
        {"path": "/workspace_code", "message": "This workspace code is already taken"}
    ]
    slug = create(api, name=f"First {RUN}")
    assert slug.status_code == 409
    assert slug.json()["errors"][0]["path"] == "/slug"
    # nothing half-written: still one client with that slug
    count = "select count(*) as n from platform.clients where slug = :s"
    assert asyncio.run(sql(count, s=f"first-{RUN}"))[0]["n"] == 1


@pytest.mark.integration
def test_an_insert_refused_for_another_reason_is_not_a_taken_slug(api: TestClient) -> None:
    """An owner removed while their token still works: a server error, not a 409 on `/slug`."""
    removed = bearer(token("owner", client=None, sub=str(uuid.uuid4())))
    body = {"name": f"Orphan {RUN}", "template_key": "matrix-retail"}
    response = api.post("/owner/clients", json=body, headers=removed)
    assert response.status_code == 500, response.text  # logged with the constraint name
    count = "select count(*) as n from platform.clients where slug = :s"
    assert asyncio.run(sql(count, s=f"orphan-{RUN}"))[0]["n"] == 0


@pytest.mark.integration
def test_bad_input_is_422_on_the_field(api: TestClient) -> None:
    unknown = create(api, name=f"Third {RUN}", template_key="nope")
    assert unknown.status_code == 422
    assert unknown.json()["errors"][0]["path"] == "/template_key"
    no_slug = create(api, name="!!!")
    assert no_slug.status_code == 422 and no_slug.json()["errors"][0]["path"] == "/slug"
    bad = create(api, name="Fine", slug="Not A Slug", workspace_code="no spaces")
    assert bad.status_code == 422
    assert {e["path"] for e in bad.json()["errors"]} == {"/slug", "/workspace_code"}


@pytest.mark.integration
def test_retry_requeues_only_the_failed_step(api: TestClient) -> None:
    client = create(api, name=f"Retry {RUN}").json()
    asyncio.run(
        sql(
            "update platform.provisioning_steps set status = case"
            " when seq < 3 then 'done' when seq = 3 then 'failed' else 'pending' end"
            "::platform.step_status, attempts = case when seq = 3 then 5 else attempts end,"
            " last_error = case when seq = 3 then 'PATCH postgrest: 500' end"
            " where client_id = :id",
            id=client["id"],
        )
    )
    failed = "update platform.clients set status = 'failed' where id = :id"
    asyncio.run(sql(failed, id=client["id"]))
    before = {s["step"]: s for s in api.get(f"/owner/clients/{client['id']}").json()["steps"]}
    assert before["data_api_off"]["last_error"] == "PATCH postgrest: 500"

    cache = cache_overview(api)
    response = api.post(f"/owner/clients/{client['id']}/provisioning/retry")
    assert response.status_code == 200, response.text
    assert cache.answer is None
    after = {s["step"]: s for s in response.json()["steps"]}
    assert after["data_api_off"] | {"updated_at": None} == {
        **before["data_api_off"],
        "status": "pending",
        "attempts": 0,
        "last_error": None,
        "updated_at": None,
    }
    for step in clients.STEPS:
        if step != "data_api_off":
            assert after[step] == before[step]
    assert response.json()["status"] == "provisioning"

    nothing = api.post(f"/owner/clients/{client['id']}/provisioning/retry")
    assert nothing.status_code == 409


@pytest.mark.integration
def test_a_needs_human_step_is_retried_too_and_shows_its_click_path(api: TestClient) -> None:
    client = create(api, name=f"Human {RUN}").json()
    path = "Dashboard → zm-x → Integrations → Data API → off"
    asyncio.run(
        sql(
            "update platform.provisioning_steps set status = 'needs_human', last_error = :p"
            " where client_id = :id and step = 'data_api_off'",
            id=client["id"],
            p=path,
        )
    )
    steps = api.get(f"/owner/clients/{client['id']}").json()["steps"]
    assert [s["last_error"] for s in steps if s["status"] == "needs_human"] == [path]
    after = api.post(f"/owner/clients/{client['id']}/provisioning/retry").json()["steps"]
    assert [s["status"] for s in after if s["step"] == "data_api_off"] == ["pending"]


@pytest.mark.integration
def test_with_two_stuck_steps_retry_requeues_the_first_one_only(api: TestClient) -> None:
    client = create(api, name=f"Two stuck {RUN}").json()
    asyncio.run(
        sql(
            "update platform.provisioning_steps set status = case seq when 3 then 'needs_human'"
            " when 5 then 'failed' else 'done' end::platform.step_status where client_id = :id",
            id=client["id"],
        )
    )
    url = f"/owner/clients/{client['id']}/provisioning/retry"

    def stuck() -> dict[str, str]:
        steps = api.post(url).json()["steps"]
        return {s["step"]: s["status"] for s in steps if s["step"] in ("data_api_off", "registry")}

    assert stuck() == {"data_api_off": "pending", "registry": "failed"}
    assert stuck() == {"data_api_off": "pending", "registry": "pending"}
    assert api.post(url).status_code == 409


@pytest.mark.integration
def test_ready_clients_show_their_releases_newest_first(api: TestClient) -> None:
    client = create(api, name=f"Ready {RUN}").json()
    for v in (1, 2):
        asyncio.run(
            sql(
                "insert into platform.releases (client_id, version, deployment_id,"
                " workflow_sha256) values (:id, :v, :d, 'x')",
                id=client["id"],
                v=v,
                d=f"dep-{v}",
            )
        )
    detail = api.get(f"/owner/clients/{client['id']}").json()
    assert [(r["version"], r["deployment_id"]) for r in detail["releases"]] == [
        (2, "dep-2"),
        (1, "dep-1"),
    ]
    listed = {c["id"]: c for c in api.get("/owner/clients").json()}
    assert listed[client["id"]]["last_release"] == 2


@pytest.mark.integration
def test_an_unknown_client_is_404(api: TestClient) -> None:
    assert api.get(f"/owner/clients/{uuid.uuid4()}").status_code == 404
    assert api.post(f"/owner/clients/{uuid.uuid4()}/provisioning/retry").status_code == 404


@pytest.mark.integration
def test_each_client_shows_its_newest_engine_history_reading(api: TestClient) -> None:
    """Two clients, each with its own readings: the detail shows that client's newest (S3-60)."""
    one, two = (create(api, name=f"History {n} {RUN}").json() for n in ("one", "two"))
    assert api.get(f"/owner/clients/{one['id']}").json()["engine_history"] is None
    rows = [
        (one, "2026-12-05T03:00:00+00:00", GB, GB),
        (one, "2026-12-06T03:00:00+00:00", 2 * GB, 8 * GB),  # the newest: 2 GB used of 8
        (two, "2026-12-06T03:00:00+00:00", 3 * GB, 4 * GB),  # 75%: warned
    ]
    for client, at, used, disk in rows:
        asyncio.run(
            sql(
                "insert into platform.engine_history (client_id, measured_at, operaton_bytes,"
                " history_bytes, database_bytes, rows_30d, growth_bytes_30d, disk_bytes,"
                " disk_used_bytes, largest) values (:id, :at, 100, 90, 200, 5, 30, :disk, :used,"
                " cast(:largest as jsonb))",
                id=client["id"],
                at=datetime.fromisoformat(at),
                disk=disk,
                used=used,
                largest='[{"name": "act_hi_detail", "bytes": 60, "rows": 10, "rows_30d": 2}]',
            )
        )
    first = api.get(f"/owner/clients/{one['id']}").json()["engine_history"]
    assert (first["disk_share"], first["disk_warning"]) == (0.25, False)
    assert first["history_bytes"] == 90 and first["growth_bytes_30d"] == 30
    assert first["largest"] == [{"name": "act_hi_detail", "bytes": 60, "rows": 10, "rows_30d": 2}]
    second = api.get(f"/owner/clients/{two['id']}").json()["engine_history"]
    assert (second["disk_share"], second["disk_warning"]) == (0.75, True)


def ready(client_id: str) -> None:
    asyncio.run(
        sql(
            "update platform.provisioning_steps set status = 'done' where client_id = :id;",
            id=client_id,
        )
    )
    asyncio.run(sql("update platform.clients set status = 'ready' where id = :id", id=client_id))


@pytest.mark.integration
def test_revoke_turns_access_off_and_resume_turns_it_back_on(api: TestClient) -> None:
    client = create(api, name=f"Unpaid {RUN}").json()
    url = f"/owner/clients/{client['id']}"
    assert api.post(f"{url}/revoke").status_code == 409  # still provisioning
    ready(client["id"])

    cache = cache_overview(api)
    revoked = api.post(f"{url}/revoke")
    assert revoked.status_code == 200, revoked.text
    assert revoked.json()["status"] == "revoked" and cache.answer is None
    assert [s["status"] for s in revoked.json()["steps"]] == ["done"] * len(clients.STEPS)
    assert api.post(f"{url}/revoke").status_code == 409

    resumed = api.post(f"{url}/resume")
    assert resumed.status_code == 200 and resumed.json()["status"] == "ready"
    assert api.post(f"{url}/resume").status_code == 409  # not revoked any more


@pytest.mark.integration
def test_release_sets_releasing_and_queues_the_release_step_after_provisioning(
    api: TestClient,
) -> None:
    """Issue 363: a new client is a rehearsal; Release queues the worker's step after its own."""
    client = create(api, name=f"Launch {RUN}").json()
    url = f"/owner/clients/{client['id']}"
    assert client["stage"] == "rehearsal"
    refused = api.post(f"{url}/release")
    assert (refused.status_code, refused.json()["detail"]) == (
        409,
        "Only a ready client can be released",
    )
    ready(client["id"])

    cache = cache_overview(api)
    queued = api.post(f"{url}/release", json={"delete_lists": ["vendors"]})
    assert queued.status_code == 202, queued.text
    body = queued.json()
    assert (body["status"], body["stage"], cache.answer) == ("ready", "releasing", None)
    steps = [(s["seq"], s["step"], s["status"]) for s in body["steps"]]
    assert steps[-1] == (len(clients.STEPS) + 1, "release_to_client", "pending")
    assert api.post(f"{url}/release").json()["steps"] == body["steps"]  # again: nothing new
    # issue 736: the first choice is the step's, whatever is asked while it runs
    chosen = "select delete_lists from platform.provisioning_steps where client_id = :id"
    chosen += " and step = 'release_to_client'"
    assert asyncio.run(sql(chosen, id=client["id"])) == [{"delete_lists": ["vendors"]}]
    same = api.post(f"{url}/release", json={"delete_lists": ["vendors", "vendors"]})
    assert same.status_code == 202
    other = api.post(f"{url}/release", json={"delete_lists": []})
    assert other.status_code == 409 and "already being released" in other.json()["detail"]
    assert asyncio.run(sql(chosen, id=client["id"])) == [{"delete_lists": ["vendors"]}]

    # a step queued under the name before #736 is that client's release: no second one
    rename = "update platform.provisioning_steps set step = 'release' where client_id = :id"
    asyncio.run(sql(f"{rename} and step = 'release_to_client'", id=client["id"]))
    again = api.post(f"{url}/release", json={"delete_lists": ["vendors"]}).json()["steps"]
    assert [s["step"] for s in again] == [*clients.STEPS, "release"]

    asyncio.run(sql("update platform.clients set stage = 'live' where id = :id", id=client["id"]))
    live = api.post(f"{url}/release")
    assert (live.status_code, live.json()["detail"]) == (409, "This client is already live")
    assert api.post(f"/owner/clients/{uuid.uuid4()}/release").status_code == 404


@pytest.mark.integration
def test_delete_needs_the_slug_typed_and_queues_the_delete_step_alone(api: TestClient) -> None:
    client = create(api, name=f"Gone {RUN}").json()
    url = f"/owner/clients/{client['id']}"
    ready(client["id"])

    wrong = api.post(f"{url}/delete", json={"confirm": "nope"})
    assert wrong.status_code == 422 and wrong.json()["errors"][0]["path"] == "/confirm"
    assert api.get(url).json()["status"] == "ready"

    cache = cache_overview(api)
    queued = api.post(f"{url}/delete", json={"confirm": client["slug"]})
    assert queued.status_code == 202, queued.text
    body = queued.json()
    assert body["status"] == "deleting" and cache.answer is None
    assert [(s["step"], s["status"]) for s in body["steps"]] == [("delete", "pending")]
    again = api.post(f"{url}/delete", json={"confirm": client["slug"]})
    assert again.status_code == 409
    assert api.post(f"{url}/revoke").status_code == 409  # a delete is final


@pytest.mark.integration
def test_delete_waits_for_a_running_provisioning_step(api: TestClient) -> None:
    client = create(api, name=f"Busy {RUN}").json()
    asyncio.run(
        sql(
            "update platform.provisioning_steps set status = 'running'"
            " where client_id = :id and seq = 1",
            id=client["id"],
        )
    )
    refused = api.post(f"/owner/clients/{client['id']}/delete", json={"confirm": client["slug"]})
    assert refused.status_code == 409
    assert api.get(f"/owner/clients/{client['id']}").json()["status"] == "provisioning"


@pytest.mark.integration
def test_lifecycle_routes_404_for_an_unknown_client(api: TestClient) -> None:
    url = f"/owner/clients/{uuid.uuid4()}"
    assert api.post(f"{url}/revoke").status_code == 404
    assert api.post(f"{url}/resume").status_code == 404
    assert api.post(f"{url}/delete", json={"confirm": "x"}).status_code == 404
