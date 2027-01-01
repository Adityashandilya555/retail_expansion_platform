"""Who has a step a hidden people field decides isn't named anywhere (issue 712), on the local
stack: `pytest -m integration` after scripts/dev-up.sh."""

from collections.abc import Iterator
from typing import Any

import pytest

from .test_step_holder_integration import ANSWER, START, World, built, saved
from .test_step_holder_integration import workflow as holder_workflow
from .test_tasks import env_vars

pytestmark = pytest.mark.integration

PEOPLE = {
    "asha": [("legal", 1)],
    "bina": [("legal", 1)],
    "chitra": [("legal", 1)],
    "sup": [("legal", 3)],
    "zoya": [("bd", 2), ("legal", 3)],  # sees the field
}


@pytest.fixture(autouse=True)
def env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Replaces conftest's per-test key: the registry row is sealed with test_tasks' KEY."""
    for k, v in env_vars().items():
        monkeypatch.setenv(k, v)


@pytest.fixture(scope="module")
def world() -> Iterator[World]:
    doc = holder_workflow()
    flow = doc["flows"][0]
    doc["fields"]["reviewers"] = {
        "type": "user",
        "label": "Reviewers",
        "multiple": True,
        "required": True,
    }
    doc["forms"][flow["start"]["form"]]["sections"].append(
        {
            "key": "who",
            "title": "Who",
            "rows": [[{"field": "reviewers"}]],
            "hidden_below_level": {"department": "bd", "level": 1},
        }
    )
    flow["start"]["performers"] = [{"department": "bd", "level": 1, "or_above": True}]
    flow["stages"][0]["tasks"][0] |= {
        "performer": {"people_from_field": "reviewers"},
        "draft_visible_to": "holder_and_supervisors",
    }
    flow["reassign"] = {"by": [{"department": "legal", "level": 3}]}
    with built(doc, PEOPLE) as w:
        yield w


def test_nobody_is_named_before_or_after_it_is_taken(world: World) -> None:
    def get(who: str, path: str, **params: Any) -> Any:
        found = world.http.get(path, params=params, headers=world.auth(who))
        assert found.status_code == 200, found.text
        return found.json()

    started = world.http.post(
        "/app/cases",
        json={
            "flow": "store_launch",
            "values": {**START, "reviewers": [world.ids["asha"], world.ids["bina"]]},
        },
        headers=world.auth("zoya"),
    )
    assert started.status_code == 201, started.text
    code = started.json()["code"]
    step = world.step(code, "asha")
    two = [world.ids["bina"], world.ids["chitra"]]

    def named(who: str) -> list[str]:
        """Every place that could name who has the step, or may take it."""
        (team,) = [t for t in get(who, "/app/team/tasks") if t["id"] == step]
        answers = [
            team,
            get(who, f"/app/tasks/{step}"),
            get(who, f"/app/cases/{code}"),
            [t for t in get(who, "/app/cases", q=code) if t["code"] == code],
            [t for t in get(who, "/app/tasks", scope="team") if t["id"] == step],
            {**get(who, f"/app/tasks/{step}/assignee/candidates"), "people": None},
        ]
        mentions = ("Bina", "Chitra", world.ids["bina"], world.ids["chitra"])
        return [str(a) for a in answers if any(m in str(a) for m in mentions)]

    def held(who: str) -> bool | None:
        return next(t.get("held") for t in get(who, "/app/team/tasks") if t["id"] == step)

    world.ok("sup", step, "assignee", user_ids=two, reason="ill")
    assert named("sup") == [] and named("zoya")
    assert not held("sup")
    world.ok("bina", step, "claim")
    saved(world, "bina", step, 0, **ANSWER)
    assert get("sup", f"/app/tasks/{step}")["draft"]["saved_at"]
    assert named("sup") == [] and named("zoya")
    assert held("sup")  # so it can still be released
    world.ok("sup", step, "unclaim")
    assert not held("sup")
