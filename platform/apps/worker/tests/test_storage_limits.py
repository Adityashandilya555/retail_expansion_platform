"""Issue 752: a client's storage takes what its draft needs. The Management API and Storage are
stood in for; the registry's side is in the API's test_storage_limits_integration.py."""

import asyncio
import json
import threading

import httpx
import pytest
import respx

import zm_worker.__main__ as worker_main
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


@pytest.mark.parametrize(("own", "both"), [(None, 500), (100 * MB, 100)])
@respx.mock
def test_nothing_that_takes_it_already_is_touched(own: int | None, both: int) -> None:
    """Never lowered: a project of 500 MB and a bucket of 100 stay for a draft that needs 80."""
    plan()
    respx.get(CONFIG).mock(return_value=limit(500))
    respx.get(BUCKET).respond(json={"file_size_limit": own})
    assert to(80) == Found(both, "pro")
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


@respx.mock
def test_what_is_kept_is_what_both_the_project_and_the_bucket_take() -> None:
    """Else a later, bigger upload would pass Publish and be refused by Storage."""
    plan()
    respx.get(CONFIG).mock(return_value=limit(100))
    respx.get(BUCKET).respond(json={"file_size_limit": 50 * MB})
    respx.put(BUCKET).respond(200)
    assert to(80) == Found(80, "pro")


def test_a_failed_look_is_tried_again_and_measuring_has_a_thread_of_its_own(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stop, seen = threading.Event(), []

    def answer() -> int:
        seen.append("answer")
        if len(seen) == 2:
            stop.set()
        raise RuntimeError("the registry is down")

    monkeypatch.setattr(storage_limits, "answer_once", answer)
    worker_main.storage_loop(stop, 0, False)
    assert seen == ["answer", "answer"]

    for name in worker_main.RECONCILE_ENV:
        monkeypatch.setenv(name, "x")
    slow = threading.Event()
    answered = threading.Event()
    monkeypatch.setattr(storage_limits, "measure_once", lambda: slow.wait(10) and 0)
    monkeypatch.setattr(storage_limits, "answer_once", lambda: answered.set() or 0)
    stop = threading.Event()
    threads = worker_main.start_storage(stop)
    assert answered.wait(5)  # while a client's files are still being summed
    slow.set()
    stop.set()
    for thread in threads:
        thread.join(5)


def test_a_slow_client_holds_up_no_other_and_only_so_many_go_at_once() -> None:
    """Greptile on issue 752's PR: one after another, a slow one gave the rest a 503."""
    most, now, ended = 0, 0, []

    async def go() -> None:
        slow = asyncio.Event()

        async def work(n: int) -> None:
            nonlocal most, now
            now += 1
            most = max(most, now)
            if n == 0:
                await slow.wait()
            await asyncio.sleep(0)
            now -= 1
            ended.append(n)
            if n == 1:
                raise RuntimeError("the registry went away")
            if len(ended) == 11:
                slow.set()

        with pytest.raises(RuntimeError, match="went away"):
            await storage_limits._side_by_side([work(n) for n in range(12)])

    asyncio.run(asyncio.wait_for(go(), timeout=10))
    assert ended[-1] == 0 and len(ended) == 12  # the slow one last, the others long before
    assert most == storage_limits.AT_ONCE
