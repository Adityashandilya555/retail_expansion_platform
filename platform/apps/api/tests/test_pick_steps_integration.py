"""Issue 499 on the local stack: a reassignment moves exactly the picked steps, and the person
field only on request: `pytest -m integration` after scripts/dev-up.sh.

A site's start form names who does its licences. That person holds three steps at once, and one
more after them. The tests share one module world; each starts its own cases.
"""

from collections.abc import Iterator
from typing import Any

import pytest

from .conftest import eventually
from .test_step_holder_integration import ANSWER, World, built, engine_task
from .test_step_holder_integration import workflow as holder_workflow
from .test_tasks import env_vars

pytestmark = pytest.mark.integration

FIELD = "licence_person"
AT_ONCE = ("ppl_fssai", "ppl_trade", "ppl_fire")
LATER = "ppl_file"
PEOPLE: dict[str, list[tuple[str, int]]] = {
    "asha": [("legal", 1)],
    "bina": [("legal", 1)],
    "sup": [("legal", 3)],
}


@pytest.fixture(autouse=True)
def env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Replaces conftest's per-test key: the registry row is sealed with test_tasks' KEY."""
    for k, v in env_vars().items():
        monkeypatch.setenv(k, v)


def workflow() -> dict[str, Any]:
    doc = holder_workflow()
    doc["fields"][FIELD] = {"type": "user", "label": "Who does the licences", "required": True}
    flow = doc["flows"][0]
    doc["forms"][flow["start"]["form"]]["sections"][0]["rows"].append([{"field": FIELD}])
    stage = flow["stages"][0]
    (step,) = stage["tasks"]

    def of(key: str) -> dict[str, Any]:
        return {**step, "id": key, "name": key, "performer": {"from_field": FIELD}}

    # a rule reads that person's level, so a new person's groups go to the engine too (issue 498)
    senior = {"person": {"field": FIELD}, "is": {"department": "legal", "level": 3}}
    last = {**of(LATER), "skip_if": senior}
    stage["tasks"] = [{"key": "licences", "lanes": [[of(k)] for k in AT_ONCE]}, last]
    return doc


@pytest.fixture(scope="module")
def world() -> Iterator[World]:
    with built(workflow(), PEOPLE) as w:
        yield w


def mine(w: World, who: str, code: str) -> dict[str, str]:
    """The open steps of the case in someone's inbox: step → task id."""
    response = w.http.get("/app/tasks", params={"case": code}, headers=w.auth(who))
    assert response.status_code == 200, response.text
    return {t["form_key"].removeprefix("zm:"): t["id"] for t in response.json()}


def site(w: World) -> tuple[str, dict[str, str]]:
    """A case whose three steps Asha holds."""
    code = w.start(**{FIELD: w.ids["asha"]})
    eventually(lambda: len(mine(w, "asha", code)) == len(AT_ONCE))
    return code, mine(w, "asha", code)


def moves(w: World, code: str) -> list[dict[str, Any]]:
    page = w.http.get(f"/app/cases/{code}", headers=w.auth("sup")).json()
    return [e for e in page["events"] if e["kind"] == "reassigned"]


def finish(w: World, who: dict[str, str], steps: dict[str, str]) -> None:
    for key, holder in who.items():
        done = w.ok(holder, steps[key], "submit", values=ANSWER)
        assert done["status"] == "committed", done


def test_an_l3_picks_one_of_three_and_only_that_one_moves(world: World) -> None:
    """AC 1: Asha keeps two, and the step after them still comes to her."""
    code, steps = site(world)
    world.ok("sup", steps["ppl_trade"], "assignee", user_id=world.ids["bina"], reason="cover")
    assert set(mine(world, "bina", code)) == {"ppl_trade"}
    assert set(mine(world, "asha", code)) == {"ppl_fssai", "ppl_fire"}
    (line,) = moves(world, code)
    assert (line["task"], line["to_name"], line["action"]) == ("ppl_trade", "Bina", None)
    finish(world, {"ppl_fssai": "asha", "ppl_trade": "bina", "ppl_fire": "asha"}, steps)
    eventually(lambda: LATER in mine(world, "asha", code))


def test_also_later_steps_changes_the_field_and_history_shows_it(world: World) -> None:
    """AC 2: the picked step and the next one are Bina's; the open ones not picked stay."""
    code, steps = site(world)
    body = {"user_id": world.ids["bina"], "reason": "takes over", "later_steps": True}
    world.ok("sup", steps["ppl_fssai"], "assignee", **body)
    assert set(mine(world, "asha", code)) == {"ppl_trade", "ppl_fire"}
    (line,) = moves(world, code)
    assert (line["from_name"], line["to_name"], line["action"]) == ("Asha", "Bina", "later_steps")
    history = world.http.get(
        f"/app/cases/{code}/history", params={"field": FIELD}, headers=world.auth("sup")
    ).json()["entries"]
    assert (history[0]["old"], history[0]["new"], history[0]["source"]) == (
        world.ids["asha"],
        world.ids["bina"],
        "reassign",
    )
    finish(world, {"ppl_fssai": "bina", "ppl_trade": "asha", "ppl_fire": "asha"}, steps)
    eventually(lambda: LATER in mine(world, "bina", code))


def test_steps_of_two_sites_move_together_each_with_its_line(world: World) -> None:
    one, first = site(world)
    two, second = site(world)
    body = {"user_id": world.ids["bina"], "reason": "cover"}
    picked = [first["ppl_fire"], second["ppl_fssai"]]
    done = world.ok("sup", first["ppl_fssai"], "assignee", task_ids=picked, **body)
    assert done["moved"] == [first["ppl_fssai"], *picked] and done["not_moved"] == []
    assert len(moves(world, one)) == 2 and len(moves(world, two)) == 1
    assert set(mine(world, "asha", two)) == {"ppl_trade", "ppl_fire"}


def test_a_step_that_is_gone_moves_nothing(world: World) -> None:
    _, steps = site(world)
    finish(world, {"ppl_fire": "asha"}, steps)
    body = {"user_id": world.ids["bina"], "reason": "cover", "task_ids": [steps["ppl_fire"]]}
    refused = world.post("sup", steps["ppl_trade"], "assignee", **body)
    assert refused.status_code == 404 and "ppl_fire" not in refused.text
    assert engine_task(steps["ppl_trade"])["assignee"] == world.ids["asha"]
