"""Who a person field may pick (issue 508) against a real database and engine: `pytest -m
integration` after dev-up.sh. qsr runs a small flow of its own: a lead picked on the start form
from the site's region or the CFO, and a designer (exactly Design L1) picked in a step who then
gets the next one."""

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

from zm_api.main import create_app
from zm_api.publish import publish
from zm_api.releases import cache_clear
from zm_api.users import seed_users

from .conftest import bearer, eventually, token, with_flow_pages
from .test_publish import INI, engine_client, platform_sql, register, vault_sql
from .test_tasks import Stack, env_vars

pytestmark = pytest.mark.integration

DOMAIN = "picks.test"
PEOPLE: dict[str, dict[str, Any]] = {
    "asha": {"department": "bd", "level": 1, "region": "west"},
    "head": {"department": "bd", "level": 2},
    "west1": {"department": "design", "level": 1, "region": "west"},
    "east1": {"department": "design", "level": 1, "region": "east"},
    "west2": {"department": "design", "level": 2, "region": "west"},
    "cfo": {"department": "bd", "level": 2, "role": "cfo"},
}
START = {"site_name": "Pune", "zone": "west"}
EXACTLY_L1 = {"department": "design", "level": 1, "or_above": False}


def section(*fields: str) -> dict[str, Any]:
    return {"sections": [{"key": "s", "title": "Site", "rows": [[{"field": f}] for f in fields]}]}


def levels(*names: str) -> list[dict[str, Any]]:
    return [{"n": n, "name": name} for n, name in enumerate(names, 1)]


def workflow() -> dict[str, Any]:
    def step(id_: str, performer: dict[str, Any], form: str | None = None) -> dict[str, Any]:
        return {"id": id_, "name": id_.title(), "performer": performer} | (
            {"form": form} if form else {}
        )

    bd = {"department": "bd", "level": 1}
    zones = [{"id": "west", "label": "West"}, {"id": "east", "label": "East"}]
    doc: dict[str, Any] = {
        "schema_version": 9,
        "org": {
            "departments": [
                {"key": "bd", "name": "BD", "levels": levels("Exec", "Head")},
                {"key": "design", "name": "Design", "levels": levels("Exec", "Head")},
            ],
            "roles": [{"key": "cfo", "name": "CFO"}],
            "regions": [{"key": "west", "name": "West"}, {"key": "east", "name": "East"}],
        },
        "flows": [
            {
                "key": "launch",
                "name": "Launch",
                "case_label": "Site",
                "case_code": {"pattern": "PF-{seq:4}"},
                "correct_by": [{"department": "bd", "level": 2}],
                "reassign": {"by": [{"department": "bd", "level": 2}], "reason_required": False},
                "start": {"performers": [bd], "form": "start"},
                "stages": [
                    {
                        "key": "bd",
                        "name": "BD",
                        "department": "bd",
                        "tasks": [
                            step("allocate", bd, "allocate"),
                            step("draw", {"from_field": "designer"}),
                        ],
                    }
                ],
            }
        ],
        "fields": {
            "site_name": {"type": "text", "label": "Site name", "required": True},
            "zone": {"type": "select", "label": "Zone", "options": zones},
            "lead": {
                "type": "user",
                "label": "Lead",
                "pick_from": [{"region_from": "zone"}, {"role": "cfo"}],
            },
            "city": {
                "type": "lookup",
                "label": "City",
                "source": {"list": "cities"},
                "show": ["name"],
                "fills": [{"from": "zone", "to": "zone"}],
            },
            "designer": {
                "type": "user",
                "label": "Designer",
                "required": True,
                "pick_from": [EXACTLY_L1],
            },
            "helper": {
                "type": "user",
                "label": "Helper",
                "pick_from": {"department": "design", "level": 1, "region_from": "zone"},
            },
        },
        "forms": {
            "start": section("site_name", "city", "zone", "lead"),
            "allocate": section("designer", "helper"),
        },
        "lists": [
            {
                "key": "cities",
                "label": "Cities",
                "columns": [
                    {"key": "name", "label": "Name", "type": "text"},
                    {"key": "zone", "label": "Zone", "type": "select"},
                ],
            }
        ],
        "apps": {"theme": "quartz", "nav": [], "pages": []},
        "kpis": [],
    }
    return with_flow_pages(doc)


def clear() -> None:
    for t in ("app.cases", "app.case_counters", "app.releases", "app.drafts", "app.list_rows"):
        vault_sql("qsr", f"delete from {t}")
    vault_sql("qsr", "delete from app.users where email like %s", f"%@{DOMAIN}")


@dataclass
class World:
    http: TestClient
    slug: str
    users: dict[str, uuid.UUID]

    def call(self, user: str, method: str, path: str, status: int, **kw: Any) -> Any:
        headers = bearer(token(client=self.slug, sub=str(self.users[user])))
        headers |= kw.pop("headers", {})
        response = self.http.request(method, path, headers=headers, **kw)
        assert response.status_code == status, response.text
        return response.json()

    def start(self, status: int = 201, **values: Any) -> Any:
        body = {
            "flow": "launch",
            "values": {k: v for k, v in {**START, **values}.items() if v is not None},
        }
        return self.call("asha", "POST", "/app/cases", status, json=body)

    def task(self, user: str, code: str) -> str:
        found = eventually(
            lambda: self.call(user, "GET", f"/app/tasks?scope=mine&case={code}", 200)
        )
        assert found, (user, code)
        return found[0]["id"]

    def submit(self, user: str, task: str, status: int = 200, **values: Any) -> Any:
        path, key = f"/app/tasks/{task}/submit", {"Idempotency-Key": str(uuid.uuid4())}
        return self.call(user, "POST", path, status, json={"values": values}, headers=key)

    def listed(self, field: str, user: str = "asha", **params: Any) -> tuple[set[str], str | None]:
        """The people offered, by our name for them, and what the list waits for."""
        found = self.call(user, "GET", f"/app/fields/{field}/people", 200, params=params)
        names = {str(i): u for u, i in self.users.items()}
        return {names[p["id"]] for p in found["people"] if p["id"] in names}, found["waits_for"]

    def id(self, user: str) -> str:
        return str(self.users[user])


@pytest.fixture(autouse=True)
def env(monkeypatch: pytest.MonkeyPatch) -> None:
    for k, v in env_vars().items():
        monkeypatch.setenv(k, v)


@pytest.fixture(scope="module")
def world() -> Iterator[World]:
    yield from opened(workflow())


def opened(doc: dict[str, Any]) -> Iterator[World]:
    """qsr running `doc`, with everyone in PEOPLE."""
    with pytest.MonkeyPatch.context() as mp:
        for k, v in env_vars().items():
            mp.setenv(k, v)
        cfg = Config(str(INI))
        cfg.cmd_opts = argparse.Namespace(x=["db=platform"])
        command.upgrade(cfg, "head")
        clear()
        cache_clear()

        async def setup() -> tuple[uuid.UUID, str, dict[str, uuid.UUID]]:
            client_id, slug = await register("qsr", "qsr")
            vault_sql(
                "qsr",
                "insert into app.drafts (id, workflow, template_key) values (1, %s::jsonb, 'x')",
                json.dumps(doc),
            )
            async with Stack() as stack:
                ctx = await stack.ctx(slug)
                await publish(ctx, stack.registry.engine(), None)
                rows = [{"email": f"{u}@{DOMAIN}", "name": u, **p} for u, p in PEOPLE.items()]
                seeded = await seed_users(ctx, rows)
            return client_id, slug, {s.email.split("@")[0]: s.id for s in seeded}

        client_id, slug, users = asyncio.run(setup())
        try:
            with TestClient(create_app()) as http:
                yield World(http, slug, users)
        finally:
            asyncio.run(platform_sql("delete from platform.clients where id = :i", i=client_id))
            clear()
            cache_clear()
            with engine_client("qsr") as op:
                for d in op.get("deployment", params={"name": f"{slug}-release"}).json():
                    op.delete(f"deployment/{d['id']}", params={"cascade": "true"})


PICK = "Pick someone from the list"


def test_exactly_one_level_is_offered_and_accepted(world: World) -> None:
    code = world.start()["code"]
    task = world.task("asha", code)
    assert world.listed("designer", task_id=task) == ({"west1", "east1"}, None)
    said = world.submit("asha", task, 422, designer=world.id("west2"))
    assert said["errors"] == [{"path": "/designer", "message": PICK}]
    world.submit("asha", task, designer=world.id("east1"))
    # the step it assigns may only be handed on to someone the field could have named, or taken
    # over by whom the flow's policy names (issue 501): the head, who then has this step alone
    drawn = world.task("east1", code)
    path = f"/app/tasks/{drawn}/assignee"
    offered = world.call("head", "GET", f"{path}/candidates", 200)
    able = {world.id("head"), world.id("west1"), world.id("east1")}
    assert {p["id"] for p in offered["people"]} == able
    world.call("head", "POST", path, 422, json={"user_id": world.id("west2")})
    world.call("head", "POST", path, 200, json={"user_id": world.id("west1")})


def test_two_entries_offer_people_from_either(world: World) -> None:
    west = {"asha", "west1", "west2"}
    # a form has no limit on its fields, nor has what it sends
    many = [*(f"region_{n}:" for n in range(40)), "zone:west"]
    assert world.listed("lead", flow="launch", typed=many) == ({*west, "cfo"}, None)
    assert world.listed("lead", flow="launch", typed="zone:east") == ({"east1", "cfo"}, None)
    world.start(lead=world.id("cfo"))
    world.start(lead=world.id("west2"))
    said = world.start(422, lead=world.id("east1"))
    assert said["errors"] == [{"path": "/lead", "message": PICK}]


def test_with_no_region_yet_nobody_fits_the_region(world: World) -> None:
    assert world.listed("lead", flow="launch") == ({"cfo"}, "Zone")
    assert world.listed("lead", flow="launch", typed="zone:") == ({"cfo"}, "Zone")
    for user in ("west1", "east1"):
        said = world.start(422, zone=None, lead=world.id(user))
        assert said["errors"] == [{"path": "/lead", "message": PICK}]
    world.start(zone=None, lead=world.id("cfo"))


def test_a_region_a_lookup_fills_counts_before_the_form_is_sent(world: World) -> None:
    """City fills Zone only at submit: the picker reads the pick it is told of."""
    row = vault_sql(
        "qsr",
        "insert into app.list_rows (list_key, values) values ('cities', %s::jsonb) returning id",
        json.dumps({"name": "Kolkata", "zone": "east"}),
    )[0][0]
    assert world.listed("lead", flow="launch", typed=f"city:{row}") == ({"east1", "cfo"}, None)
    gone = f"city:{uuid.uuid4()}"
    assert world.listed("lead", flow="launch", typed=gone) == ({"cfo"}, "Zone")
    # a rule hides Zone: the form says it is empty, and the submit clears what the city fills in
    hidden = ["zone:", f"city:{row}"]
    assert world.listed("lead", flow="launch", typed=hidden) == ({"cfo"}, "Zone")
    world.start(zone=None, city={"id": str(row)}, lead=world.id("east1"))


def test_a_later_step_reads_the_cases_region(world: World) -> None:
    code = world.start(zone="east")["code"]
    task = world.task("asha", code)
    assert world.listed("helper", task_id=task) == ({"east1"}, None)
    # `typed` can't stand in for a field this form doesn't have
    assert world.listed("helper", task_id=task, typed="zone:west") == ({"east1"}, None)
    ok = world.id("east1")
    world.submit("asha", task, 422, designer=ok, helper=world.id("west1"))
    world.submit("asha", task, designer=ok, helper=ok)


def test_a_correction_picks_from_the_same_people(world: World) -> None:
    code = world.start(lead=world.id("west1"))["code"]
    assert world.listed("lead", "head", case_code=code) == ({"asha", "west1", "west2", "cfo"}, None)
    path = f"/app/cases/{code}/fields/lead/correct"
    world.call("head", "POST", path, 422, json={"value": world.id("east1"), "reason": "x"})
    world.call("head", "POST", path, 200, json={"value": world.id("west2"), "reason": "x"})
    # the site moves: who was picked stays, and the next pick is from the new region
    zone = f"/app/cases/{code}/fields/zone/correct"
    world.call("head", "POST", zone, 200, json={"value": "east", "reason": "moved"})
    assert world.listed("lead", "head", case_code=code) == ({"east1", "cfo"}, None)
    # someone who may not correct the case's values gets no list from it
    denied = world.http.get(
        "/app/fields/lead/people",
        params={"case_code": code},
        headers=bearer(token(client=world.slug, sub=world.id("asha"))),
    )
    assert denied.status_code == 403


def test_a_request_for_missing_details_reads_the_cases_region(world: World) -> None:
    code = world.start(zone="east")["code"]
    asked = vault_sql(
        "qsr",
        "insert into app.missing_details (case_id, flow, step, fields, release_version)"
        " select id, 'launch', 'allocate', array['helper'], release_version from app.cases"
        " where code = %s returning id",
        code,
    )[0][0]
    assert world.listed("helper", missing_details=asked) == ({"east1"}, None)
    path = f"/app/missing-details/{asked}"
    body = {"values": {"helper": world.id("west1")}}
    world.call("asha", "POST", path, 422, json=body)
    mine = bearer(token(client=world.slug, sub=world.id("asha")))
    ok = world.http.post(path, headers=mine, json={"values": {"helper": world.id("east1")}})
    assert ok.status_code == 204, ok.text


def test_a_single_entry_in_a_live_release_holds(world: World) -> None:
    """One entry compiles to one, not a list, as every release from before issue 508 has it."""
    code = world.start(zone="west")["code"]
    stored = vault_sql(
        "qsr",
        "select forms->'allocate'->'schema'->'properties'->'helper'->'x-zm-pick-from'"
        " from app.releases where active",
    )[0][0]
    assert stored == {
        "department": "design",
        "level": 1,
        "or_above": True,
        "region_from": "zone",
    }
    assert world.listed("helper", task_id=world.task("asha", code)) == ({"west1", "west2"}, None)
