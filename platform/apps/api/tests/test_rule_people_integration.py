"""A rule table over dates and people that asks when no row matches (issue 498), on the local
stack: `pytest -m integration` after scripts/dev-up.sh.

Legal or Budget starts a case naming its region, amount, date and owner; the table picks who
approves the LOI. North above 50 lakh has a row only for a case Legal started before April 2027
with a Design owner: any other stops, and Legal L3 says who approves. The unit side:
test_rule_people_unit.py.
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

DOMAIN = "asks.test"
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
        "side": {
            "type": "select",
            "label": "Region",
            "options": [{"id": "north", "label": "North"}, {"id": "south", "label": "South"}],
        },
        "amount": {"type": "currency", "label": "Amount"},
        "signed": {"type": "date", "label": "Signed"},
        "owner": {"type": "user", "label": "Owner"},
        "shops": {
            "type": "multi_select",
            "label": "Shops",
            "options": [{"id": "s1", "label": "Pune"}, {"id": "s2", "label": "Goa"}],
        },
    }
    flow = doc["flows"][0]
    doc["forms"][flow["start"]["form"]]["sections"].append(
        {"key": "deal", "title": "Deal", "rows": [[{"field": "side"}], [{"field": "amount"}]]}
    )
    doc["forms"][flow["start"]["form"]]["sections"][-1]["rows"].append([{"field": "shops"}])
    rows = [[{"field": "signed"}], [{"field": "owner"}]]
    doc["forms"]["terms"] = {"sections": [{"key": "terms", "title": "Terms", "rows": rows}]}
    any_, is_ = {"op": "any"}, lambda **who: {"op": "is", "value": who}
    north, south = ({"op": "eq", "value": x} for x in ("north", "south"))
    rows = [
        ([south, any_, any_, any_, any_], "design__L1"),
        ([north, {"op": "lte", "value": 5_000_000}, any_, any_, any_], "design__L1"),
        (
            [
                north,
                {"op": "gt", "value": 5_000_000},
                {"op": "before", "value": "2027-04-01"},
                is_(department="legal", level=2, or_above=True),
                is_(department="design"),
            ],
            "budget__L1",
        ),
    ]
    doc["rules"] = {
        "who": {
            "name": "Who approves",
            "inputs": ["side", "amount", "signed", "initiator", "owner"],
            "outputs": [{"key": "to", "type": "group"}],
            "hit": "first",
            "rows": [{"when": when, "then": {"to": to}} for when, to in rows],
            "ask": {"department": "legal", "level": 3},
        },
        "grade": {
            "name": "Grade",
            "inputs": ["side"],
            "outputs": [{"key": "is", "type": "text"}],
            "hit": "first",
            "rows": [{"when": [south], "then": {"is": "B"}}],
            "ask": {"department": "legal", "level": 3},
        },
    }
    flow["start"]["performers"] = [
        {"department": d, "level": 1, "or_above": True} for d in ("legal", "budget")
    ]
    flow["stages"][0]["tasks"] = [
        {
            "id": "terms",
            "name": "Terms",
            "form": "terms",
            "performer": {"department": "design", "level": 1},
        },
        {"id": "pick", "name": "Pick who approves", "rule": "who"},
        {
            "id": "loi",
            "name": "LOI",
            "performer": {"department": "design", "level": 1},
            "approval": {"chain": [{"approver": {"rule": "who", "output": "to"}}]},
        },
    ]
    # only a case with shops: one question each
    each = {"key": "each", "for_each": "shops"}
    each["steps"] = [{"id": "grade", "name": "Grade", "rule": "grade"}]
    flow["stages"][0]["tasks"].insert(0, each)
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

    def start(self, who: str, **more: Any) -> str:
        values = {"store_name": "Koramangala", "city": "Bengaluru", **more}
        started = self.http.post(
            "/app/cases", json={"flow": "store_launch", "values": values}, headers=self.auth(who)
        )
        assert started.status_code == 201, started.text
        return str(started.json()["code"])

    def step(self, who: str, code: str) -> Any:
        """The one open step of the case offered to `who`, as they open it."""
        (task,) = eventually(lambda: list(self.get(who, f"/app/tasks?case={code}")))
        return self.get(who, f"/app/tasks/{task['id']}")

    def submit(self, who: str, code: str, outcome: str | None = None, **values: Any) -> None:
        response = self.http.post(
            f"/app/tasks/{self.step(who, code)['task']['id']}/submit",
            json={"values": values, "outcome": outcome},
            headers={**self.auth(who), "Idempotency-Key": str(uuid.uuid4())},
        )
        assert response.status_code == 200, response.text


def running(doc: dict[str, Any]) -> Iterator[World]:
    """`doc` published on the pilot client, with `PEOPLE` in it."""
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
                    json.dumps(doc),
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


@pytest.fixture(scope="module")
def world(request: pytest.FixtureRequest) -> Iterator[World]:
    """A client that runs the test module's own `workflow()`."""
    yield from running(request.module.workflow())


def deal(world: World, starter: str, owner: str | None, signed: str, **more: Any) -> str:
    """A case started by `starter`, up to the table: Design fills when it's signed and who owns it,
    on a step, so the answer reaches the engine with that step."""
    code = world.start(starter, **{"side": "north", "amount": 6_000_000, **more})
    world.submit("asha", code, signed=signed, **({"owner": world.ids[owner]} if owner else {}))
    return code


def approver(world: World, code: str) -> str:
    """The LOI submitted: whose approval it waits for."""
    assert world.step("asha", code)["task"]["name"] == "LOI"
    world.submit("asha", code)
    found = eventually(lambda: [w for w in PEOPLE if world.get(w, f"/app/tasks?case={code}")])
    return str(found[0])


def test_the_row_a_case_matches_goes_by_its_date_its_starter_and_its_owner(world: World) -> None:
    assert approver(world, deal(world, "sup", "asha", "2027-03-31")) == "finn"
    assert approver(world, deal(world, "sup", None, "2027-04-01", side="south")) == "asha"


def test_a_case_no_row_matches_asks_and_goes_by_the_answer(world: World) -> None:
    for starter, owner, signed in (
        ("sup", "asha", "2027-04-01"),  # too late
        ("finn", "asha", "2027-03-31"),  # started by Budget
        ("sup", "finn", "2027-03-31"),  # a Budget owner
        ("sup", None, "2027-03-31"),  # no owner
    ):
        code = deal(world, starter, owner, signed)
        opened = world.step("sup", code)
        assert opened["task"]["name"] == "Pick who approves"
        assert opened["show"]["side"] == "north" and opened["show"]["amount"] == 6_000_000
        show, people = opened["show"], {"asha": "Design", "finn": "Budget"}
        assert show["initiator"]["name"] == starter.capitalize()
        assert show["initiator_groups"]
        assert (show.get("owner_groups") or "").startswith(people.get(owner or "", ""))
        assert ("owner_groups" in show) is (owner is not None)
        schema = opened["form"]["schema"]
        assert schema["required"] == ["who__to"]
        assert {"legal__L3", "budget__L1"} <= set(schema["properties"]["who__to"]["enum"])
        assert world.get("asha", f"/app/tasks?case={code}") == []  # the LOI waits
        world.submit("sup", code, who__to="budget__L1")
        assert approver(world, code) == "finn"
    found = world.get("sup", f"/app/cases/{code}/history")["entries"]
    [told] = [e for e in found if e["field"] == "who__to"]
    assert (told["label"], told["new"]) == ("Who approves: to", "budget__L1")


def test_each_item_keeps_its_own_answer_to_the_same_question(world: World) -> None:
    """Review of #620: saved with no item, one shop's answer opened the other's form."""
    code = world.start("sup", side="north", amount=5, shops=["s1", "s2"])

    def questions() -> list[dict[str, Any]]:
        return list(world.get("sup", f"/app/tasks?case={code}"))

    asked = eventually(lambda: found if len(found := questions()) == 2 else None)
    for task, grade in zip(asked, "XY", strict=True):
        opened = world.get("sup", f"/app/tasks/{task['id']}")
        assert opened["prefill"] == {} and opened["earlier"] is None
        response = world.http.post(
            f"/app/tasks/{task['id']}/submit",
            json={"values": {"grade__is": grade}, "outcome": None},
            headers={**world.auth("sup"), "Idempotency-Key": str(uuid.uuid4())},
        )
        assert response.status_code == 200, response.text
    saved = vault_sql(
        "pilot",
        "select s.item, s.values->>'grade__is' from app.submissions s"
        " join app.cases c on c.id = s.case_id"
        " where c.code = %s and s.task_def_key = 'grade__ask'",
        code,
    )
    assert {i for i, _ in saved} == {"s1", "s2"} and {g for _, g in saved} == {"X", "Y"}
    assert eventually(lambda: world.get("asha", f"/app/tasks?case={code}"))  # on to the terms
