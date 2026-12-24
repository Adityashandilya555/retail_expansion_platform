"""Which status a case shows when departments work at once (issue 465), on the local stack:
`pytest -m integration` after scripts/dev-up.sh.

Design draws (Concept, then Drawings) while Finance pays the token; Launch comes after both.
"""

from collections.abc import Iterator
from typing import Any

import pytest

from .conftest import eventually
from .test_people import workflow as people_workflow
from .test_step_holder_integration import World, built, env  # noqa: F401

pytestmark = pytest.mark.integration

PEOPLE = {"sup": [("legal", 3)], "dina": [("design", 1)], "fay": [("finance", 1)]}
DESIGN = {"department": "design", "name": "Design", "key": "drawings", "label": "Drawings"}
FINANCE = {"department": "finance", "name": "Finance", "key": "token", "label": "Token paid"}


def workflow(status_from: str) -> dict[str, Any]:
    doc = people_workflow()
    levels = [{"n": 1, "name": "Executive"}]
    doc["org"]["departments"].append({"key": "finance", "name": "Finance", "levels": levels})
    doc["fields"]["note"] = {"type": "text", "label": "Note"}
    section = {"key": "note", "title": "Note", "rows": [[{"field": "note"}]]}
    doc["forms"]["note"] = {"sections": [section]}

    def step(id_: str, department: str, **more: Any) -> dict[str, Any]:
        who = {"department": department, "level": 1}
        return {"id": id_, "name": id_, "performer": who, "form": "note", **more}

    flow = doc["flows"][0]
    lanes = [
        [
            step("draw_concept", "design", sets_status="concept"),
            step("draw", "design", sets_status="drawings"),
        ],
        [step("pay", "finance", sets_status="token")],
    ]
    flow["stages"][0]["tasks"] = [{"key": "both", "lanes": lanes}]
    flow["stages"].append(
        {
            "key": "launch",
            "name": "Launch",
            "department": "legal",
            "after": [flow["stages"][0]["key"]],
            "tasks": [step("open_it", "design")],
        }
    )
    flow["statuses"] = [
        {"key": "concept", "label": "Concept"},
        {"key": "drawings", "label": "Drawings"},
        {"key": "token", "label": "Token paid"},
    ]
    flow["status_from"] = status_from
    flow["repair_by"] = [{"department": "legal", "level": 3}]
    at = {"label": "At drawings", "type": "open", "status": "drawings"}
    doc["kpis"] += [{"key": "main", **at}, {"key": "design", **at, "status_of": "design"}]
    return doc


@pytest.fixture(scope="module", params=["per_department", "highest_rank", "last_change"])
def world(request: pytest.FixtureRequest) -> Iterator[tuple[World, str]]:
    with built(workflow(request.param), PEOPLE) as w:
        yield w, request.param


def submit(w: World, who: str, code: str, form: str) -> None:
    def found() -> list[dict[str, Any]]:
        listed = w.http.get("/app/tasks", params={"case": code}, headers=w.auth(who)).json()
        return [t for t in listed if t["form_key"] == f"zm:{form}"]

    (task,) = eventually(found)
    w.ok(who, task["id"], "submit", values={"note": "done"})


def listed(w: World, **query: str) -> list[dict[str, Any]]:
    response = w.http.get("/app/cases", params=query, headers=w.auth("sup"))
    assert response.status_code == 200, response.text
    return list(response.json())


def test_design_is_on_drawings_and_finance_on_token_paid(world: tuple[World, str]) -> None:
    w, status_from = world
    code = w.start()
    submit(w, "fay", code, "pay")
    submit(w, "dina", code, "draw_concept")
    assert [s["label"] for s in listed(w)[0]["statuses"]] == ["Concept", "Token paid"]
    submit(w, "dina", code, "draw")
    page = w.http.get(f"/app/cases/{code}", headers=w.auth("sup")).json()
    [row] = listed(w)
    # the lower Drawings came last: it replaces Token paid only as the last change
    main = "drawings" if status_from == "last_change" else "token"
    for shown in (page, row):
        assert shown["statuses"] == [DESIGN, FINANCE]
        assert shown["status_key"] == main

    def codes(**query: str) -> list[str]:
        return [c["code"] for c in listed(w, **query)]

    assert codes(status_key=main) == [code]
    assert codes(status_key="concept") == codes(status_key="concept", status_of="*") == []
    assert codes(status_key="drawings", status_of="*") == [code]
    assert codes(status_key="drawings", status_of="design") == [code]
    assert codes(status_key="drawings", status_of="finance") == []
    [flow] = w.http.get("/app/ui", headers=w.auth("sup")).json()["flows"]
    assert flow["status_from"] == status_from

    kpis = w.http.get("/app/kpis?keys=main,design", headers=w.auth("sup")).json()
    assert {k["key"]: k["value"] for k in kpis} == {"main": main == "drawings", "design": 1}


def test_once_the_case_is_moved_back_a_lower_status_shows_again(world: tuple[World, str]) -> None:
    w, _ = world
    code = listed(w)[0]["code"]
    body = {"action": "move", "stage": "statutory", "reason": "New landlord"}
    moved = w.http.post(f"/app/cases/{code}/repair", json=body, headers=w.auth("sup"))
    assert moved.status_code == 200, moved.text
    assert listed(w)[0]["status_key"] in ("token", "drawings")  # what it had, until the next one
    submit(w, "dina", code, "draw_concept")
    assert listed(w)[0]["status_key"] == "concept"
