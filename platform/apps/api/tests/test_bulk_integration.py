"""Bulk actions (#698) against a real database and engine: `pytest -m integration` after dev-up.sh.

The world of `test_close_case_integration`, with a step to send in Legal and a city picked
from a data list.
"""

import json
from typing import Any

import pytest

from .conftest import eventually
from .test_close_case_integration import EXEC, World, env, step, workflow, world  # noqa: F401
from .test_publish import vault_sql

pytestmark = pytest.mark.integration


def bulk_workflow() -> dict[str, Any]:
    doc = workflow()
    doc["flows"][0]["broadcasts"] = [
        {"key": "recheck", "label": "Re-check", "stages": ["legal"], "step": step("recheck")}
    ]
    doc["lists"] = [
        {"key": "bulk_cities", "label": "Cities", "columns": [{"key": "name", "label": "Name"}]}
    ]
    doc["fields"]["city"] = {
        "type": "select",
        "label": "City",
        "options_from": {"list": "bulk_cities", "label": "name"},
    }
    doc["forms"]["start"]["sections"][0]["rows"].append([{"field": "city"}])
    return doc


def test_only_the_named_cases_are_acted_on(world: World) -> None:  # noqa: F811
    vault_sql("qsr", "update app.drafts set workflow = %s::jsonb", json.dumps(bulk_workflow()))
    world.call("owner", "POST", "/publish", json={})
    vault_sql(
        "qsr", "update app.users set is_client_admin = true where id = %s", world.users["head"]
    )

    def bulk(path: str, status: int = 200, **body: Any) -> Any:
        body = {"flow": "launch", "stage": "legal", **body}
        return world.call("head", "POST", f"/app/admin/{path}", status, json=body)

    for name in ("Pune", "Bengaluru"):
        world.call(
            "head",
            "POST",
            "/app/admin/lists/bulk_cities/rows",
            201,
            json={"values": {"name": name}},
        )
    options = world.call("head", "GET", "/app/admin/bulk/options/launch")
    assert options == {"city": ["Bengaluru", "Pune"]}

    codes = [world.start(name=f"Site {n}", city="Pune") for n in range(4)]
    for code in codes[:3]:
        world.submit(code, "Visit")
        assert eventually(lambda code=code: world.names(code) == ["Draw", "Sign"])
    first, second, third, in_bd = codes

    shown = bulk("bulk/select", fields={"city": "Pune"})
    assert [(c["code"], c["title"]) for c in shown["cases"]] == [
        (third, "Site 2"),
        (second, "Site 1"),
        (first, "Site 0"),
    ]
    assert sorted(shown["cases"][0]["stages"]) == ["Design", "Legal"]
    assert (shown["total"], shown["more"]) == (3, False)
    assert bulk("bulk/select", after=third)["cases"] == shown["cases"][1:]
    assert bulk("bulk/select", fields={"city": "Bengaluru"})["cases"] == []
    assert bulk("bulk/select", stage=None)["total"] == 4

    late = world.start(name="Late", city="Pune")  # came in after the list was shown
    world.submit(late, "Visit")
    world.submit(second, "Sign")  # and this one left Legal
    named = [first, second, third, in_bd]
    left = [{"code": c, "why": "Not in Legal any more"} for c in (second, in_bd)]
    held = bulk("bulk/hold", codes=named, reason="Freeze")
    assert (held["cases"], held["skipped"]) == ([first, third], left)
    on_hold = {c["code"] for c in world.call("asha", "GET", "/app/cases") if c["on_hold"]}
    assert on_hold == {first, third}

    sent = bulk("broadcasts/recheck", codes=[*named, late])
    assert sent["cases"] == [late]
    assert {s["code"]: s["why"] for s in sent["skipped"]} == {
        first: "The case is on hold",
        third: "The case is on hold",
        second: "Not in Legal any more",
        in_bd: "Not in Legal any more",
    }
    assert "Recheck" in world.names(late)

    resumed = bulk("bulk/resume", stage=None, codes=held["cases"], reason="Over")
    assert (resumed["cases"], resumed["skipped"]) == ([first, third], [])

    # a case whose clean-up still runs isn't open: it isn't listed
    world.close(first)
    assert first not in {c["code"] for c in bulk("bulk/select", stage=None)["cases"]}

    bulk("bulk/hold", 422, codes=[], reason="x")
    old = {"filter": {"flow": "launch"}, "reason": "x"}
    world.call("head", "POST", "/app/admin/bulk/hold", 422, json=old)
    world.call(
        "asha",
        "POST",
        "/app/admin/bulk/hold",
        403,
        json={"flow": "launch", "codes": [third], "reason": "x"},
    )
    vault_sql("qsr", "delete from app.list_rows where list_key = 'bulk_cities'")
