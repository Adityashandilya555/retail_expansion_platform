"""What a stage reads of the step that started it (issue 483), against a real database and engine:
`pytest -m integration` after dev-up.sh. qsr runs a flow where A1 starts B while A3 is open."""

import uuid
from collections.abc import Iterator
from typing import Any

import pytest

from .conftest import eventually, with_flow_pages
from .test_pick_from_integration import World, env, levels, opened, section  # noqa: F401
from .test_publish import vault_sql

pytestmark = pytest.mark.integration

PLAN = {"key": "", "sha256": "0" * 64, "name": "plan.pdf"}


def workflow() -> dict[str, Any]:
    exec_, head = ({"department": "bd", "level": n, "or_above": False} for n in (1, 2))
    a1 = {"id": "a1", "name": "A1", "performer": exec_, "form": "a1"}
    a3 = {"id": "a3", "name": "A3", "performer": head, "form": "a3"}
    b1 = {
        "id": "b1",
        "name": "B1",
        "performer": {"from_field": "owner"},
        "show": ["score", "plan", "note"],
        "show_unfilled": ["note"],
    }
    lanes = [{"key": "together", "lanes": [[a1], [a3]]}]
    doc: dict[str, Any] = {
        "schema_version": 9,
        "org": {
            "departments": [
                {"key": "bd", "name": "BD", "levels": levels("Exec", "Head")},
                {"key": "design", "name": "Design", "levels": levels("Exec", "Head")},
            ],
            "roles": [{"key": "cfo", "name": "CFO"}],
            "regions": [{"key": "west", "name": "West"}, {"key": "east", "name": "East"}],
        },
        "flows": [
            {
                "key": "launch",
                "name": "Launch",
                "case_label": "Site",
                "case_code": {"pattern": "TV-{seq:4}"},
                "start": {"performers": [exec_], "form": "start"},
                "stages": [
                    {"key": "a", "name": "A", "department": "bd", "tasks": lanes},
                    {
                        "key": "b",
                        "name": "B",
                        "department": "design",
                        "after": [{"stage": "a", "step": "a1"}],
                        "if_not_met": "skip",
                        "run_if": {"field": "score", "op": "gt", "value": 50},
                        "tasks": [b1],
                    },
                ],
            }
        ],
        "fields": {
            "site_name": {"type": "text", "label": "Site name", "required": True},
            "zone": {"type": "text", "label": "Zone"},
            "score": {"type": "number", "label": "Score", "required": True},
            "owner": {"type": "user", "label": "Owner", "required": True},
            "plan": {
                "type": "document",
                "label": "Plan",
                "required": True,
                "document": {"accept": ["pdf"], "max_mb": 5},
            },
            "note": {"type": "text", "label": "Note", "required": True},
        },
        "forms": {
            "start": section("site_name", "zone"),
            "a1": section("score", "owner", "plan"),
            "a3": section("note"),
        },
        "apps": {"theme": "quartz", "nav": [], "pages": []},
        "kpis": [],
    }
    return with_flow_pages(doc)


@pytest.fixture(scope="module")
def world() -> Iterator[World]:
    yield from opened(workflow())


def answered(world: World, score: int) -> tuple[str, dict[str, str]]:
    """A case whose A1 is sent with `score` and a plan (its upload is made up: no storage)."""
    case = world.start()
    task = world.task("asha", case["code"])
    plan = {**PLAN, "key": f"cases/{case['code']}/a1/plan/{uuid.uuid4()}-plan.pdf"}
    vault_sql(
        "qsr",
        "insert into app.files (case_id, flow_key, task_def_key, field, key, name, size_bytes,"
        " sha256, status, uploaded_by) select id, 'launch', 'a1', 'plan', %s, %s, 1, %s,"
        " 'confirmed', %s from app.cases where code = %s",
        plan["key"],
        plan["name"],
        plan["sha256"],
        world.users["asha"],
        case["code"],
    )
    world.submit("asha", task, score=score, owner=world.id("west1"), plan=plan)
    return case["code"], plan


def test_b1_shows_what_a1_filled_and_says_what_a3_has_not(world: World) -> None:
    code, plan = answered(world, 80)
    b1 = world.task("west1", code)  # B's rule and B1's holder read A1's form
    a3 = world.task("head", code)  # A is still open
    seen = world.call("west1", "GET", f"/app/tasks/{b1}", 200)
    assert seen["show"]["score"] == 80 and seen["show"]["plan"] == plan
    assert seen["show"].get("note") is None and seen["show_labels"]["note"] == "Note"
    assert seen["form"]["schema"]["x-zm-show-unfilled"] == ["note"]
    world.submit("head", a3, note="Ready")
    seen = world.call("west1", "GET", f"/app/tasks/{b1}", 200)
    assert seen["show"]["note"] == "Ready"


def test_a_score_too_low_skips_b(world: World) -> None:
    code, _ = answered(world, 40)

    def skipped() -> list[tuple[Any, ...]]:
        return vault_sql(
            "qsr",
            "select 1 from operaton.act_hi_varinst v join app.cases c"
            " on c.process_instance_id = v.proc_inst_id_"
            " where c.code = %s and v.name_ = 'm_b' and v.text_ = 'skipped'",
            code,
        )

    assert eventually(skipped)
    assert world.call("west1", "GET", f"/app/tasks?scope=mine&case={code}", 200) == []
