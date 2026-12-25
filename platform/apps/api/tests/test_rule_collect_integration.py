"""Rule tables that collect every matching row (issue 557), on the local stack: `pytest -m
integration` after scripts/dev-up.sh.

Three tables run after the start form, and the worker puts what each found in its field: the
licences this site needs (a list), its risk (a sum) and who signs a clause no row covers (a person).
Then Management signs a risky site, and Design uploads the licences that list names.
"""

import asyncio
import time
from collections import Counter
from collections.abc import Iterator
from typing import Any

import pytest

from zm_api import sandbox
from zm_compiler import compile
from zm_schema import migrate
from zm_worker import external_tasks

from .test_people import workflow as people_workflow
from .test_publish import vault_sql
from .test_rule_people_integration import World, env, running  # noqa: F401
from .test_sandbox_integration import engine  # noqa: F401 (autouse: the sandbox engine)
from .test_tasks import Stack

pytestmark = pytest.mark.integration

ANY = {"op": "any"}
YES = {"op": "is_true"}
LICENCES = {"fssai": "FSSAI", "fire_noc": "Fire NOC", "lift_licence": "Lift licence"}


def workflow() -> dict[str, Any]:
    doc = people_workflow()
    options = [{"id": k, "label": v} for k, v in LICENCES.items()]
    pdf = {"accept": ["pdf"], "max_mb": 5}
    doc["fields"] |= {
        k: {"type": "document", "label": v, "document": pdf} for k, v in LICENCES.items()
    }
    doc["fields"] |= {
        "food": {"type": "yes_no", "label": "Food"},
        "floor_area": {"type": "number", "label": "Floor area"},
        "lift": {"type": "yes_no", "label": "Lift"},
        "papers": {"type": "multi_select", "label": "Licences needed", "options": options},
        "risk": {"type": "number", "label": "Risk"},
        "grade": {"type": "number", "label": "Grade"},
    }
    flow = doc["flows"][0]
    asked = [[{"field": f}] for f in ("food", "floor_area", "lift")]
    doc["forms"][flow["start"]["form"]]["sections"].append(
        {"key": "site", "title": "Site", "rows": asked}
    )
    uploads = [[{"field": k}] for k in LICENCES]
    doc["forms"]["licences"] = {
        "sections": [{"key": "licences", "title": "Licences", "rows": uploads}]
    }
    big = {"op": "gt", "value": 5000}
    # the lift's row comes before Fire NOC's: the list keeps the table's order, not the options'
    whens = {"fssai": [YES, ANY, ANY], "lift_licence": [ANY, ANY, YES], "fire_noc": [ANY, big, ANY]}

    def table(name: str, hit: str, into: str, gives: dict[str, Any], **more: Any) -> dict[str, Any]:
        return {
            "name": name,
            "inputs": ["food", "floor_area", "lift"],
            "outputs": [{"key": "out", "type": "text" if hit == "collect" else "number"}],
            "hit": hit,
            "into": into,
            "rows": [{"when": whens[k], "then": {"out": v}} for k, v in gives.items()],
            **more,
        }

    who = {"department": "legal", "level": 3}
    points = {"fssai": 3, "lift_licence": 8, "fire_noc": 5}
    doc["rules"] = {
        "needed": table("Licences needed", "collect", "papers", {k: k for k in whens}),
        "risk": table("Risk", "sum", "risk", points),
        "grade": table(
            "Grade", "highest", "grade", points, ask={"department": "legal", "level": 3}
        ),
    }
    design = {"department": "design", "level": 1}
    flow["start"]["performers"] = [design]
    flow["stages"][0]["tasks"] = [
        *({"id": f"find_{r}", "name": f"Find {r}", "rule": r} for r in doc["rules"]),
        {
            "id": "sign",
            "name": "Management signs",
            "performer": who,
            "show": ["risk", "papers", "grade"],
            "skip_if": {"field": "risk", "op": "lt", "value": 15},
        },
        {
            "id": "upload",
            "name": "Upload the licences",
            "performer": design,
            "form": "licences",
            "documents_from": "papers",
            "show": ["papers", "risk", "grade"],
        },
    ]
    return doc


@pytest.fixture(scope="module")
def world() -> Iterator[World]:
    yield from running(workflow())


def fill(world: World, results: int) -> None:
    """The worker's passes until it has written that many tables' results."""

    async def go() -> Counter[str]:
        out: Counter[str] = Counter()
        until = time.monotonic() + 20  # the engine reaches the tables a moment after the start
        async with Stack() as stack:
            ctx = await stack.ctx(world.slug)
            while out["filled"] < results and time.monotonic() < until:
                out += await external_tasks.run_client(ctx)
                await asyncio.sleep(0.1)
        return out

    assert asyncio.run(go()) == {"filled": results}


def test_every_matching_row_counts(world: World) -> None:
    """The issue's example: all three rows match, so the step asks for three licences, in row
    order, and 3 + 8 + 5 sends the site to Management."""
    code = world.start("asha", food=True, floor_area=6000, lift=True)
    fill(world, 3)
    signs = world.step("sup", code)
    assert signs["task"]["name"] == "Management signs"
    assert (signs["show"]["risk"], signs["show"]["grade"]) == (16, 8)
    world.submit("sup", code)
    opened = world.step("asha", code)
    schema = opened["form"]["schema"]
    assert schema["required"] == ["fssai", "lift_licence", "fire_noc"] == opened["show"]["papers"]
    refused = world.http.post(
        f"/app/tasks/{opened['task']['id']}/submit",
        json={"values": {}, "outcome": None},
        headers={**world.auth("asha"), "Idempotency-Key": code},
    )
    assert refused.status_code == 422, refused.text

    # the case's history says where the value came from; on no form, it is the admin's to see (#476)
    def told() -> list[Any]:
        found = world.get("asha", f"/app/cases/{code}/history")["entries"]
        return [e["new"] for e in found if e["field"] == "risk"]

    assert told() == []
    sql = "update app.users set is_client_admin = %s where id = %s"
    vault_sql("pilot", sql, True, world.ids["asha"])
    try:
        assert told() == [16]
    finally:
        vault_sql("pilot", sql, False, world.ids["asha"])


def test_one_matching_row_asks_for_its_licence_only(world: World) -> None:
    code = world.start("asha", food=False, floor_area=5001, lift=False)
    fill(world, 3)
    opened = world.step("asha", code)  # risk 5: Management's step was skipped
    assert opened["task"]["name"] == "Upload the licences"
    assert list(opened["form"]["schema"]["properties"]) == ["fire_noc"]
    assert opened["show"]["risk"] == 5


def test_no_match_leaves_an_empty_list_a_sum_of_0_and_a_person_where_the_table_asks(
    world: World,
) -> None:
    code = world.start("asha", food=False, floor_area=5000, lift=False)
    fill(world, 2)  # the third table asks Legal L3
    asked = world.step("sup", code)
    assert asked["task"]["name"] == "Find grade"
    assert asked["form"]["schema"]["required"] == ["grade"]
    world.submit("sup", code, grade=1)
    opened = world.step("asha", code)
    assert (opened["show"]["papers"], opened["show"]["risk"], opened["show"]["grade"]) == ([], 0, 1)
    assert opened["form"]["schema"]["properties"] == {}
    world.submit("asha", code)
    assert world.get("asha", f"/app/tasks?case={code}") == []


def tried(doc: dict[str, Any], rule: str, values: dict[str, Any], people: set[str]) -> Any:
    """`test_rule_table`'s own call, on the sandbox engine."""

    async def go() -> Any:
        client = sandbox.client()
        assert client is not None
        try:
            release, table = compile(migrate(doc), "pilot"), doc["rules"][rule]
            return await sandbox.test_rule(client, "pilot", release, rule, values, people, table)
        finally:
            await client.aclose()

    return asyncio.run(go())


@pytest.mark.parametrize(
    ("hit", "all_three", "none"),
    [("sum", 16, 0), ("highest", 8, None), ("lowest", 3, None), ("count", 3, 0)],
)
def test_the_sandbox_shows_every_row_that_matched(hit: str, all_three: Any, none: Any) -> None:
    doc = workflow()
    doc["rules"]["risk"]["hit"] = hit
    found = tried(doc, "risk", {"food": True, "floor_area": 5001, "lift": True}, set())
    assert found == {
        "rows": [{"row": n, "outputs": {"out": x}} for n, x in ((1, 3), (2, 8), (3, 5))],
        "result": all_three,
    }
    assert tried(doc, "risk", {}, set()) == {"rows": [], "result": none}


def test_date_and_person_cells_and_a_default_row_collect_too() -> None:
    """What issue 498 added: a row whose every cell is `any` always counts, beside the others."""
    doc = workflow()
    doc["fields"]["signed"] = {"type": "date", "label": "Signed"}
    doc["forms"][doc["flows"][0]["start"]["form"]]["sections"][-1]["rows"].append(
        [{"field": "signed"}]
    )
    lead = {"op": "is", "value": {"department": "legal", "level": 2, "or_above": True}}
    doc["rules"]["needed"] |= {
        "inputs": ["signed", "initiator"],
        "rows": [
            {"when": [ANY, lead], "then": {"out": "fire_noc"}},
            {"when": [{"op": "before", "value": "2027-04-01"}, ANY], "then": {"out": "fssai"}},
            {"when": [ANY, ANY], "then": {"out": "lift_licence"}},
        ],
    }
    who = {"initiator": {"department": "legal", "level": 3}}
    early, late = {"signed": "2027-03-31"}, {"signed": "2027-04-01"}
    result = lambda values: tried(doc, "needed", values, {"initiator"})["result"]  # noqa: E731
    assert result(early | who) == ["fire_noc", "fssai", "lift_licence"]
    assert result(late | who) == ["fire_noc", "lift_licence"]
    assert result(late) == ["lift_licence"]


def test_a_simulated_case_fills_the_fields_as_the_worker_does() -> None:
    doc = workflow()
    plain, release = migrate(doc).model_dump(mode="json", by_alias=True, exclude_unset=True), None
    release = compile(migrate(doc), "pilot")

    async def walk(**start: Any) -> sandbox.Trace:
        client = sandbox.client()
        assert client is not None
        script = sandbox.Script(start=start, initiator_groups=["design__L1"], steps=[])
        try:
            return await sandbox.simulate(client, "pilot", plain, release, "store_launch", script)
        finally:
            await client.aclose()

    risky = asyncio.run(walk(food=True, floor_area=6000, lift=True))
    assert [t.task for t in risky.open_tasks] == ["sign"]
    small = asyncio.run(walk(food=True, floor_area=10, lift=False))
    assert [t.task for t in small.open_tasks] == ["upload"]
    asked = asyncio.run(walk(food=False, floor_area=10, lift=False))
    assert [t.task for t in asked.open_tasks] == ["find_grade__ask"]
