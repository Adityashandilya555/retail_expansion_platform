"""#510 against the local stack: a role outside the departments has its own reach.

pilot runs Matrix Retail (Legal L1 `own`, L2 `department`: a visibility limit is set, otherwise
everyone sees every case) with regions West and East, a `zone` start field, and two roles:
- Observer: sees all, read-only;
- Business admin: sees by region (`zone`), may hold; Priya holds it for West.
A "Business" page and its menu item show only to Business admin.
Observer and Priya have no department: everything they see comes from their role.
"""

import argparse
import asyncio
import json
import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient

from zm_api.main import create_app
from zm_api.publish import publish
from zm_api.releases import cache_clear
from zm_api.users import seed_users

from .test_cases_integration import START, World, engine_client, env_vars
from .test_publish import INI, platform_sql, register, vault_sql
from .test_tasks import Stack
from .test_tasks_unit import matrix_retail

pytestmark = pytest.mark.integration

DOMAIN = "roles.test"
USERS = {"bd1": ("bd", 1), "legal1": ("legal", 1), "obs": ("bd", 1), "priya": ("bd", 1)}


@pytest.fixture(autouse=True)
def env(monkeypatch: pytest.MonkeyPatch) -> None:
    for k, v in env_vars().items():
        monkeypatch.setenv(k, v)


def workflow() -> dict[str, Any]:
    doc = matrix_retail()
    doc["org"]["regions"] = [{"key": "west", "name": "West"}, {"key": "east", "name": "East"}]
    doc["org"]["roles"] = [
        {"key": "observer", "name": "Observer", "sees": "all", "read_only": True},
        {
            "key": "business_admin",
            "name": "Business admin",
            "sees": {"region_from": "zone"},
            "may": ["hold"],
        },
    ]
    doc["fields"]["zone"] = {
        "type": "select",
        "label": "Zone",
        "options": [{"id": "west", "label": "West"}, {"id": "east", "label": "East"}],
    }
    doc["forms"]["start"]["sections"][0]["rows"].append([{"field": "zone"}])
    home = next(p for p in doc["apps"]["pages"] if p["key"] == "home")
    doc["apps"]["pages"].append({**home, "key": "business", "visible_to": ["role:business_admin"]})
    doc["apps"]["nav"].append(
        {"page": "business", "label": "Business", "visible_to": ["role:business_admin"]}
    )
    return doc


def clear() -> None:
    for table in ("app.cases", "app.case_counters", "app.releases", "app.drafts"):
        vault_sql("pilot", f"delete from {table}")
    vault_sql("pilot", "delete from app.users where email like %s", f"%@{DOMAIN}")


@pytest.fixture(scope="module")
def world() -> Iterator[World]:
    with pytest.MonkeyPatch.context() as mp:
        for k, v in env_vars().items():
            mp.setenv(k, v)
        cfg = Config(str(INI))
        cfg.cmd_opts = argparse.Namespace(x=["db=platform"])
        command.upgrade(cfg, "head")
        clear()
        cache_clear()

        async def setup() -> tuple[uuid.UUID, str, dict[str, uuid.UUID]]:
            client_id, slug = await register("pilot", "pilot")
            vault_sql(
                "pilot",
                "insert into app.drafts (id, workflow, template_key) values (1, %s::jsonb, 'x')",
                json.dumps(workflow()),
            )
            async with Stack() as stack:
                ctx = await stack.ctx(slug)
                await publish(ctx, stack.registry.engine(), None)
                seeded = await seed_users(
                    ctx,
                    [
                        {"email": f"{u}@{DOMAIN}", "name": u.title(), "department": d, "level": n}
                        for u, (d, n) in USERS.items()
                    ],
                )
            return client_id, slug, {s.email.split("@")[0]: s.id for s in seeded}

        client_id, slug, users = asyncio.run(setup())
        # Observer and Priya are in no department: only their role reaches anything
        for u, role, region in (("obs", "observer", None), ("priya", "business_admin", "west")):
            vault_sql("pilot", "delete from app.memberships where user_id = %s", users[u])
            vault_sql(
                "pilot",
                "insert into app.role_holders (user_id, role, region) values (%s, %s, %s)",
                users[u],
                role,
                region,
            )
        try:
            with TestClient(create_app()) as http:
                w = World(http, slug, users, {})
                for zone in ("west", "east"):
                    r = http.post(
                        "/app/cases",
                        json={"flow": "store_launch", "values": {**START, "zone": zone}},
                        headers=w.auth("bd1"),
                    )
                    assert r.status_code == 201, r.text
                    w.codes[zone] = r.json()["code"]
                yield w
        finally:
            asyncio.run(platform_sql("delete from platform.clients where id = :i", i=client_id))
            clear()
            cache_clear()
            with engine_client("pilot") as op:
                for d in op.get("deployment", params={"name": f"{slug}-release"}).json():
                    op.delete(f"deployment/{d['id']}", params={"cascade": "true"})


def listed(w: World, user: str) -> set[str]:
    return {r["code"] for r in w.get(user, "/app/cases")}


def test_the_limit_is_set(world: World) -> None:
    """Without it everyone sees every case: Legal L1 sees neither case of BD's."""
    assert not {world.codes["west"], world.codes["east"]} & listed(world, "legal1")


def test_an_observer_sees_every_site_and_has_no_action(world: World) -> None:
    west, east = world.codes["west"], world.codes["east"]
    assert {west, east} <= listed(world, "obs")
    case = world.get("obs", f"/app/cases/{east}")
    assert not any(t.get("can_act") for t in case["tasks"])
    assert not any(case[k] for k in ("can_repair", "can_withdraw", "can_hold"))
    assert not any(f["can_correct"] for s in case["sections"] for f in s["fields"])
    held = world.http.post(f"/app/cases/{east}/hold", json={}, headers=world.auth("obs"))
    assert held.status_code in (403, 404, 409), held.text


def test_a_role_held_for_west_sees_west_sites_only(world: World) -> None:
    west, east = world.codes["west"], world.codes["east"]
    seen = listed(world, "priya")
    assert west in seen and east not in seen
    assert world.http.get(f"/app/cases/{west}", headers=world.auth("priya")).status_code == 200
    assert world.http.get(f"/app/cases/{east}", headers=world.auth("priya")).status_code == 404


def test_a_page_shown_to_a_role_is_in_its_holders_menu_only(world: World) -> None:
    def menu(user: str) -> set[str]:
        return {n["page"] for n in world.get(user, "/app/ui")["nav"]}

    assert "business" in menu("priya")
    assert "business" not in menu("obs") and "business" not in menu("bd1")
