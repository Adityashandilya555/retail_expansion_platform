"""Who has a step a hidden people field decides is named only to those who may see the field or
reassign the step (issue 712), on the local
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
    "sup": [("legal", 3)],  # the policy names them
    "mina": [("legal", 2)],  # nobody gave them a say
    "zoya": [("bd", 2), ("legal", 3)],  # sees the field
}


@pytest.fixture(autouse=True)
def env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Replaces conftest's per-test key: the registry row is sealed with test_tasks' KEY."""
    for k, v in env_vars().items():
        monkeypatch.setenv(k, v)


@pytest.fixture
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


def test_who_is_told_who_has_it(world: World) -> None:
    def ask(who: str, path: str, **params: Any) -> Any:
        found = world.http.get(path, params=params, headers=world.auth(who))
        return found.json() if found.status_code == 200 else None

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

    def named(who: str) -> dict[str, bool]:
        """Each place that could name who has the step, or may take it: whether it does."""
        case = ask(who, f"/app/cases/{code}")
        assert case is not None  # both may open the case
        opened = ask(who, f"/app/tasks/{step}") or {}
        answers = {
            "team": [t for t in ask(who, "/app/team/tasks") or [] if t["id"] == step],
            "inbox": [t for t in ask(who, "/app/tasks", scope="team") or [] if t["id"] == step],
            "step": opened.get("task"),
            "draft": opened.get("draft"),
            "case": [case["holders"], case["open_steps"]],
            "activity": case["events"],
            "list": [t for t in ask(who, "/app/cases", q=code) if t["code"] == code],
            "dialog": {**(ask(who, f"/app/tasks/{step}/assignee/candidates") or {}), "people": 0},
        }
        mentions = ("Bina", "Chitra", world.ids["bina"], world.ids["chitra"])
        return {k: any(m in str(a) for m in mentions) for k, a in answers.items()}

    def told(who: str) -> set[str]:
        return {k for k, yes in named(who).items() if yes}

    world.ok("sup", step, "assignee", user_ids=two, reason="ill")
    assert told("mina") == set()
    assert {"team", "case", "activity", "list", "dialog"} <= told("sup")
    world.ok("bina", step, "claim")
    saved(world, "bina", step, 0, **ANSWER)
    assert told("mina") == set()
    everywhere = {"team", "inbox", "step", "draft", "case", "activity", "list", "dialog"}
    assert told("sup") == told("zoya") == everywhere
    world.ok("sup", step, "unclaim")


def test_a_field_only_the_start_form_hides_still_lets_them_reassign() -> None:
    """Issue 804: the page hides its value from them, and offers to reassign as the API does."""
    doc = holder_workflow()
    flow = doc["flows"][0]
    step = flow["stages"][0]["tasks"][0]
    doc["fields"]["lead"] = {"type": "user", "label": "Lead", "required": True}
    who = {"key": "who", "title": "Who", "rows": [[{"field": "lead"}]]}
    hidden = {"hidden_below_level": {"department": "bd", "level": 1}}
    doc["forms"][flow["start"]["form"]]["sections"].append(who | hidden)
    doc["forms"][step["form"]]["sections"].append(who)
    flow["start"]["performers"] = [{"department": "bd", "level": 1, "or_above": True}]
    step["performer"] = {"from_field": "lead"}
    flow["reassign"] = {"by": [{"department": "legal", "level": 3}]}
    with built(doc, PEOPLE) as w:
        started = w.http.post(
            "/app/cases",
            json={"flow": "store_launch", "values": {**START, "lead": w.ids["asha"]}},
            headers=w.auth("zoya"),
        )
        assert started.status_code == 201, started.text
        code = started.json()["code"]
        task = w.step(code, "asha")
        page = w.http.get(f"/app/cases/{code}", headers=w.auth("sup")).json()
        assert "lead" not in page["fields"]
        assert [t["can_reassign"] for t in page["tasks"] if t["id"] == task] == [True]
        w.ok("sup", task, "assignee", user_id=w.ids["bina"], reason="ill")
