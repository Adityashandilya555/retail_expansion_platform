"""Issue 501 on the local stack: one policy decides who may see, take, reassign and release a
step: `pytest -m integration` after scripts/dev-up.sh.

A Legal L1 step (Licence check) that Legal L2 approves. The flow's policy keeps the default and,
for approvals of more than 10 lakh, names the Business admin, a role in no department. The tests
share one module world; each starts its own case.
"""

from collections.abc import Iterator
from typing import Any

import pytest

from .conftest import eventually
from .test_step_holder_integration import ANSWER, World, built
from .test_step_holder_integration import workflow as holder_workflow
from .test_tasks import env_vars

pytestmark = pytest.mark.integration

APPROVAL = "zm:ppl_l1__appr_legal_L2"
PEOPLE: dict[str, list[tuple[str, int]]] = {
    "asha": [("legal", 1)],
    "bina": [("legal", 1)],
    "dev": [("legal", 1)],
    "boss": [("legal", 2)],
    "sup": [("legal", 3)],
    "priya": [],
    "omar": [],
}
ROLES = {"priya": "business_admin"}


@pytest.fixture(autouse=True)
def env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Replaces conftest's per-test key: the registry row is sealed with test_tasks' KEY."""
    for k, v in env_vars().items():
        monkeypatch.setenv(k, v)


def workflow() -> dict[str, Any]:
    doc = holder_workflow()
    doc["org"]["roles"] = [{"key": "business_admin", "name": "Business admin"}]
    flow = doc["flows"][0]
    start = doc["forms"][flow["start"]["form"]]
    start["sections"][0]["rows"].append([{"field": "capex_total"}])
    (step,) = flow["stages"][0]["tasks"]
    step["approval"] = {"chain": [{"approver": {"department": "legal", "level": 2}}]}
    big = {"field": "capex_total", "op": "gt", "value": 1000000}
    flow["reassign"] = {
        "by": "level_above",
        "exceptions": [
            {"only": "approvals", "by": [{"role": "business_admin", "when": big}]},
        ],
    }
    return doc


@pytest.fixture(scope="module")
def world() -> Iterator[World]:
    with built(workflow(), PEOPLE, ROLES) as w:
        yield w


def approval(w: World, capex: int) -> tuple[str, str]:
    """A case of `capex` whose Licence check Asha sent: its code and its open approval."""
    code = w.start(capex_total=capex)
    done = w.ok("asha", w.step(code), "submit", values=ANSWER)
    assert done["status"] == "committed", done

    def found() -> list[dict[str, Any]]:  # a Legal L2 is its candidate
        rows = w.http.get("/app/tasks", params={"case": code}, headers=w.auth("boss")).json()
        return [t for t in rows if t["form_key"] == APPROVAL]

    (task,) = eventually(found)
    return code, str(task["id"])


def team(w: World, who: str) -> dict[str, dict[str, Any]]:
    response = w.http.get("/app/team/tasks", headers=w.auth(who))
    assert response.status_code == 200, response.text
    return {t["id"]: t for t in response.json()}


def test_the_business_admin_takes_an_11_lakh_approval_and_never_meets_a_9_lakh_one(
    world: World,
) -> None:
    """AC 1."""
    code, big = approval(world, 1100000)
    _, small = approval(world, 900000)
    mine = team(world, "priya")
    assert mine[big]["can_take"] is True and small not in mine
    assert world.detail("priya", big)["editable"] is True
    page = world.http.get(f"/app/cases/{code}", headers=world.auth("priya")).json()
    assert [t["can_act"] for t in page["tasks"] if t["id"] == big] == [True]
    for path in ("", "/assignee/candidates"):
        hidden = world.http.get(f"/app/tasks/{small}{path}", headers=world.auth("priya"))
        assert hidden.status_code == 404, hidden.text  # never 403
    assert world.post("priya", small, "claim").status_code == 404
    world.ok("priya", big, "claim")
    done = world.ok("priya", big, "submit", values={}, outcome="approve")
    assert done["status"] == "committed", done


def test_a_list_leaves_out_everyone_it_does_not_name(world: World) -> None:
    """Legal L3 isn't the approval's candidate and the policy names another: not there for them.
    The approval's own people keep it, and someone with no role has no team page at all."""
    _, step = approval(world, 1100000)
    assert step not in team(world, "sup")
    assert world.http.get(f"/app/tasks/{step}", headers=world.auth("sup")).status_code == 404
    assert world.detail("boss", step)["editable"] is True
    assert world.http.get("/app/team/tasks", headers=world.auth("omar")).status_code == 403
    assert world.http.get(f"/app/tasks/{step}", headers=world.auth("omar")).status_code == 404


def test_the_business_admin_takes_a_held_approval_over(world: World) -> None:
    _, step = approval(world, 1100000)
    world.ok("boss", step, "claim")
    assert team(world, "priya")[step]["can_take"] is False
    assert world.post("priya", step, "claim").status_code == 409  # "With Boss"
    moved = world.ok("priya", step, "assignee", user_id=world.ids["priya"], reason="Boss is away")
    assert moved["assignee"] == world.ids["priya"]
    assert world.detail("priya", step)["editable"] is True


def test_work_without_an_exception_stays_with_the_departments_heads(world: World) -> None:
    """AC 3: the Licence check itself keeps the default: level 2 and above read and reassign it."""
    step = world.step(world.start(capex_total=1100000))
    assert step not in team(world, "priya")
    assert world.http.get(f"/app/tasks/{step}", headers=world.auth("priya")).status_code == 404
    listed = team(world, "sup")
    assert listed[step]["can_take"] is False
    assert world.detail("sup", step)["editable"] is False
    assert world.post("sup", step, "claim").status_code == 403
    world.ok("sup", step, "assignee", user_id=world.ids["bina"], reason="hers")
    world.ok("sup", step, "unclaim")
    assert world.detail("asha", step)["editable"] is True
