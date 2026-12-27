"""The rehearsal cast (#359) on the local stack: `pytest -m integration` after scripts/dev-up.sh.

A rehearsal client on the qsr vault and engine, with matrix-retail published. The owner sets the
test password and creates the cast: one member per persona, mirrored into Operaton; a second run
creates nobody. Members sign in with the test password and see their own level's steps; the
Management L1 member is the test client admin."""

import argparse
import asyncio
import json
import uuid
from collections.abc import Iterator
from dataclasses import dataclass

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient

from zm_api.main import create_app
from zm_api.publish import publish
from zm_api.releases import cache_clear
from zm_api.users import create_owner

from .conftest import bearer, eventually, token
from .test_publish import INI, engine_client, platform_sql, register, vault_sql
from .test_tasks import START, Stack, env_vars
from .test_tasks_unit import matrix_retail

pytestmark = pytest.mark.integration

VAULT = "qsr"
TABLES = ("app.cases", "app.case_counters", "app.releases", "app.drafts")


@pytest.fixture(autouse=True)
def env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Replaces conftest's per-test key: the registry row is sealed with test_tasks' KEY."""
    for k, v in env_vars().items():
        monkeypatch.setenv(k, v)


def clear_vault() -> None:
    for table in TABLES:
        vault_sql(VAULT, f"delete from {table}")
    vault_sql(VAULT, "delete from app.users where email like %s", "%.rehearsal.test")


@dataclass
class World:
    http: TestClient
    client_id: uuid.UUID
    slug: str
    owner: dict[str, str]

    def path(self, tail: str) -> str:
        return f"/owner/clients/{self.client_id}/rehearsal/{tail}"

    def email(self, local: str) -> str:
        return f"{local}@{self.slug}.rehearsal.test"

    def sign_in(self, local: str, password: str) -> dict[str, str]:
        body = {
            "workspace_code": self.slug.upper(),
            "email": self.email(local),
            "password": password,
        }
        response = self.http.post("/auth/login", json=body)
        assert response.status_code == 200, response.text
        return bearer(response.json()["access_token"])


@pytest.fixture(scope="module")
def world() -> Iterator[World]:
    with pytest.MonkeyPatch.context() as mp:
        for k, v in env_vars().items():
            mp.setenv(k, v)
        cfg = Config(str(INI))
        cfg.cmd_opts = argparse.Namespace(x=["db=platform"])
        command.upgrade(cfg, "head")
        clear_vault()
        cache_clear()

        async def setup() -> tuple[uuid.UUID, str, uuid.UUID]:
            client_id, slug = await register(VAULT, VAULT, stage="rehearsal")
            vault_sql(
                VAULT,
                "insert into app.drafts (id, workflow, template_key) values (1, %s::jsonb, 'x')",
                json.dumps(matrix_retail()),
            )
            async with Stack() as stack:
                await publish(await stack.ctx(slug), stack.registry.engine(), None)
                owner = await create_owner(stack.registry, f"owner+{slug}@cast.test", "O", "x" * 16)
            return client_id, slug, owner

        client_id, slug, owner = asyncio.run(setup())
        try:
            with TestClient(create_app(), base_url="https://testserver") as http:
                owner_token = bearer(token("owner", client=None, sub=str(owner)))
                yield World(http, client_id, slug, owner_token)
        finally:
            asyncio.run(platform_sql("delete from platform.clients where id = :id", id=client_id))
            asyncio.run(platform_sql("delete from platform.owners where id = :id", id=owner))
            clear_vault()
            cache_clear()
            with engine_client(VAULT) as op:
                for d in op.get("deployment", params={"name": f"{slug}-release"}).json():
                    op.delete(f"deployment/{d['id']}", params={"cascade": "true"})


def test_the_cast_needs_the_test_password_first(world: World) -> None:
    response = world.http.post(world.path("cast"), headers=world.owner)
    assert response.status_code == 409, response.text


def test_the_cast_is_one_member_per_persona_and_a_second_run_adds_nobody(world: World) -> None:
    password = world.http.post(world.path("password"), headers=world.owner).json()["password"]
    first = world.http.post(world.path("cast"), headers=world.owner)
    assert first.status_code == 200, first.text
    cast = {m["email"]: m for m in first.json()}
    assert len(cast) == 13 and all(
        m["rehearsal"] and m["status"] == "active" for m in cast.values()
    )
    again = world.http.post(world.path("cast"), headers=world.owner).json()
    assert sorted(m["id"] for m in again) == sorted(m["id"] for m in cast.values())
    listed = world.http.get(world.path("members"), headers=world.owner).json()
    assert {m["email"] for m in listed} == set(cast)

    legal1, legal2 = cast[world.email("legal.l1")], cast[world.email("legal.l2")]
    assert [(m["department"], m["level"]) for m in legal1["memberships"]] == [("legal", 1)]
    assert legal1["reports_to"] == legal2["id"]
    with engine_client(VAULT) as op:
        groups = op.get("group", params={"member": legal1["id"]}).json()
    assert {g["id"] for g in groups} == {"legal__L1"}

    # each member signs in with the test password and sees their own level's steps
    bd1 = world.sign_in("bd.l1", password)
    started = world.http.post(
        "/app/cases", json={"flow": "store_launch", "values": START}, headers=bd1
    )
    assert started.status_code == 201, started.text

    def inbox(who: dict[str, str]) -> set[str]:
        return {t["form_key"] for t in world.http.get("/app/tasks", headers=who).json()}

    # an L1's site goes to BD L2 for review first: their inbox, not L1's nor Legal L1's
    assert "zm:bd_review_draft" in eventually(lambda: inbox(world.sign_in("bd.l2", password)))
    assert "zm:bd_review_draft" not in inbox(bd1) | inbox(world.sign_in("legal.l1", password))

    # the test client admin sees Admin and Import (the shell shows them to a client admin)
    admin = world.sign_in("management.l1", password)
    assert world.http.get("/app/me", headers=admin).json()["is_client_admin"] is True
    assert world.http.get("/app/admin/users", headers=admin).status_code == 200


def test_the_owner_adds_a_member_checked_against_the_draft(world: World) -> None:
    manager = next(
        m["id"]
        for m in world.http.get(world.path("members"), headers=world.owner).json()
        if m["email"] == world.email("legal.l2")
    )
    body = {"name": "Asha Rao", "department": "legal", "level": 1, "manager": manager}
    added = world.http.post(world.path("members"), json=body, headers=world.owner)
    assert added.status_code == 201, added.text
    assert (added.json()["email"], added.json()["reports_to"]) == (world.email("asha.rao"), manager)
    assert world.http.post(world.path("members"), json=body, headers=world.owner).status_code == 409
    admin = {"name": "Meera", "department": "management", "level": 1, "admin": True}
    added = world.http.post(world.path("members"), json=admin, headers=world.owner)
    assert (added.status_code, added.json()["is_client_admin"]) == (201, True), added.text
    wrong = {"name": "Ravi", "department": "legal", "level": 9}
    refused = world.http.post(world.path("members"), json=wrong, headers=world.owner)
    assert (refused.status_code, refused.json()["errors"][0]["path"]) == (422, "/level")


def test_making_the_cast_again_retires_who_the_draft_no_longer_needs(world: World) -> None:
    """Issue 529: a department leaves the draft and its test people leave with it, but nobody
    added by hand; it comes back, and so do they."""

    def cast() -> dict[str, dict[str, object]]:
        made = world.http.post(world.path("cast"), headers=world.owner)
        assert made.status_code == 200, made.text
        return {m["email"]: m for m in made.json()}

    def draft(workflow: dict[str, object]) -> None:
        vault_sql(VAULT, "update app.drafts set workflow = %s::jsonb", json.dumps(workflow))

    def groups(user_id: object) -> set[str]:
        with engine_client(VAULT) as op:
            return {g["id"] for g in op.get("group", params={"member": str(user_id)}).json()}

    password = world.http.get(world.path("password"), headers=world.owner).json()["password"]
    # `kitchen.l2`: the email the cast would give, but added by hand before it
    with_kitchen = matrix_retail()
    levels = [{"n": n, "name": f"Kitchen {n}"} for n in (1, 2)]
    with_kitchen["org"]["departments"].append(
        {"key": "kitchen", "name": "Kitchen", "levels": levels}
    )
    draft(with_kitchen)
    by_hand = {"name": "Kitchen L2", "department": "kitchen", "level": 2}
    added = world.http.post(world.path("members"), json=by_hand, headers=world.owner)
    assert (added.status_code, added.json()["email"]) == (201, world.email("kitchen.l2"))
    cook = cast()[world.email("kitchen.l1")]
    session = world.sign_in("kitchen.l1", password)
    assert groups(cook["id"]) == {"kitchen__L1"}

    draft(matrix_retail())
    left = cast()
    assert world.email("kitchen.l1") not in left and world.email("kitchen.l2") in left
    assert world.email("legal.l1") in left
    status = "select status, cast_as from app.users where id = %s"
    assert vault_sql(VAULT, status, cook["id"]) == [("deactivated", "retired")]
    assert vault_sql(VAULT, status, added.json()["id"]) == [("active", None)]
    assert groups(cook["id"]) == set()
    assert world.http.get("/app/tasks", headers=session).status_code == 401

    draft(with_kitchen)
    back = cast()[world.email("kitchen.l1")]
    assert (back["id"], back["status"]) == (cook["id"], "active")
    assert groups(cook["id"]) == {"kitchen__L1"}
    world.sign_in("kitchen.l1", password)
    draft(matrix_retail())
    cast()
    # activated by hand, they are the owner's: a cast that needs them doesn't take them back
    vault_sql(VAULT, "update app.users set status = 'active' where id = %s", cook["id"])
    draft(with_kitchen)
    cast()
    draft(matrix_retail())
    assert world.email("kitchen.l1") in cast()
    assert vault_sql(VAULT, status, cook["id"]) == [("active", "retired")]
    vault_sql(VAULT, "update app.users set status = 'deactivated' where id = %s", cook["id"])


def test_a_person_of_the_brief_loses_the_department_the_draft_took(world: World) -> None:
    """Issue 529: the same person, by name, with one position less; one added by hand keeps all."""
    draft = matrix_retail()
    seats = [{"department": "legal", "level": 1}, {"department": "bd", "level": 1}]

    def cast(held: list[dict[str, object]]) -> dict[str, dict[str, object]]:
        item = {"id": "who", "part": "actors", "ask": "Who?", "state": "answered", "answer": "Asha"}
        item["people"] = [{"name": "Zoya Khan", "memberships": held, "roles": []}]
        draft["brief"] = {"items": [*matrix_retail()["brief"]["items"], item]}
        vault_sql(VAULT, "update app.drafts set workflow = %s::jsonb", json.dumps(draft))
        made = world.http.post(world.path("cast"), headers=world.owner)
        assert made.status_code == 200, made.text
        return {m["email"]: m for m in made.json()}

    zoya = cast(seats)[world.email("zoya.khan")]
    assert {m["department"] for m in zoya["memberships"]} == {"legal", "bd"}  # type: ignore[attr-defined]
    after = cast([{"department": "bd", "level": 1}, {"department": "legal", "level": 2}])
    now = after[world.email("zoya.khan")]
    assert now["id"] == zoya["id"]
    assert {(m["department"], m["level"]) for m in now["memberships"]} == {("bd", 1), ("legal", 2)}  # type: ignore[attr-defined]
    after = cast([{"department": "bd", "level": 1}, {"department": "management", "level": 1}])
    held = {m["department"] for m in after[world.email("zoya.khan")]["memberships"]}  # type: ignore[attr-defined]
    assert held == {"bd", "management"}
    with engine_client(VAULT) as op:
        groups = op.get("group", params={"member": str(zoya["id"])}).json()
    assert {g["id"] for g in groups} == {"bd__L1", "management__L1"}
