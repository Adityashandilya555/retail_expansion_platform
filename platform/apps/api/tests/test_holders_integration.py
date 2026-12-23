"""A list shows who holds each case's open steps (issue 460), on the local stack:
`pytest -m integration` after scripts/dev-up.sh.

One stage with a Design L1 step and a Budget L1 step (the template's finance team) at once. The unit
side (the masking, the preview, the number of queries): test_holders.py; the filters themselves run
in the table: case_table/Block.test.tsx.
"""

import argparse
import asyncio
import json
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient

from zm_api import users
from zm_api.main import create_app
from zm_api.publish import publish
from zm_api.releases import cache_clear

from .conftest import bearer, eventually, token
from .test_people import workflow as people_workflow
from .test_publish import INI, engine_client, platform_sql, register, vault_sql
from .test_tasks import Stack, env_vars

pytestmark = pytest.mark.integration

DOMAIN = "holders.test"
TABLES = ("app.cases", "app.case_counters", "app.releases", "app.drafts")
PEOPLE: dict[str, list[tuple[str, int]]] = {
    "asha": [("design", 1)],
    "bina": [("design", 1)],
    "finn": [("budget", 1)],
    "sup": [("legal", 3)],
}
START = {"store_name": "Koramangala", "city": "Bengaluru"}


@pytest.fixture(autouse=True)
def env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Replaces conftest's per-test key: the registry row is sealed with test_tasks' KEY."""
    for k, v in env_vars().items():
        monkeypatch.setenv(k, v)


def workflow() -> dict[str, Any]:
    """people's one-stage flow with its two lanes given to Design and to Budget."""
    doc = people_workflow()
    stage = doc["flows"][0]["stages"][0]
    for lane, department in zip(stage["tasks"][0]["lanes"], ("design", "budget"), strict=True):
        lane[0]["performer"] = {"department": department, "level": 1}
    return doc


def clear_vault() -> None:
    for table in TABLES:
        vault_sql("pilot", f"delete from {table}")
    vault_sql("pilot", "delete from app.users where email like %s", f"%@{DOMAIN}")


@dataclass
class World:
    http: TestClient
    slug: str
    ids: dict[str, str]

    def auth(self, who: str) -> dict[str, str]:
        return bearer(token(client=self.slug, sub=self.ids[who]))

    def start(self) -> str:
        started = self.http.post(
            "/app/cases", json={"flow": "store_launch", "values": START}, headers=self.auth("sup")
        )
        assert started.status_code == 201, started.text
        code: str = started.json()["code"]
        return code

    def step(self, who: str, code: str) -> str:
        """The one open step of the case offered to `who`."""

        def found() -> list[dict[str, Any]]:
            return list(self.get(who, f"/app/tasks?case={code}"))

        (task,) = eventually(found)
        return str(task["id"])

    def post(self, who: str, task_id: str, action: str, **body: Any) -> None:
        url = f"/app/tasks/{task_id}/{action}"
        response = self.http.post(url, json=body or None, headers=self.auth(who))
        assert response.status_code == 200, response.text

    def holders(self, code: str) -> dict[str, tuple[str, str | None]]:
        """Department → (state, who or which group), as Legal's supervisor lists the case."""
        (row,) = [r for r in self.get("sup", "/app/cases") if r["code"] == code]
        assert row["open_tasks"] == len(row["holders"])
        return {
            h["departments"][0]["key"]: (h["state"], h["name"] or h["group"])
            for h in row["holders"]
        }

    def get(self, who: str, path: str) -> Any:
        response = self.http.get(path, headers=self.auth(who))
        assert response.status_code == 200, response.text
        return response.json()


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
        ids: dict[str, str] = {}
        for key, memberships in PEOPLE.items():
            ((uid,),) = vault_sql(
                "pilot",
                "insert into app.users (email, name, status) values (%s, %s, 'active')"
                " returning id",
                f"{key}@{DOMAIN}",
                key.capitalize(),
            )
            ids[key] = str(uid)
            for department, level in memberships:
                vault_sql(
                    "pilot",
                    "insert into app.memberships (user_id, department, level) values (%s, %s, %s)",
                    uid,
                    department,
                    level,
                )

        async def setup() -> tuple[uuid.UUID, str]:
            client_id, slug = await register("pilot", "pilot")
            try:
                vault_sql(
                    "pilot",
                    "insert into app.drafts (id, workflow, template_key)"
                    " values (1, %s::jsonb, 'x')",
                    json.dumps(workflow()),
                )
                async with Stack() as stack:
                    ctx = await stack.ctx(slug)
                    await publish(ctx, stack.registry.engine(), None)
                    for uid in ids.values():
                        await users.sync_user(ctx, uuid.UUID(uid))
            except BaseException:
                # a registry row left behind is sealed with this module's key: the reconciler
                # tests that run later read every client and couldn't open it
                await platform_sql("delete from platform.clients where id = :id", id=client_id)
                clear_vault()
                raise
            return client_id, slug

        client_id, slug = asyncio.run(setup())
        try:
            with TestClient(create_app(), base_url="https://testserver") as http:
                yield World(http, slug, ids)
        finally:
            asyncio.run(platform_sql("delete from platform.clients where id = :id", id=client_id))
            clear_vault()
            cache_clear()
            with engine_client("pilot") as op:
                for d in op.get("deployment", params={"name": f"{slug}-release"}).json():
                    op.delete(f"deployment/{d['id']}", params={"cascade": "true"})


def test_the_list_shows_both_departments_holders(world: World) -> None:
    """AC 1: a site with open steps in Design and Finance shows both, taken or not."""
    code = world.start()
    drawing, costing = world.step("asha", code), world.step("finn", code)
    waiting = {"design": ("not_taken", "Design · L1"), "budget": ("not_taken", "Budget · L1")}
    assert world.holders(code) == waiting
    world.post("asha", drawing, "claim")
    world.post("finn", costing, "claim")
    both = {"design": ("taken", "Asha"), "budget": ("taken", "Finn")}
    assert world.holders(code) == both
    # Bina only helps: the step is still Asha's
    world.post("asha", drawing, "delegate", to=world.ids["bina"])
    assert world.holders(code) == both
    world.post("finn", costing, "unclaim")
    assert world.holders(code) == {**both, "budget": waiting["budget"]}


def test_design_not_taken_tells_the_untaken_design_step_from_an_untaken_other(
    world: World,
) -> None:
    """AC 2: what the table filters by: only the second site has an untaken Design step."""
    taken, untaken = world.start(), world.start()
    world.post("asha", world.step("asha", taken), "claim")
    world.post("finn", world.step("finn", untaken), "claim")
    rows = {r["code"]: r["holders"] for r in world.get("sup", "/app/cases")}
    found = {
        code
        for code in (taken, untaken)
        if any(
            h["state"] == "not_taken" and "design" in [d["key"] for d in h["departments"]]
            for h in rows[code]
        )
    }
    assert found == {untaken}
