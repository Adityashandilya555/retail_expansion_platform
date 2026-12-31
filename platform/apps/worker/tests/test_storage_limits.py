"""Issue 752: a client's storage takes what its draft needs. The Management API and Storage are
stood in for; the registry's side is in the API's test_storage_limits_integration.py."""

import asyncio
import json

import httpx
import pytest
import respx

from zm_worker import storage_limits
from zm_worker.storage_limits import MB, Found, raise_to

REF = "abcdefghijklmnopqrst"
MGMT = "https://api.supabase.com"
CONFIG = f"{MGMT}/v1/projects/{REF}/config/storage"
BUCKET = f"https://{REF}.supabase.co/storage/v1/bucket/files"


@pytest.fixture(autouse=True)
def org(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SUPABASE_ORG_ID", "ours")


def limit(mb: int) -> httpx.Response:
    return httpx.Response(200, json={"fileSizeLimit": mb * MB})


def to(mb: int) -> Found:
    async def go() -> Found:
        async with httpx.AsyncClient(base_url=MGMT) as mgmt, httpx.AsyncClient() as http:
            return await raise_to(mgmt, http, REF, "key", mb, pause=0)

    return asyncio.run(go())


def plan(name: str = "pro") -> None:
    respx.get(f"{MGMT}/v1/organizations/ours").respond(json={"plan": name})


@respx.mock
def test_a_lower_limit_is_raised_on_the_project_then_on_the_bucket() -> None:
    plan()
    respx.get(CONFIG).mock(side_effect=[limit(50), limit(80)])
    patch = respx.patch(CONFIG).respond(200)
    respx.get(BUCKET).respond(json={"file_size_limit": 50 * MB})
    # Storage takes up the project's new limit a little later
    put = respx.put(BUCKET).mock(
        side_effect=[
            httpx.Response(400, json={"statusCode": "413"}), httpx.Response(200, json={}),
        ]
    )  # fmt: skip
    assert to(80) == Found(80, "pro")
    assert json.loads(patch.calls.last.request.content) == {"fileSizeLimit": 80 * MB}
    saved = json.loads(put.calls.last.request.content)
    assert saved["file_size_limit"] == 80 * MB and saved["public"] is False
    assert put.call_count == 2


@pytest.mark.parametrize("own", [None, 100 * MB])
@respx.mock
def test_nothing_that_takes_it_already_is_touched(own: int | None) -> None:
    """Never lowered: a project of 500 MB and a bucket of 100 stay for a draft that needs 80."""
    plan()
    respx.get(CONFIG).mock(return_value=limit(500))
    respx.get(BUCKET).respond(json={"file_size_limit": own})
    assert to(80) == Found(500, "pro")
    assert {c.request.method for c in respx.calls} == {"GET"}


@respx.mock
def test_a_plan_that_doesnt_allow_it_changes_nothing() -> None:
    plan("free")
    respx.get(CONFIG).mock(return_value=limit(50))
    respx.patch(CONFIG).respond(402, json={"message": "not on this plan"})
    assert to(80) == Found(50, "free", refused=True)
    assert not [c for c in respx.calls if "/storage/v1/" in str(c.request.url)]


@respx.mock
def test_supabase_down_is_an_error_and_an_unknown_plan_isnt() -> None:
    respx.get(f"{MGMT}/v1/organizations/ours").respond(500)
    respx.get(CONFIG).mock(return_value=limit(100))
    respx.get(BUCKET).respond(json={"file_size_limit": None})
    assert to(80) == Found(100, None)
    respx.get(CONFIG).respond(503)
    with pytest.raises(httpx.HTTPStatusError):
        to(80)


@respx.mock
def test_a_raise_that_didnt_take_is_an_error() -> None:
    plan()
    respx.get(CONFIG).mock(return_value=limit(50))
    respx.patch(CONFIG).respond(200)
    with pytest.raises(RuntimeError, match="only 50 MB"):
        to(80)


def test_the_loop_measures_first_then_only_looks_for_requests(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading

    import zm_worker.__main__ as worker_main

    stop, seen = threading.Event(), []

    def once(measure: bool = False) -> int:
        seen.append(measure)
        if len(seen) == 3:
            stop.set()
        if len(seen) == 2:
            raise RuntimeError("the registry is down")  # logged, and tried again
        return 0

    monkeypatch.setattr(storage_limits, "run_once", once)
    worker_main.storage_loop(stop, every=0)
    assert seen == [True, False, False]
