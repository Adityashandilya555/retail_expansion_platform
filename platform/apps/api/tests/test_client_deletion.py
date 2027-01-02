"""Deleting a client waits a week (issue 704), on a real platform database: `pytest -m integration`
after dev-up.sh. No client's own database or engine is touched."""

import asyncio
import threading
import uuid
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import create_async_engine

from zm_api import client_deletion, client_log

from .test_owner_team import Us, us  # noqa: F401 (us: the fixture)
from .test_publish import PLATFORM_URL, platform_sql

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("real_owner_check")]


def sql(query: str, **params: Any) -> list[dict[str, Any]]:
    return asyncio.run(platform_sql(query, **params))


class Gone:
    """A client, and what is asked of it."""

    def __init__(self, us: Us, stage: str = "live", status: str = "ready") -> None:  # noqa: F811
        self.us, self.slug = us, f"gone-{uuid.uuid4().hex[:8]}"
        [row] = sql(
            "insert into platform.clients (slug, name, workspace_code, template_key, status, stage)"
            " values (:s, 'Example Retail', :w, 'qsr', cast(:st as platform.client_status),"
            " cast(:stage as platform.client_stage)) returning id",
            s=self.slug, w=self.slug, st=status, stage=stage,
        )  # fmt: skip
        self.id = row["id"]

    def do(self, auth: dict[str, str], what: str, **body: Any) -> Any:
        url = f"/owner/clients/{self.id}/{what}"
        return self.us.api.post(url, json=body or None, headers=auth)

    def delete(self, auth: dict[str, str]) -> Any:
        return self.do(auth, "delete", confirm=self.slug, reason="They closed")

    def status(self) -> str:
        return str(sql("select status from platform.clients where id = :c", c=self.id)[0]["status"])

    def log(self) -> list[tuple[str, str]]:
        rows = sql(
            "select what, by_name from platform.client_log where client_id = :c order by id",
            c=self.id,
        )
        return [(r["what"], r["by_name"]) for r in rows]

    def days(self, n: int) -> None:
        sql(
            "update platform.client_deletions set due_at = due_at - make_interval(days => :n)"
            " where client_id = :c",
            n=n, c=self.id,
        )  # fmt: skip

    def copied(self) -> None:
        sql(
            "insert into platform.client_copies (client_id, files_at, dump_at)"
            " values (:c, now(), now()) on conflict (client_id) do update"
            " set files_at = now(), dump_at = now()",
            c=self.id,
        )


def carry_on(copies: bool = True) -> list[uuid.UUID]:
    async def go() -> list[uuid.UUID]:
        engine = create_async_engine(PLATFORM_URL)
        try:
            return await client_deletion.carry_on(engine, copies)
        finally:
            await engine.dispose()

    return asyncio.run(go())


@pytest.fixture
def world(us: Us) -> Any:  # noqa: F811
    made: list[Gone] = []

    def make(**more: str) -> Gone:
        made.append(Gone(us, **more))
        return made[-1]

    yield make
    for one in made:
        sql("delete from platform.clients where id = :c", c=one.id)


def test_a_live_client_is_kept_a_week_and_can_be_kept_for_good(us: Us, world: Any) -> None:  # noqa: F811
    asha, ben, client = us.auth("asha"), us.auth("ben"), world()
    asked = client.delete(asha)
    assert asked.status_code == 202, asked.text
    body = asked.json()
    assert body["status"] == "revoked" and body["pause"]["reason"] == client_deletion.PAUSED
    assert (body["deletion"]["by_name"], body["deletion"]["reason"]) == ("Asha", "They closed")
    assert client.delete(ben).status_code == 409
    assert client.do(ben, "resume").status_code == 409  # only a cancel lets it go on
    client.days(6)
    assert client.id not in carry_on()
    for name in ("asha", "ben"):
        kinds = [m["kind"] for m in us.mail(name)]
        assert kinds == ["client_delete_asked", "client_delete_tomorrow"], name
    carry_on()
    assert len(us.mail("ben")) == 2  # said once
    kept = client.do(ben, "delete/cancel")
    assert kept.status_code == 202 and kept.json()["deletion"] is None
    assert kept.json()["pause"]["resume_at"]  # it goes on once the worker moved its dates
    assert client.do(ben, "delete/cancel").status_code == 409
    client_log = [("delete_asked", "Asha"), ("delete_cancelled", "Ben")]
    assert client.log() == client_log


def test_one_that_was_paused_stays_paused_when_it_is_kept(us: Us, world: Any) -> None:  # noqa: F811
    asha, client = us.auth("asha"), world()
    assert client.do(asha, "revoke", reason="A bill").status_code == 200
    assert client.delete(asha).json()["pause"]["reason"] == "A bill"
    kept = client.do(asha, "delete/cancel").json()
    assert (kept["status"], kept["pause"]["resume_at"]) == ("revoked", None)


def test_one_that_is_being_resumed_isnt_deleted_at_the_same_time(us: Us, world: Any) -> None:  # noqa: F811
    """The worker would let people in again, in the middle of its last week."""
    asha, client = us.auth("asha"), world()
    assert client.do(asha, "revoke", reason="A bill").status_code == 200
    assert client.do(asha, "resume").status_code == 202
    assert client.delete(asha).status_code == 409
    assert sql("select 1 from platform.client_deletions where client_id = :c", c=client.id) == []


def test_a_version_is_in_the_log_once_however_often_it_is_published(us: Us, world: Any) -> None:  # noqa: F811
    client = world()

    async def publish(version: str) -> None:
        engine = create_async_engine(PLATFORM_URL)
        try:
            async with engine.begin() as conn:
                await client_log.add(conn, client.id, "published", us.ids["asha"], version)
        finally:
            await engine.dispose()

    for version in ("v1", "v1", "v2"):
        asyncio.run(publish(version))
    assert client.log() == [("published", "Asha")] * 2


def test_after_the_week_it_goes_once_and_the_log_stays(us: Us, world: Any) -> None:  # noqa: F811
    asha, client = us.auth("asha"), world()
    client.delete(asha)
    client.days(30)  # the worker was off
    assert client.id not in carry_on(copies=False)
    page = us.api.get(f"/owner/clients/{client.id}", headers=asha).json()
    assert "aren't set up" in page["deletion"]["waits_for"]
    assert client.id not in carry_on()  # no copy of it yet
    client.copied()
    assert carry_on().count(client.id) == 1 and client.status() == "deleting"
    assert client.id not in carry_on()
    steps = sql("select step from platform.provisioning_steps where client_id = :c", c=client.id)
    assert [s["step"] for s in steps] == ["delete"]
    assert client.do(asha, "delete/cancel").status_code == 409
    # the worker's step, once the engine and the project are gone
    import psycopg

    from zm_worker.provision.runner import _forget

    dsn = PLATFORM_URL.replace("+asyncpg", "")
    with psycopg.connect(dsn, autocommit=True) as conn:
        _forget(conn, client.id)
    assert client.log() == [("delete_asked", "Asha"), ("deleted", "The platform")]
    found = us.api.get("/owner/client-log", params={"client_id": str(client.id)}, headers=asha)
    newest = found.json()[0]
    assert newest["detail"] == "Asked for by Asha: They closed" and newest["here"] is False
    assert us.mail("ben")[-1]["kind"] == "client_deleted"
    with pytest.raises(Exception, match="only added to"):
        sql("delete from platform.client_log where client_id = :c", c=client.id)


def test_a_cancel_and_the_removal_at_the_same_moment_one_wins(us: Us, world: Any) -> None:  # noqa: F811
    asha = us.auth("asha")
    for _ in range(5):
        client = world()
        client.delete(asha)
        client.days(8)
        client.copied()
        won: dict[str, Any] = {}
        both = [
            threading.Thread(target=lambda c=client, w=won: w.update(gone=c.id in carry_on())),
            threading.Thread(
                target=lambda c=client, w=won: w.update(
                    kept=c.do(asha, "delete/cancel").status_code == 202
                )
            ),
        ]
        for t in both:
            t.start()
        for t in both:
            t.join()
        assert won["gone"] != won["kept"], won
        assert (client.status() == "deleting") is won["gone"]


def test_one_that_was_never_live_goes_at_once_with_its_name_on_it(us: Us, world: Any) -> None:  # noqa: F811
    asha, client = us.auth("asha"), world(stage="rehearsal")
    gone = client.delete(asha)
    assert gone.status_code == 202 and client.status() == "deleting"
    assert gone.json()["deletion"] is None and client.log() == [("delete_asked", "Asha")]
    assert [m["kind"] for m in us.mail("ben")] == ["client_delete_now"]  # and Ben hears of it now
    other = world()
    missing = other.do(asha, "delete", confirm=other.slug)
    assert missing.status_code == 422  # a reason is asked for
