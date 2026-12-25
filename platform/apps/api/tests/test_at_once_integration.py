"""A value someone else saved while a step was open (issue 477), on the local stack:
`pytest -m integration` after scripts/dev-up.sh.

Design and Budget work at once and both fill the site's area; a remark is the last one's.
The unit side: test_tasks_unit.py.
"""

import argparse
import asyncio
import json
import uuid
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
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

DOMAIN = "at-once.test"
TABLES = ("app.cases", "app.case_counters", "app.releases", "app.drafts")
PEOPLE = {"asha": ("design", 1), "finn": ("budget", 1), "sup": ("legal", 3)}


@pytest.fixture(autouse=True)
def env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Replaces conftest's per-test key: the registry row is sealed with test_tasks' KEY."""
    for k, v in env_vars().items():
        monkeypatch.setenv(k, v)


def workflow() -> dict[str, Any]:
    doc = people_workflow()
    doc["fields"] |= {
        "area": {"type": "number", "label": "Area", "unit": "sq_ft"},
        "remark": {"type": "text", "label": "Remark", "on_conflict": "last_wins"},
    }
    rows = [[{"field": "area"}], [{"field": "remark"}]]
    doc["forms"]["survey"] = {"sections": [{"key": "survey", "title": "Survey", "rows": rows}]}
    lanes = [
        [
            {
                "id": f"at_{dept}",
                "name": f"Survey by {dept}",
                "form": "survey",
                "performer": {"department": dept, "level": 1},
            }
        ]
        for dept in ("design", "budget")
    ]
    doc["flows"][0]["stages"][0]["tasks"] = [{"key": "both", "lanes": lanes}]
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

    def get(self, who: str, path: str) -> Any:
        response = self.http.get(path, headers=self.auth(who))
        assert response.status_code == 200, response.text
        return response.json()

    def start(self) -> str:
        values = {"store_name": "Koramangala", "city": "Bengaluru"}
        started = self.http.post(
            "/app/cases", json={"flow": "store_launch", "values": values}, headers=self.auth("sup")
        )
        assert started.status_code == 201, started.text
        return str(started.json()["code"])

    def step(self, who: str, code: str) -> Any:
        """The one open step of the case offered to `who`, as they open it."""
        (task,) = eventually(lambda: list(self.get(who, f"/app/tasks?case={code}")))
        return self.get(who, f"/app/tasks/{task['id']}")

    def submit(self, who: str, step: Any, seen: dict[str, int], **values: Any) -> Any:
        return self.http.post(
            f"/app/tasks/{step['task']['id']}/submit",
            json={"values": values, "seen": seen},
            headers={**self.auth(who), "Idempotency-Key": str(uuid.uuid4())},
        )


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
        for key, (department, level) in PEOPLE.items():
            ((uid,),) = vault_sql(
                "pilot",
                "insert into app.users (email, name, status) values (%s, %s, 'active')"
                " returning id",
                f"{key}@{DOMAIN}",
                key.capitalize(),
            )
            ids[key] = str(uid)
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


def test_the_second_step_must_confirm_a_different_value(world: World) -> None:
    code = world.start()
    asha, finn = world.step("asha", code), world.step("finn", code)
    assert asha["seen"] == finn["seen"] == {}
    assert world.submit("asha", asha, asha["seen"], area=1200, remark="ok").status_code == 200

    refused = world.submit("finn", finn, finn["seen"], area=1500, remark="fine")
    assert refused.status_code == 409, refused.text
    assert refused.json()["code"] == "value_changed"
    (change,) = refused.json()["changed"]  # not the remark: the last one wins
    assert (change["label"], change["saved"], change["yours"]) == ("Area", 1200, 1500)
    assert change["by_name"] == "Asha"
    # nothing was sent: the step is still open, and opened again it knows of the 1,200
    again = world.step("finn", code)
    assert again["task"]["id"] == finn["task"]["id"]
    assert again["seen"] == {"area": change["seen"]}

    confirmed = world.submit("finn", finn, {"area": change["seen"]}, area=1500, remark="fine")
    assert confirmed.status_code == 200, confirmed.text
    saved = "select v.value from app.case_values v join app.cases c on c.id = v.case_id"
    saved += " where c.code = %s and v.field = 'area' order by v.id"
    assert vault_sql("pilot", saved, code) == [(1200,), (1500,)]


def test_the_same_value_needs_no_confirming(world: World) -> None:
    code = world.start()
    asha, finn = world.step("asha", code), world.step("finn", code)
    assert world.submit("asha", asha, {}, area=900).status_code == 200
    assert world.submit("finn", finn, {}, area=900).status_code == 200


def test_two_submits_at_the_same_moment(world: World) -> None:
    """The case is held as each is recorded, so one of them always learns of the other's."""
    code = world.start()
    asha, finn = world.step("asha", code), world.step("finn", code)
    with ThreadPoolExecutor(2) as pool:
        both = [
            pool.submit(world.submit, "asha", asha, {}, area=1),
            pool.submit(world.submit, "finn", finn, {}, area=2),
        ]
    assert sorted(x.result().status_code for x in both) == [200, 409]


def test_answers_saved_before_the_change_dont_hide_it(world: World) -> None:
    """A draft (#478) opens over the case's newer value: `seen` leaves it out, so it is asked."""
    code = world.start()
    asha, finn = world.step("asha", code), world.step("finn", code)
    path = f"/app/tasks/{finn['task']['id']}"
    assert world.http.post(f"{path}/claim", headers=world.auth("finn")).status_code == 200
    draft = {"values": {"area": 700}, "version": 0}
    saved = world.http.patch(f"{path}/draft", json=draft, headers=world.auth("finn"))
    assert saved.status_code == 200, saved.text
    assert world.submit("asha", asha, {}, area=800).status_code == 200
    reopened = world.step("finn", code)
    assert (reopened["prefill"], reopened["seen"]) == ({"area": 700}, {})
    assert world.submit("finn", reopened, reopened["seen"], area=700).status_code == 409


def test_an_autosave_after_the_change_doesnt_hide_it(world: World) -> None:
    """Both forms are open; the other's value is saved before this one's draft."""
    code = world.start()
    asha, finn = world.step("asha", code), world.step("finn", code)
    path = f"/app/tasks/{finn['task']['id']}"
    assert world.http.post(f"{path}/claim", headers=world.auth("finn")).status_code == 200
    assert world.submit("asha", asha, {}, area=800).status_code == 200
    draft = {"values": {"area": 700}, "version": 0, "seen": finn["seen"]}
    saved = world.http.patch(f"{path}/draft", json=draft, headers=world.auth("finn"))
    assert saved.status_code == 200, saved.text
    reopened = world.step("finn", code)
    assert (reopened["prefill"], reopened["seen"]) == ({"area": 700}, {})
    assert world.submit("finn", reopened, reopened["seen"], area=700).status_code == 409


def test_a_value_hidden_from_them_is_guarded_and_never_told(world: World) -> None:
    """The live release hides the area from both; a case on the one before still asks them for it.
    Last in the file: it publishes."""
    code = world.start()
    doc = workflow()
    doc["forms"]["survey"]["sections"][0]["visible_to"] = ["legal:3"]
    doc["forms"]["survey"]["sections"][0]["rows"] = [[{"field": "area"}]]
    doc["forms"]["survey"]["sections"].append(
        {"key": "more", "title": "More", "rows": [[{"field": "remark"}]]}
    )

    async def republish() -> None:
        vault_sql("pilot", "update app.drafts set workflow = %s::jsonb", json.dumps(doc))
        async with Stack() as stack:
            await publish(await stack.ctx(world.slug), stack.registry.engine(), None)

    asyncio.run(republish())
    cache_clear()
    asha, finn = world.step("asha", code), world.step("finn", code)
    assert set(finn["seen"]) == {"*"}
    path = f"/app/tasks/{finn['task']['id']}"
    assert world.http.post(f"{path}/claim", headers=world.auth("finn")).status_code == 200
    draft = {"values": {"area": 1500}, "version": 0, "seen": finn["seen"]}
    saved = world.http.patch(f"{path}/draft", json=draft, headers=world.auth("finn"))
    assert saved.status_code == 200, saved.text
    assert world.submit("asha", asha, asha["seen"], area=81234).status_code == 200

    for seen in ({}, finn["seen"]):
        refused = world.submit("finn", finn, seen, area=1500)
        assert refused.status_code == 409 and refused.json()["changed"] is None, refused.text
        assert not any(x in refused.text for x in ("81234", "Asha", "Area", "area"))
    # opened again, it says nothing of it either; what they typed before it is theirs to type anew
    again = world.step("finn", code)
    ((row,),) = vault_sql(
        "pilot",
        "select v.id from app.case_values v join app.cases c on c.id = v.case_id"
        " where c.code = %s and v.field = 'area'",
        code,
    )
    assert set(again["seen"]) == {"*"} and row not in again["seen"].values()
    assert again["seen"] != finn["seen"] and "area" not in again["prefill"]
    assert "81234" not in json.dumps(again)
    assert world.submit("finn", again, again["seen"], area=1500).status_code == 200
