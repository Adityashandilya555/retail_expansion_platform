"""Issue 502 on the local stack: an approval step that accepts "this level or above":
`pytest -m integration` after scripts/dev-up.sh.

A Licence check any Legal level may do, that Legal L2 or above approves.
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
    "dev": [("legal", 1)],
    "sup": [("legal", 3)],
    "head": [("legal", 3)],
}
"""Nobody holds Legal L2: before issue 502 its approval would wait for ever."""


@pytest.fixture(autouse=True)
def env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Replaces conftest's per-test key: the registry row is sealed with test_tasks' KEY."""
    for k, v in env_vars().items():
        monkeypatch.setenv(k, v)


def workflow() -> dict[str, Any]:
    doc = holder_workflow()
    (step,) = doc["flows"][0]["stages"][0]["tasks"]
    step["performer"] = {"department": "legal", "level": 1, "or_above": True}
    approver = {"department": "legal", "level": 2, "or_above": True}
    step["approval"] = {"chain": [{"approver": approver}]}
    return doc


@pytest.fixture(scope="module")
def world() -> Iterator[World]:
    with built(workflow(), PEOPLE) as w:
        yield w


def approval(w: World, by: str) -> str:
    """The open approval of a Licence check `by` sent, from Head's own list."""
    code = w.start()
    done = w.ok(by, w.step(code), "submit", values=ANSWER)
    assert done["status"] == "committed", done

    def found() -> list[dict[str, Any]]:
        rows = w.http.get("/app/tasks", params={"case": code}, headers=w.auth("head")).json()
        return [t for t in rows if t["form_key"] == APPROVAL]

    (task,) = eventually(found)
    return str(task["id"])


def test_an_l3_takes_and_approves_an_l2_step(world: World) -> None:
    """AC 1."""
    step = approval(world, "asha")
    assert world.detail("head", step)["editable"] is True
    world.ok("head", step, "claim")
    done = world.ok("head", step, "submit", values={}, outcome="approve")
    assert done["status"] == "committed", done


def test_an_l3_who_did_the_work_still_cannot_approve_it(world: World) -> None:
    """AC 2: separation of duties."""
    step = approval(world, "sup")
    seen = world.detail("sup", step)
    assert seen["editable"] is False and "someone else must approve" in seen["read_only_reason"]
    assert world.post("sup", step, "claim").status_code == 403
    refused = world.post("sup", step, "submit", values={}, outcome="approve")
    assert refused.status_code == 403, refused.text
    assert world.detail("head", step)["editable"] is True
