"""Issue 494 on the local stack: a client admin changes a limit: `pytest -m integration` after
scripts/dev-up.sh.

Legal L3 approves a Licence check of a store above a cost, which is a limit.
"""

from collections.abc import Iterator
from typing import Any

import pytest

from .conftest import eventually
from .test_publish import vault_sql
from .test_step_holder_integration import ANSWER, World, built
from .test_step_holder_integration import workflow as holder_workflow
from .test_tasks import env_vars

pytestmark = pytest.mark.integration

APPROVAL = "zm:ppl_l1__appr_legal_L3"
PEOPLE: dict[str, list[tuple[str, int]]] = {"dev": [("legal", 1)], "sup": [("legal", 3)]}
URL = "/app/admin/limits"


@pytest.fixture(autouse=True)
def env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Replaces conftest's per-test key: the registry row is sealed with test_tasks' KEY."""
    for k, v in env_vars().items():
        monkeypatch.setenv(k, v)


def workflow() -> dict[str, Any]:
    doc = holder_workflow()
    doc["fields"]["store_cost"] = {"type": "number", "label": "Cost", "required": True}
    form = doc["forms"][doc["flows"][0]["start"]["form"]]
    form["sections"][0]["rows"].append([{"field": "store_cost"}])
    doc["limits"] = {
        "l3_above": {"label": "L3 approves above", "value": 100, "min": 10, "max": 1000}
    }
    above = {"field": "store_cost", "op": "gt", "value": {"limit": "l3_above"}}
    (step,) = doc["flows"][0]["stages"][0]["tasks"]
    step["performer"] = {"department": "legal", "level": 1}
    approver = {"department": "legal", "level": 3}
    step["approval"] = {"chain": [{"approver": approver, "when": above}]}
    return doc


@pytest.fixture(scope="module")
def world() -> Iterator[World]:
    vault_sql("pilot", "delete from app.limit_changes")
    with built(workflow(), PEOPLE) as w:
        vault_sql(
            "pilot", "update app.users set is_client_admin = true where id = %s", w.ids["sup"]
        )
        yield w
        vault_sql("pilot", "delete from app.limit_changes")


def change(w: World, value: float | None, seen: float, who: str = "sup") -> Any:
    body = {"value": value, "seen": seen, "reason": "Policy"}
    return w.http.put(f"{URL}/l3_above", json=body, headers=w.auth(who))


def asks_l3(w: World, code: str) -> bool:
    """Whether the Licence check, once sent, goes to Legal L3; else its stage is done."""
    done = w.ok("dev", w.step(code), "submit", values=ANSWER)
    assert done["status"] == "committed", done

    def settled() -> str | None:
        rows = w.http.get("/app/tasks", params={"case": code}, headers=w.auth("sup")).json()
        if any(t["form_key"] == APPROVAL for t in rows):
            return "asked"
        case = w.http.get(f"/app/cases/{code}", headers=w.auth("sup")).json()
        return "done" if case["stages"][0]["state"] == "done" else None

    return bool(eventually(settled) == "asked")


def test_new_cases_use_a_changed_limit_and_running_ones_keep_theirs(world: World) -> None:
    """The acceptance criterion, in one go: a case is started on each side of the change."""
    before = world.start(store_cost=150)
    assert change(world, 200, seen=100).status_code == 204
    after = world.start(store_cost=150)
    assert asks_l3(world, before) is True  # 150 is above the 100 it started with
    assert asks_l3(world, after) is False

    page = world.http.get(URL, headers=world.auth("sup")).json()
    [limit] = page["limits"]
    assert (limit["value"], limit["published"]) == (200, 100)
    [logged] = page["changes"]
    assert (logged["old"], logged["new"], logged["reason"]) == (100, 200, "Policy")
    assert logged["by_name"] == "Sup"

    assert change(world, None, seen=200).status_code == 204  # the published one again
    assert asks_l3(world, world.start(store_cost=150)) is True


def test_a_change_is_an_admins_within_the_bounds_and_of_what_they_saw(world: World) -> None:
    now = world.http.get(URL, headers=world.auth("sup")).json()["limits"][0]["value"]
    assert change(world, 50, seen=now, who="dev").status_code == 403
    assert "At most 1000" in change(world, 5000, seen=now).text
    assert "At least 10" in change(world, 1, seen=now).text
    assert "It is this already" in change(world, now, seen=now).text
    assert "It is this already" in change(world, None, seen=now).text  # no own value to give up
    assert change(world, 50, seen=now + 1).status_code == 409
    missing = world.http.put(f"{URL}/nope", json={"value": 5, "seen": 1}, headers=world.auth("sup"))
    assert missing.status_code == 404


def test_an_own_value_the_same_as_the_published_one_can_be_given_up(world: World) -> None:
    """A publish may catch up with an admin's value: it is still theirs until they clear it."""

    def changed() -> bool:
        page = world.http.get(URL, headers=world.auth("sup")).json()
        return bool(page["limits"][0]["changed"])

    assert changed() is False
    who = world.ids["sup"]
    sql = "insert into app.limit_changes (key, old, new, changed_by) values (%s, 200, 100, %s)"
    vault_sql("pilot", sql, "l3_above", who)
    assert changed() is True
    assert change(world, None, seen=100).status_code == 204
    assert changed() is False
