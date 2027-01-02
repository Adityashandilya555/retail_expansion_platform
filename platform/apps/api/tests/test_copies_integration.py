"""A client whose database was restored, and the console's view of the copies (issue 701), on a real
platform database and the isolation client's vault: `pytest -m integration` after dev-up.sh."""

import asyncio
import uuid
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from zm_worker.copies import marks, nightly

from .test_client_deletion import Gone, sql
from .test_owner_team import Us, us  # noqa: F401 (us: the fixture)
from .test_publish import PLATFORM_URL, register, vault_sql
from .test_tasks import Stack

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("real_owner_check")]


def watch(slug: str) -> tuple[bool, set[str]]:
    async def go() -> tuple[bool, set[str]]:
        engine = create_async_engine(PLATFORM_URL)
        try:
            async with Stack() as stack:
                return await marks.watch(await stack.ctx(slug), engine), await marks.held(engine)
        finally:
            await engine.dispose()

    return asyncio.run(go())


def test_a_database_that_went_back_holds_the_cleanup_until_a_person_allows_it(us: Us) -> None:  # noqa: F811
    asha = us.auth("asha")
    client_id, slug = asyncio.run(register("copies", "qsr"))
    try:
        vault_sql("qsr", "update app.time_mark set mark = 40")
        assert watch(slug) == (False, set()) or not watch(slug)[0]
        [(before,)] = vault_sql("qsr", "select mark from app.time_mark")
        assert before > 40
        vault_sql("qsr", "update app.time_mark set mark = 12")  # restored to an hour ago
        held, all_held = watch(slug)
        assert held and slug in all_held
        assert watch(slug)[0]  # and it stays so
        assert [m["kind"] for m in us.mail("ben")] == ["client_went_back"]  # said once
        seen = us.api.get("/owner/copies", headers=asha).json()["clients"]
        assert next(c for c in seen if c["client_id"] == str(client_id))["held_since"]
        allow = f"/owner/clients/{client_id}/allow-cleanup"
        assert us.api.post(allow, headers=asha).status_code == 204
        assert us.api.post(allow, headers=asha).status_code == 409
        assert not watch(slug)[0] and slug not in watch(slug)[1]
    finally:
        sql("delete from platform.clients where id = :c", c=client_id)
        vault_sql("qsr", "update app.time_mark set mark = 0")


def test_a_live_client_with_no_good_copy_is_named(us: Us) -> None:  # noqa: F811
    asha, client = us.auth("asha"), Gone(us)
    try:

        def seen() -> dict[str, Any] | None:
            found = us.api.get("/owner/copies", headers=asha).json()["clients"]
            return next((c for c in found if c["client_id"] == str(client.id)), None)

        assert seen() is None  # two days old at most: its first night may still come
        sql("update platform.clients set created_at = now() - interval '3 days' where id = :c",
            c=client.id)  # fmt: skip
        assert (seen() or {})["late"]
        client.copied()
        assert seen() is None
        sql("update platform.client_copies set dump_at = now() - interval '49 hours', error = 'E'"
            " where client_id = :c", c=client.id)  # fmt: skip
        assert (seen() or {})["error"] == "E"
    finally:
        sql("delete from platform.clients where id = :c", c=client.id)
    assert uuid.UUID(str(client.id))


def test_a_half_that_was_never_copied_is_late_and_a_deleted_clients_folder_is_found(us: Us) -> None:  # noqa: F811
    client = Gone(us)

    async def asked(query: str) -> list[Any]:
        engine = create_async_engine(PLATFORM_URL)
        try:
            async with engine.begin() as conn:
                return list((await conn.execute(text(query))).scalars())
        finally:
            await engine.dispose()

    try:
        sql("update platform.clients set name = :n, created_at = now() - interval '3 days'"
            " where id = :c", n=client.slug, c=client.id)  # fmt: skip
        client.copied()
        assert client.slug not in asyncio.run(asked(nightly._LATE))
        sql("update platform.client_copies set files_at = null where client_id = :c", c=client.id)
        assert client.slug in asyncio.run(asked(nightly._LATE))
        sql("insert into platform.client_log (client_id, name, slug, what, by_name)"
            " values (:c, 'x', 'x', 'deleted', 'x')", c=client.id)  # fmt: skip
        assert client.id not in asyncio.run(asked(nightly._GONE))
    finally:
        sql("delete from platform.clients where id = :c", c=client.id)
    assert client.id in asyncio.run(asked(nightly._GONE))
