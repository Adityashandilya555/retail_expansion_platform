"""Whoever holds a step may give it away where the flow says so (issue 712, point 9), on the local
stack: `pytest -m integration` after scripts/dev-up.sh."""

from collections.abc import Iterator
from typing import Any

import pytest

from .test_step_holder_integration import PEOPLE, World, built
from .test_step_holder_integration import workflow as holder_workflow
from .test_tasks import env_vars

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Replaces conftest's per-test key: the registry row is sealed with test_tasks' KEY."""
    for k, v in env_vars().items():
        monkeypatch.setenv(k, v)


@pytest.fixture(scope="module")
def world() -> Iterator[World]:
    doc = holder_workflow()
    doc["flows"][0]["reassign"] = {"by": [{"department": "legal", "level": 3}], "holder": True}
    with built(doc, PEOPLE) as w:
        yield w


def give(w: World, who: str, step: str, **body: Any) -> Any:
    return w.post(who, step, "assignee", **{"reason": "Busy", **body})


def movable(w: World, who: str, code: str) -> dict[str, bool]:
    page = w.http.get(f"/app/cases/{code}", headers=w.auth(who)).json()
    return {t["id"]: t["can_reassign"] for t in page["tasks"]}


def test_the_holder_gives_the_step_they_hold_to_two_people(world: World) -> None:
    code = world.start()
    step = world.step(code)
    two = [world.ids["bina"], world.ids["chitra"]]
    # a step one may only take isn't theirs to give
    assert movable(world, "asha", code) == {step: False}
    assert give(world, "asha", step, user_ids=two).status_code == 403

    world.ok("asha", step, "claim")
    assert movable(world, "asha", code) == {step: True}
    path = f"/app/tasks/{step}/assignee/candidates"
    found = world.http.get(path, headers=world.auth("asha")).json()
    assert (found["holding"], found["has_group"], found["moves_field"]) == (True, False, False)
    assert world.http.get(path, headers=world.auth("sup")).json()["holding"] is False
    given = give(world, "asha", step, user_ids=two)
    assert given.status_code == 200, given.text
    assert given.json()["offered_to"] == ["Bina", "Chitra"]
    world.ok("chitra", step, "claim")
    assert give(world, "asha", step, user_id=world.ids["dev"]).status_code in (403, 404)


def test_the_holder_gets_no_other_right_of_a_supervisor(world: World) -> None:
    step, other = world.step(world.start()), world.step(world.start())
    world.ok("asha", step, "claim")
    world.ok("bina", other, "claim")
    dev = world.ids["dev"]
    assert give(world, "asha", step, to_group=True).status_code == 403
    assert give(world, "asha", other, user_id=dev).status_code in (403, 404)  # Bina's
    both = give(world, "asha", step, user_id=dev, task_ids=[other])
    assert both.status_code in (403, 404, 422)
    assert world.detail("asha", step)["editable"] is True  # nothing moved


def test_a_colleague_only_asked_to_help_cant_give_it_away(world: World) -> None:
    code = world.start()
    step = world.step(code)
    world.ok("asha", step, "claim")
    world.ok("asha", step, "delegate", to=world.ids["bina"])
    assert movable(world, "bina", code) == {step: False}
    assert give(world, "bina", step, user_id=world.ids["dev"]).status_code == 403
