"""Issue 505 on the local stack: an approval step with a name and a form of its own:
`pytest -m integration` after scripts/dev-up.sh.

Legal L2 approves a Licence check as "Board sign-off", with the date the board approved it and, if
there is one, a cost; Legal L3 approves after them when that cost is above 100.
"""

from collections.abc import Iterator
from typing import Any

import pytest

from .conftest import eventually
from .test_step_holder_integration import ANSWER, World, built
from .test_step_holder_integration import workflow as holder_workflow
from .test_tasks import env_vars

pytestmark = pytest.mark.integration

BOARD, HEAD = "zm:ppl_l1__appr_legal_L2", "zm:ppl_l1__appr_legal_L3"
PEOPLE: dict[str, list[tuple[str, int]]] = {
    "asha": [("legal", 1)],
    "dev": [("legal", 1)],
    "lead": [("legal", 2)],
    "sup": [("legal", 3)],
}


@pytest.fixture(autouse=True)
def env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Replaces conftest's per-test key: the registry row is sealed with test_tasks' KEY."""
    for k, v in env_vars().items():
        monkeypatch.setenv(k, v)


def workflow() -> dict[str, Any]:
    doc = holder_workflow()
    doc["fields"]["board_date"] = {"type": "date", "label": "Board date", "required": True}
    doc["fields"]["board_cost"] = {"type": "number", "label": "Board cost"}
    rows = [[{"field": "board_date"}], [{"field": "board_cost"}]]
    doc["forms"]["board"] = {"sections": [{"key": "b", "title": "Board", "rows": rows}]}
    (step,) = doc["flows"][0]["stages"][0]["tasks"]
    above = {"field": "board_cost", "op": "gt", "value": 100}
    step["approval"] = {
        "chain": [
            {
                "approver": {"department": "legal", "level": 2},
                "name": "Board sign-off",
                "form": "board",
            },
            {"approver": {"department": "legal", "level": 3}, "when": above},
        ]
    }
    return doc


@pytest.fixture(scope="module")
def world() -> Iterator[World]:
    with built(workflow(), PEOPLE) as w:
        yield w


def listed(w: World, who: str, code: str, form: str) -> dict[str, Any]:
    def found() -> list[dict[str, Any]]:
        rows = w.http.get("/app/tasks", params={"case": code}, headers=w.auth(who)).json()
        return [t for t in rows if t["form_key"] == form]

    (task,) = eventually(found)
    return dict(task)


def checked(w: World) -> str:
    """A case whose Licence check Asha sent."""
    code = w.start()
    done = w.ok("asha", w.step(code), "submit", values=ANSWER)
    assert done["status"] == "committed", done
    return code


def test_the_approver_sees_the_name_and_the_date_is_saved(world: World) -> None:
    """The acceptance criterion; and the next approval reads what they gave."""
    code = checked(world)
    task = listed(world, "lead", code, BOARD)
    assert task["name"] == "Board sign-off"
    shown = world.detail("lead", task["id"])
    assert "board_date" in shown["form"]["schema"]["properties"]

    refused = world.post("lead", task["id"], "submit", values={}, outcome="approve")
    assert refused.status_code == 422 and "/board_date" in refused.text, refused.text
    given = {"board_date": "2026-12-20", "board_cost": 500}
    done = world.ok("lead", task["id"], "submit", values=given, outcome="approve")
    assert done["status"] == "committed", done

    head = world.detail("sup", listed(world, "sup", code, HEAD)["id"])
    assert {"board_date", "board_cost"} <= set(head["form"]["schema"]["x-zm-show"])
    case = world.http.get(f"/app/cases/{code}", headers=world.auth("sup"))
    assert case.status_code == 200 and "2026-12-20" in case.text, case.text


def test_a_send_back_needs_no_date_and_saves_none(world: World) -> None:
    code = checked(world)
    task = listed(world, "lead", code, BOARD)
    body: dict[str, Any] = {"values": {"board_cost": 7}, "outcome": "send_back", "comment": "Redo"}
    done = world.ok("lead", task["id"], "submit", **body)
    assert done["status"] == "committed", done
    # the step it approves is open again, and Approve then ends the chain: no cost, no Legal L3
    again = world.ok("asha", world.step(code), "submit", values=ANSWER)
    assert again["status"] == "committed", again
    task = listed(world, "lead", code, BOARD)
    done = world.ok(
        "lead", task["id"], "submit", values={"board_date": "2026-12-21"}, outcome="approve"
    )
    assert done["status"] == "committed", done
    case = world.http.get(f"/app/cases/{code}", headers=world.auth("sup"))
    assert case.status_code == 200 and "2026-12-21" in case.text, case.text
