"""Issue 752 on a real registry, client database and engine: `pytest -m integration`.
A Publish leaves the size it needs, the worker answers it, and the files are measured. Supabase's
Management API and Storage are stood in for."""

import asyncio
import threading
import uuid
from collections.abc import Callable, Iterator
from dataclasses import replace
from typing import Any

import httpx
import pytest
import respx
from sqlalchemy import text

from zm_api import secrets
from zm_api import storage_limits as storage_limits_api
from zm_api.context import PlatformRegistry
from zm_api.errors import ServiceUnavailable
from zm_api.registry import from_row
from zm_worker import storage_limits

from .test_checks_integration import Site, make  # noqa: F401
from .test_publish import platform_sql, vault_sql

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("real_checks")]

REF = "abcdefghijklmnopqrst"
MGMT = "https://api.supabase.com"
CONFIG = f"{MGMT}/v1/projects/{REF}/config/storage"
MB = storage_limits.MB


@pytest.fixture
def cloud(
    make: Callable[..., Site],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> Site:
    """A client in rehearsal on a Supabase project, with an upload of up to 80 MB."""
    monkeypatch.setenv("SUPABASE_ORG_ID", "ours")
    s = make("rehearsal")
    [row] = asyncio.run(platform_sql("select secrets from platform.clients where id = :i", i=s.id))
    sealed = secrets.seal({**secrets.unseal(row["secrets"]), "service_role_key": "k"})
    asyncio.run(
        platform_sql(
            "update platform.clients set supabase_ref = :r, secrets = :s where id = :i",
            r=REF, s=sealed, i=s.id,
        )
    )  # fmt: skip
    s.doc["fields"]["fire_noc"]["document"]["max_mb"] = 80
    s.save()
    return s


@pytest.fixture
def supabase() -> Iterator[respx.MockRouter]:
    """Its Management API and the project's Storage; everything else goes through (the engine)."""
    with respx.mock(assert_all_called=False) as router:
        router.get(f"https://{REF}.supabase.co/storage/v1/bucket/files").respond(
            json={"file_size_limit": None}
        )
        router.route(host="localhost").pass_through()
        yield router


def worker(once: bool = True, measure: bool = False) -> int:
    """What the worker's thread does, once, or until it has answered somebody."""

    async def go() -> int:
        registry = PlatformRegistry()
        try:
            async with httpx.AsyncClient(base_url=MGMT) as mgmt:
                while not (done := await storage_limits.answer_requests(registry, mgmt)):
                    if once:
                        break
                    await asyncio.sleep(0.2)
                return done + (await storage_limits.measure_due(registry, mgmt) if measure else 0)
        finally:
            await registry.aclose()

    return asyncio.run(go())


def stored(s: Site) -> dict[str, Any]:
    [row] = asyncio.run(
        platform_sql(
            "select c.upload_limit_mb, c.storage_plan, s.* from platform.clients c"
            " left join platform.client_storage s on s.client_id = c.id where c.id = :i",
            i=s.id,
        )
    )
    return row


def answered(s: Site, status: int) -> dict[str, Any]:
    """A Publish while the worker runs beside it."""
    beside = threading.Thread(target=worker, args=(False,), daemon=True)
    beside.start()
    out = s.call("POST", "/publish", status)
    beside.join(timeout=30)
    assert not beside.is_alive()
    return out


def test_publish_has_the_limit_raised_and_goes_on(cloud: Site, supabase: respx.MockRouter) -> None:
    supabase.get(f"{MGMT}/v1/organizations/ours").respond(json={"plan": "pro"})
    sizes = [httpx.Response(200, json={"fileSizeLimit": n * MB}) for n in (50, 80)]
    supabase.get(CONFIG).mock(side_effect=sizes)
    patch = supabase.patch(CONFIG).respond(200)
    answered(cloud, 200)
    assert patch.call_count == 1
    row = stored(cloud)
    assert (row["upload_limit_mb"], row["storage_plan"]) == (80, "pro")
    assert (row["wanted_mb"], row["wanted_at"], row["problem"]) == (None, None, None)
    cloud.doc["fields"]["fire_noc"]["label"] = "Fire certificate"
    cloud.save()
    cloud.call("POST", "/publish")  # known to do: nobody is asked


def test_a_reading_that_began_before_a_raise_doesnt_undo_it(
    cloud: Site, supabase: respx.MockRouter
) -> None:
    """Greptile on issue 752's PR: the daily reading saved the old limit after Publish's answer."""

    async def raised(_request: httpx.Request) -> httpx.Response:
        await platform_sql(
            "update platform.clients set upload_limit_mb = 80 where id = :i", i=cloud.id
        )
        return httpx.Response(200, json={"fileSizeLimit": 50 * MB})

    supabase.get(f"{MGMT}/v1/organizations/ours").respond(json={"plan": "pro"})
    supabase.get(CONFIG).mock(side_effect=raised)
    assert worker(measure=True) >= 1
    assert stored(cloud)["upload_limit_mb"] == 80
    assert stored(cloud)["measured_at"] is not None  # the space it takes was kept


def test_a_plan_that_doesnt_allow_it_stops_publish_and_changes_nothing(
    cloud: Site, supabase: respx.MockRouter
) -> None:
    supabase.get(f"{MGMT}/v1/organizations/ours").respond(json={"plan": "free"})
    supabase.get(CONFIG).respond(json={"fileSizeLimit": 50 * MB})
    supabase.patch(CONFIG).respond(402, json={"message": "no"})
    refused = answered(cloud, 422)
    [error] = refused["errors"]
    assert error["path"] == "fields.fire_noc.document.max_mb"
    assert "at most 50 MB" in error["message"] and "(free)" in error["message"]
    assert vault_sql("qsr", "select count(*) from app.releases") == [(0,)]
    # and from now on it is said while building; a smaller upload publishes
    assert "storage_limit" in cloud.stopping()
    cloud.doc["fields"]["fire_noc"]["document"]["max_mb"] = 50
    cloud.save()
    assert "storage_limit" not in cloud.stopping()
    cloud.call("POST", "/publish")


def test_supabase_down_is_said_and_the_next_publish_goes_through(
    cloud: Site, supabase: respx.MockRouter
) -> None:
    supabase.get(CONFIG).respond(503)
    said = answered(cloud, 503)["detail"]
    assert "publish again in a minute" in said
    assert stored(cloud)["problem"] == "HTTPStatusError"
    supabase.get(f"{MGMT}/v1/organizations/ours").respond(json={"plan": "pro"})
    supabase.get(CONFIG).respond(json={"fileSizeLimit": 100 * MB})
    answered(cloud, 200)


def test_the_files_are_measured_once_a_day_and_shown_to_the_owner(
    cloud: Site, supabase: respx.MockRouter
) -> None:
    supabase.get(f"{MGMT}/v1/organizations/ours").respond(json={"plan": "free"})
    supabase.get(CONFIG).respond(json={"fileSizeLimit": 50 * MB})
    add = (
        "insert into app.files (flow_key, task_def_key, field, key, name, size_bytes, uploaded_by,"
        " status, sha256, confirmed_at) values ('f', 'start', 'x', %s, 'n', %s, %s, %s, 'h',"
        " now() - %s::interval)"
    )
    try:
        for size, status, age in (
            (300 * MB, "confirmed", "1 day"),
            (600 * MB, "confirmed", "90 days"),
            (900 * MB, "rejected", "1 day"),  # not kept
        ):
            vault_sql("qsr", add, f"t752/{uuid.uuid4()}", size, uuid.uuid4(), status, age)
        assert worker(measure=True) >= 1
        found = cloud.call("GET", "")["storage"]
        assert (found["used_bytes"], found["growth_bytes_30d"]) == (900 * MB, 300 * MB)
        assert (found["plan"], found["upload_limit_mb"]) == ("free", 50)
        assert found["warning"] and found["share"] == 0.8789  # of the 1 GB of the free plan
        # a local client's files are on no plan
        [local] = asyncio.run(
            platform_sql(
                "insert into platform.clients (slug, name, workspace_code, template_key, status)"
                " values (:s, 'Local', :c, 'qsr', 'new') returning id",
                s=(slug := f"l752-{uuid.uuid4().hex[:6]}"), c=slug.upper(),
            )
        )  # fmt: skip
        asyncio.run(
            platform_sql(
                "insert into platform.client_storage (client_id, used_bytes, growth_bytes_30d,"
                " measured_at) values (:i, 5000000000, 0, now())",
                i=local["id"],
            )
        )
        assert cloud.call("GET", "")["storage"]["all_used_bytes"] == 900 * MB
        asyncio.run(platform_sql("delete from platform.clients where id = :i", i=local["id"]))
        before = stored(cloud)["measured_at"]
        worker(measure=True)
        assert stored(cloud)["measured_at"] == before
    finally:
        vault_sql("qsr", "delete from app.files where key like 't752/%%'")


def test_a_draft_made_bigger_while_it_is_published_is_asked_about_again(cloud: Site) -> None:
    async def settle(mb: int | None) -> Any:
        registry = PlatformRegistry()
        try:
            async with registry.engine().begin() as conn:
                await conn.execute(
                    text("update platform.clients set upload_limit_mb = :m where id = :i"),
                    {"m": mb, "i": cloud.id},
                )
                row = await conn.execute(
                    text("select * from platform.clients where id = :i"), {"i": cloud.id}
                )
                found = from_row(row.mappings().one())
            old = replace(found, upload_limit_mb=1)
            return await storage_limits_api.settled(registry.engine(), old, cloud.doc)
        finally:
            await registry.aclose()

    assert asyncio.run(settle(80)).upload_limit_mb == 80
    with pytest.raises(ServiceUnavailable, match="try again"):
        asyncio.run(settle(50))


def test_a_local_clients_page_opens_with_no_client_on_supabase(
    make: Callable[..., Site],  # noqa: F811
) -> None:
    s = make("rehearsal")
    assert worker(measure=True) >= 1
    found = s.call("GET", "")["storage"]
    assert (found["all_used_bytes"], found["warning"], found["plan"]) == (0, False, None)
