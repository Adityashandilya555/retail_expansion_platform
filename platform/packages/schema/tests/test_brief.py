"""The brief (#352): schema v6, the upgrade from v5, and `brief_open`."""

import copy
import json
from pathlib import Path
from typing import Any

import pytest

from zm_schema import coverage, migrate, validate
from zm_schema.versioning import CURRENT_VERSION, upgrade

TEMPLATES = Path(__file__).resolve().parents[2] / "templates"
KEYS = ["blank", "qsr", "matrix-retail"]


def template(key: str) -> dict[str, Any]:
    return json.loads((TEMPLATES / key / "workflow.json").read_text())


def v5(doc: dict[str, Any]) -> dict[str, Any]:
    """`doc` as it was stored before the brief."""
    old = {k: v for k, v in copy.deepcopy(doc).items() if k != "brief"}
    return {**old, "schema_version": 5}


def item(i: str, state: str = "open", **more: Any) -> dict[str, Any]:
    return {"id": i, "part": "approvals", "ask": f"Who approves {i}?", "state": state, **more}


def test_a_v5_draft_upgrades_with_an_empty_brief() -> None:
    assert CURRENT_VERSION == 8
    old = v5(template("blank"))
    before = copy.deepcopy(old)
    up = upgrade(old)
    assert old == before  # the stored document is never changed
    assert up["schema_version"] == 8 and up["brief"] == {"items": []}
    assert migrate(old).brief.items == []


@pytest.mark.parametrize("key", KEYS)
def test_a_v5_draft_and_its_v6_with_a_brief_compile_byte_for_byte_alike(key: str) -> None:
    """The compiler ignores the brief: BPMN, DMN, forms and the UI specs are the same."""
    from dataclasses import asdict

    from zm_compiler import compile

    briefed = upgrade(v5(template(key)))
    briefed["brief"] = {
        "items": [
            item("who_starts", "answered", answer="BD L1", refs=["flows[0].start"]),
            item("capex", "default", answer="CFO above ₹50 L"),
            item("audits", "not_needed"),
        ]
    }
    old, new = compile(migrate(v5(template(key))), "pilot"), compile(migrate(briefed), "pilot")
    assert old.bpmn == new.bpmn  # every .bpmn and .dmn resource, as bytes
    assert asdict(old) == asdict(new)


@pytest.mark.parametrize("key", KEYS)
def test_each_template_upgrades_from_v5_and_passes_coverage(key: str) -> None:
    doc = upgrade(v5(template(key)))
    assert validate(doc) == []
    # an older draft says nothing of what the client needs (issue 539); nothing else is missing
    assert [g.rule for g in coverage(doc) if g.severity == "error"] == ["brief_empty"]


def test_an_open_item_is_an_error_gap_naming_it() -> None:
    doc = template("blank")
    doc["brief"] = {"items": [item("capex"), item("audits", "answered", answer="none")]}
    [gap] = [g for g in coverage(doc) if g.severity == "error"]
    assert (gap.rule, gap.path, gap.tool) == ("brief_open", "brief.items[0]", "set_brief")
    assert "'capex'" in gap.message and "Who approves capex?" in gap.message
    for state in ("answered", "default", "not_needed"):
        doc["brief"]["items"][0]["state"] = state
        assert [g for g in coverage(doc) if g.rule == "brief_open"] == []


def test_no_items_pass() -> None:
    assert [g for g in coverage(template("blank")) if g.rule == "brief_open"] == []


def test_brief_items_are_checked() -> None:
    doc = template("blank")
    doc["brief"] = {"items": [item("a"), item("a", "answered")]}
    assert [str(e) for e in validate(doc)] == ["brief.items[1].id: duplicate brief item id 'a'"]
    doc["brief"] = {"items": [{**item("b"), "part": "weather"}]}
    assert [e.path for e in validate(doc)] == ["brief.items[0].part"]
    doc["brief"] = {"items": [{**item("c"), "state": "maybe"}]}
    assert [e.path for e in validate(doc)] == ["brief.items[0].state"]
