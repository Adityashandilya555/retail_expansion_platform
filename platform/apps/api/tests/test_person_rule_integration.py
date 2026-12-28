"""Issue 493 on the local stack: a rule reads who did a step and who started the case:
`pytest -m integration` after scripts/dev-up.sh.

Legal L3 approves a Licence check, but not one Legal L2 or above did; and the step is only for a
case that a holder of the CFO role didn't start.
"""

from collections.abc import Iterator
from typing import Any

import pytest

from .conftest import eventually
from .test_step_holder_integration import ANSWER, START, World, built
from .test_step_holder_integration import workflow as holder_workflow
from .test_tasks import env_vars

pytestmark = pytest.mark.integration

APPROVAL = "zm:ppl_l1__appr_legal_L3"
PEOPLE: dict[str, list[tuple[str, int]]] = {
    "dev": [("legal", 1)],
    "lead": [("legal", 2)],
    "sup": [("legal", 3)],
    "cfo": [("legal", 3)],
}


@pytest.fixture(autouse=True)
def env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Replaces conftest's per-test key: the registry row is sealed with test_tasks' KEY."""
    for k, v in env_vars().items():
        monkeypatch.setenv(k, v)


def workflow() -> dict[str, Any]:
    doc = holder_workflow()
    roles = doc["org"].setdefault("roles", [])
    if not any(r["key"] == "cfo" for r in roles):
        roles.append({"key": "cfo", "name": "CFO"})
    (step,) = doc["flows"][0]["stages"][0]["tasks"]
    step["performer"] = {"department": "legal", "level": 1, "or_above": True}
    step["skip_if"] = {"person": "initiator", "is": {"role": "cfo"}}
    senior = {"department": "legal", "level": 2, "or_above": True}
    junior_did = {"not": {"person": {"did": "ppl_l1"}, "is": senior}}
    approver = {"department": "legal", "level": 3}
    step["approval"] = {"chain": [{"approver": approver, "when": junior_did}], "allow_self": True}
    return doc


@pytest.fixture(scope="module")
def world() -> Iterator[World]:
    with built(workflow(), PEOPLE, {"cfo": "cfo"}) as w:
        yield w


def case(w: World, code: str) -> dict[str, Any]:
    response = w.http.get(f"/app/cases/{code}", headers=w.auth("sup"))
    assert response.status_code == 200, response.text
    out: dict[str, Any] = response.json()
    return out


def approvals(w: World, code: str) -> list[dict[str, Any]]:
    rows = w.http.get("/app/tasks", params={"case": code}, headers=w.auth("sup")).json()
    return [t for t in rows if t["form_key"] == APPROVAL]


def finished(w: World, code: str) -> bool:
    def over() -> bool:
        return case(w, code)["stages"][0]["state"] in ("done", "completed")

    return bool(eventually(over))


def test_a_junior_persons_work_is_approved(world: World) -> None:
    code = world.start()
    done = world.ok("dev", world.step(code), "submit", values=ANSWER)
    assert done["status"] == "committed", done
    assert len(eventually(lambda: approvals(world, code))) == 1


def test_a_senior_persons_work_is_not(world: World) -> None:
    code = world.start()
    done = world.ok("lead", world.step(code), "submit", values=ANSWER)
    assert done["status"] == "committed", done
    assert finished(world, code) and approvals(world, code) == []


def test_a_case_a_role_holder_started_skips_the_step(world: World) -> None:
    """The issue's acceptance criterion, with a role in place of a level."""
    body = {"flow": "store_launch", "values": START}
    started = world.http.post("/app/cases", json=body, headers=world.auth("cfo"))
    assert started.status_code == 201, started.text
    assert finished(world, started.json()["code"])
