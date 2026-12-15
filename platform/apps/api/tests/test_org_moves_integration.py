"""Org moves on the local stack (#332): `pytest -m integration` after scripts/dev-up.sh.

Publishing a release whose draft moves people takes their memberships and their open tasks'
candidate groups along, records each move, clears the draft's moves, and publishing again changes
nothing twice. Open tasks are standalone tasks (`POST /task/create`, TaskRestService.java:74-77
at v2.2.2; on by default, ProcessEngineConfigurationImpl.standaloneTasksEnabled) with candidate
groups added over `POST /task/{id}/identity-links`, so no case has to be driven.
"""

import asyncio
import copy
import json
import uuid
from collections.abc import Iterator
from typing import Any

import pytest

from zm_api import org_moves
from zm_api.publish import publish
from zm_api.releases import seed_draft
from zm_api.templates import load_templates

from .test_publish import Clients, Stack, clients, engine_client, vault_sql  # noqa: F401

pytestmark = pytest.mark.integration

PEOPLE = {  # name → memberships before v2
    "asha": [("legal", 2)],
    "ravi": [("pe", 1), ("design", 2)],
    "kiran": [("bd", 1)],
}
TASKS = {  # name → candidate groups before v2
    "legal_l2": ["legal__L2"],
    "both_legal": ["legal__L1", "legal__L2"],
    "design_l1": ["design__L1"],
}


def matrix_retail() -> dict[str, Any]:
    return copy.deepcopy(next(t.workflow for t in load_templates() if t.key == "matrix-retail"))


def place(dept: str, level: int | None) -> dict[str, Any]:
    return {"department": dept, "level": level}


@pytest.fixture
def world(clients: Clients) -> Iterator[dict[str, Any]]:  # noqa: F811 (the imported fixture)
    """pilot on v1 with three people and three open tasks."""

    async def first() -> Any:
        async with Stack(clients) as stack:
            ctx = await stack.ctx("pilot")
            await seed_draft(ctx, "matrix-retail")
            return await publish(ctx, stack.platform(), clients.owner)

    assert asyncio.run(first()).version == 1
    vault_sql("pilot", "delete from app.users where email like '%%@moves.test'")
    users = {}
    for name, memberships in PEOPLE.items():
        (uid,) = vault_sql(
            "pilot",
            "insert into app.users (email, name, status) values (%s, %s, 'active') returning id",
            f"{name}@moves.test",
            name.title(),
        )[0]
        users[name] = uid
        for dept, n in memberships:
            vault_sql(
                "pilot",
                "insert into app.memberships (user_id, department, level) values (%s, %s, %s)",
                uid,
                dept,
                n,
            )
    tasks = {}
    with engine_client("pilot") as op:
        for name, groups in TASKS.items():
            task_id = f"zmmoves{uuid.uuid4().hex[:12]}"
            op.post("task/create", json={"id": task_id, "name": name}).raise_for_status()
            for g in groups:
                body = {"groupId": g, "type": "candidate"}
                op.post(f"task/{task_id}/identity-links", json=body).raise_for_status()
            tasks[name] = task_id
    try:
        yield {"clients": clients, "users": users, "tasks": tasks}
    finally:
        with engine_client("pilot") as op:
            for task_id in tasks.values():
                op.delete(f"task/{task_id}")
        vault_sql("pilot", "delete from app.users where email like '%%@moves.test'")


def groups_of(task_id: str) -> list[str]:
    with engine_client("pilot") as op:
        links = op.get(f"task/{task_id}/identity-links", params={"type": "candidate"}).json()
    return sorted(x["groupId"] for x in links if x.get("groupId"))


def memberships(uid: Any) -> list[tuple[str, int]]:
    rows = vault_sql(
        "pilot",
        "select department, level from app.memberships where user_id = %s order by department",
        uid,
    )
    return [(d, n) for d, n in rows]


def test_publishing_org_moves_moves_people_and_their_open_tasks_once(
    world: dict[str, Any],
) -> None:
    c: Clients = world["clients"]
    draft = matrix_retail()
    draft["fields"]["site_name"]["label"] = "Site name (as on the lease)"  # a real change too
    draft["org"]["moves"] = [  # Legal's levels swap; Design's people join PE
        {"from": place("legal", 1), "to": place("legal", 2)},
        {"from": place("legal", 2), "to": place("legal", 1)},
        {"from": place("design", None), "to": place("pe", None)},
    ]
    vault_sql("pilot", "update app.drafts set workflow = %s::jsonb where id = 1", json.dumps(draft))

    async def go() -> tuple[Any, Any, Any]:
        async with Stack(c) as stack:
            ctx = await stack.ctx("pilot")
            v2 = await publish(ctx, stack.platform(), c.owner)
            again = await publish(ctx, stack.platform(), c.owner)
            return v2, again, await org_moves.finish(ctx)

    v2, again, retried = asyncio.run(go())
    assert (v2.version, v2.created) == (2, True)
    # the pilot vault holds other tests' people as well: count only this test's
    assert v2.moved.people >= 2 and v2.moved.unplaced == 0
    users = world["users"]
    assert memberships(users["asha"]) == [("legal", 1)]
    assert memberships(users["ravi"]) == [("pe", 2)]  # the higher level of the two
    assert memberships(users["kiran"]) == [("bd", 1)]
    moves = vault_sql(
        "pilot",
        "select u.name, m.from_department, m.from_level, m.to_department, m.to_level"
        " from app.membership_moves m join app.users u on u.id = m.user_id"
        " where m.release_version = 2 and u.email like '%%@moves.test' order by 1, 2",
    )
    assert moves == [
        ("Asha", "legal", 2, "legal", 1),
        ("Ravi", "design", 2, "pe", 2),
        ("Ravi", "pe", 1, "pe", 2),
    ]
    tasks = world["tasks"]
    assert groups_of(tasks["legal_l2"]) == ["legal__L1"]
    assert groups_of(tasks["both_legal"]) == ["legal__L1", "legal__L2"]  # a swap: no change
    assert groups_of(tasks["design_l1"]) == ["pe__L1"]
    # the release carries the moves, the next draft starts without them
    (carried,) = vault_sql(
        "pilot",
        "select jsonb_array_length(workflow->'org'->'moves') from app.releases where version = 2",
    )
    assert carried == (3,)
    assert vault_sql("pilot", "select workflow->'org'->'moves' from app.drafts") == [([],)]
    # publishing again: no new version, nobody moves twice, no duplicate link
    assert (again.version, again.created) == (2, False) and again.moved.people == 0
    assert retried["tasks_moved"] == 0
    assert vault_sql(
        "pilot",
        "select count(*) from app.membership_moves m join app.users u on u.id = m.user_id"
        " where u.email like '%%@moves.test'",
    ) == [(3,)]
    assert groups_of(tasks["legal_l2"]) == ["legal__L1"]
    assert memberships(users["asha"]) == [("legal", 1)]


def test_a_draft_whose_only_change_is_its_moves_is_refused(world: dict[str, Any]) -> None:
    from zm_api.errors import Conflict

    c: Clients = world["clients"]
    draft = matrix_retail()
    draft["org"]["moves"] = [{"from": place("legal", 2), "to": place("legal", 1)}]
    vault_sql("pilot", "update app.drafts set workflow = %s::jsonb where id = 1", json.dumps(draft))

    async def go() -> Any:
        async with Stack(c) as stack:
            ctx = await stack.ctx("pilot")
            return await publish(ctx, stack.platform(), c.owner)

    with pytest.raises(Conflict, match="org moves"):
        asyncio.run(go())
    assert memberships(world["users"]["asha"]) == [("legal", 2)]
    assert groups_of(world["tasks"]["legal_l2"]) == ["legal__L2"]
