"""A list and a case header show a field only a later step fills (issue 462), on the local stack:
`pytest -m integration` after scripts/dev-up.sh.

Legal L1's Licence check fills the CA code; Legal may see it and BD may not. The unit side (the
query, the shell's labels, the preview): test_list_fields.py.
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

DOMAIN = "listfields.test"
TABLES = ("app.cases", "app.case_counters", "app.releases", "app.drafts")
PEOPLE: dict[str, list[tuple[str, int]]] = {
    "dev": [("legal", 1)],
    "sup": [("legal", 3)],
    "bela": [("bd", 1)],
}
START = {"store_name": "Koramangala", "city": "Bengaluru"}
ANSWER = {"fssai_no": "10019022000001"}
FORM = "zm:ppl_l1"


@pytest.fixture(autouse=True)
def env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Replaces conftest's per-test key: the registry row is sealed with test_tasks' KEY."""
    for k, v in env_vars().items():
        monkeypatch.setenv(k, v)


def workflow() -> dict[str, Any]:
    """people's one-stage flow with only its Legal L1 step, which also fills the CA code: Legal
    sees it, BD doesn't. The Sites list and the case header show it."""
    doc = people_workflow()
    stage = doc["flows"][0]["stages"][0]
    (lone,) = [lane[0] for lane in stage["tasks"][0]["lanes"] if lane[0]["id"] == "ppl_l1"]
    stage["tasks"] = [lone]  # one step: a parallel block needs two lanes
    doc["fields"]["ca_code"] = {"type": "text", "label": "CA code"}
    doc["fields"]["meter_no"] = {"type": "text", "label": "Meter number"}  # on no page
    doc["flows"][0]["unique"] = [{"key": "meter", "fields": ["meter_no"]}]
    doc["forms"][lone["form"]]["sections"].append(
        {
            "key": "ca",
            "title": "CA",
            "visible_to": ["legal"],
            "rows": [[{"field": "ca_code"}], [{"field": "meter_no"}]],
        }
    )
    blocks = [b for p in doc["apps"]["pages"] for region in p["regions"].values() for b in region]
    for b in blocks:
        if b["block"] == "case_table":
            b.setdefault("props", {})["columns"] = ["code", "store_name", "ca_code", "status"]
        elif b["block"] == "case_header":
            b.setdefault("props", {})["fields"] = ["ca_code"]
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

    def step(self, code: str) -> str:
        def found() -> list[dict[str, Any]]:
            # a Legal L1 candidate lists it; the L3 supervisor sees it only under Team
            response = self.http.get("/app/tasks", params={"case": code}, headers=self.auth("dev"))
            assert response.status_code == 200, response.text
            return [t for t in response.json() if t["form_key"] == FORM]

        (task,) = eventually(found)
        return str(task["id"])

    def submit(self, who: str, task_id: str, values: dict[str, Any]) -> None:
        # a submit is idempotent by its key (#26)
        headers = {**self.auth(who), "Idempotency-Key": str(uuid.uuid4())}
        url = f"/app/tasks/{task_id}/submit"
        response = self.http.post(url, json={"values": values}, headers=headers)
        assert response.status_code == 200, response.text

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


def test_a_steps_field_shows_on_the_list_and_the_header_once_filled(world: World) -> None:
    filled, waiting = world.start(), world.start()
    world.submit("dev", world.step(filled), {**ANSWER, "ca_code": "CA-20"})

    (flow,) = world.get("dev", "/app/ui")["flows"]
    assert [(f["key"], f["label"]) for f in flow["step_fields"]] == [("ca_code", "CA code")]

    seen = {r["code"]: r for r in world.get("dev", "/app/cases")}
    assert seen[filled]["fields"]["ca_code"] == "CA-20"
    assert "ca_code" not in seen[waiting]["fields"]  # its step isn't done
    assert seen[filled]["hidden"] == seen[waiting]["hidden"] == []
    detail = world.get("dev", f"/app/cases/{filled}")
    assert detail["fields"]["ca_code"] == "CA-20"
    # issue 476: under the step that filled it; the start form's sections stay its own
    (at,) = [s["key"] for s in detail["sections"] for f in s["fields"] if f["key"] == "ca_code"]
    assert at.startswith("step.")

    # BD: hidden on both cases alike, so it doesn't tell which one has a CA code
    masked = {r["code"]: r for r in world.get("bela", "/app/cases")}
    assert masked.keys() >= {filled, waiting}
    for code in (filled, waiting):
        assert masked[code]["hidden"] == ["ca_code"] and "ca_code" not in masked[code]["fields"]
        page = world.get("bela", f"/app/cases/{code}")
        assert page["hidden"] == ["ca_code"] and "ca_code" not in page["fields"]
        assert "ca_code" not in json.dumps(page["sections"])
    assert "CA-20" not in json.dumps([masked[filled], world.get("bela", f"/app/cases/{filled}")])


def test_a_unique_field_no_page_shows_comes_with_the_list(world: World) -> None:
    code = world.start()
    world.submit("dev", world.step(code), {**ANSWER, "ca_code": "CA-30", "meter_no": "M-77"})

    def row(who: str) -> dict[str, Any]:
        (found,) = [r for r in world.get(who, "/app/cases") if r["code"] == code]
        return dict(found)

    def searched(who: str) -> list[str]:
        return [f["key"] for f in world.get(who, "/app/ui")["flows"][0]["unique_fields"]]

    assert row("dev")["fields"]["meter_no"] == "M-77" and searched("dev") == ["meter_no"]
    # BD may not see it: neither the value nor that the field exists
    assert "M-77" not in json.dumps(row("bela")) and "meter_no" not in json.dumps(row("bela"))
    assert searched("bela") == []


def test_a_correction_is_the_latest_value(world: World) -> None:
    """The row a correction, a later step or an import writes last wins, whichever it is."""
    code = world.start()
    world.submit("dev", world.step(code), {**ANSWER, "ca_code": "CA-1"})
    vault_sql(
        "pilot",
        "insert into app.case_values (case_id, field, value, release_version)"
        " select id, 'ca_code', '\"CA-2\"'::jsonb, release_version from app.cases where code = %s",
        code,
    )
    (row,) = [r for r in world.get("dev", "/app/cases") if r["code"] == code]
    assert row["fields"]["ca_code"] == "CA-2"
