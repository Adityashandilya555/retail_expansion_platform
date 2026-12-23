"""Who a person field may pick (issues 221, 508): the shapes, what validation refuses, and who
matches an entry."""

import copy
import json
from pathlib import Path
from typing import Any

import pytest

from zm_compiler import compile
from zm_schema import migrate, picks, validate
from zm_schema.semantics import roles_used

ROOT = Path(__file__).parents[2]
RETAIL = json.loads((ROOT / "templates" / "matrix-retail" / "workflow.json").read_text())
DESIGN = {"department": "design", "level": 1, "or_above": False}
REGION = {"region_from": "zone"}


def draft(pick_from: Any, *, start: tuple[str, ...] = ("zone",)) -> dict[str, Any]:
    """Matrix Retail with regions, a role, and `design_exec` limited by `pick_from`; `start` are
    fields added to the start form."""
    doc = copy.deepcopy(RETAIL)
    doc["org"]["regions"] = [{"key": "west", "name": "West"}, {"key": "east", "name": "East"}]
    doc["org"]["roles"] = [{"key": "lead", "name": "Design Lead"}]
    options = [{"id": "west", "label": "West"}, {"id": "east", "label": "East"}]
    doc["fields"]["zone"] = {"type": "select", "label": "Zone", "options": options}
    doc["fields"]["design_exec"]["pick_from"] = pick_from
    form = doc["forms"][doc["flows"][0]["start"]["form"]]
    form["sections"][0]["rows"] += [[{"field": f}] for f in start]
    return doc


def errors(doc: dict[str, Any]) -> list[tuple[str, str]]:
    return [(e.path, e.message) for e in validate(doc)]


@pytest.mark.parametrize(
    "pick_from",
    [
        DESIGN,
        {"department": "design"},
        {"role": "lead"},
        REGION,
        [DESIGN],
        [{**DESIGN, **REGION}, {"role": "lead"}, REGION],
    ],
)
def test_one_entry_or_several_are_valid_and_compile_as_written(pick_from: Any) -> None:
    doc = draft(pick_from)
    assert errors(doc) == []
    released = compile(migrate(doc), "t")
    props = next(
        f.schema["properties"]["design_exec"]
        for f in released.forms.values()
        if "design_exec" in f.schema["properties"]
    )
    # what a level or `or_above` left out means is spelled out; the shape stays
    full = [
        {"level": 1, "or_above": True, **e} if "department" in e else e
        for e in picks.entries(pick_from)
    ]
    assert props["x-zm-pick-from"] == (full if isinstance(pick_from, list) else full[0])


@pytest.mark.parametrize(
    ("pick_from", "path", "said"),
    [
        ([DESIGN, {"department": "design", "level": 9}], "[1].level", "has no level 9"),
        ([{"department": "nope"}], "[0].department", "unknown department 'nope'"),
        ({"role": "nope"}, ".role", "role 'nope' is not in org.roles"),
        ([{"region_from": "city"}], "[0].region_from", "is not a select field"),
        ([], "", "at least 1 item"),
        ([{}], "[0].department", "required"),
        ([{"role": "lead", "department": "design"}], "[0].department", "not permitted"),
        ("design", "", "valid dictionary"),
        (7, "", "valid dictionary"),
        ([None], "[0]", "valid dictionary"),
        (["design"], "[0]", "valid dictionary"),
    ],
)
def test_an_entry_nobody_could_match_is_refused_at_its_path(
    pick_from: Any, path: str, said: str
) -> None:
    found = errors(draft(pick_from))
    assert any(p == f"fields.design_exec.pick_from{path}" and said in m for p, m in found), found


def test_a_region_that_is_not_known_yet_is_refused() -> None:
    at = "fields.design_exec.pick_from[0].region_from"
    ((path, said),) = errors(draft([REGION], start=()))
    assert path == at and "'zone' is not filled on form" in said and "or before it" in said
    # asked on the start form beside the person it limits, it is known
    assert errors(draft([REGION], start=("zone", "design_exec"))) == []
    # the start form can't read what only a later step fills
    late = draft([REGION], start=("design_exec",))
    form = next(f for k, f in late["forms"].items() if k != late["flows"][0]["start"]["form"])
    form["sections"][0]["rows"].append([{"field": "zone"}])
    assert at in dict(errors(late))


def test_a_broadcast_knows_only_the_start_forms_region() -> None:
    """Its step opens at any moment, so what another step fills may not be there yet."""
    at = "fields.checker.pick_from[0].region_from"
    said = []
    for start, asked in (((), ("checker",)), (("zone",), ("checker",)), ((), ("zone", "checker"))):
        doc = draft([DESIGN], start=start)
        doc["fields"]["checker"] = {"type": "user", "label": "Checker", "pick_from": [REGION]}
        rows = [[{"field": f}] for f in asked]
        doc["forms"]["recheck"] = {"sections": [{"key": "s", "title": "Check", "rows": rows}]}
        flow = doc["flows"][0]
        flow["broadcasts"] = [
            {
                "key": "recheck",
                "label": "Re-check",
                "stages": [flow["stages"][0]["key"]],
                "step": {
                    "id": "recheck_step",
                    "name": "Re-check",
                    "performer": {"department": "design", "level": 1},
                    "form": "recheck",
                },
            }
        ]
        said.append(errors(doc))
    ((path, message),) = said[0]
    assert path == at and "'zone' is not filled on form 'recheck'" in message
    assert said[1:] == [[], []]


def test_a_region_limit_needs_regions() -> None:
    doc = draft([REGION])
    del doc["org"]["regions"]
    assert "Set regions first" in dict(errors(doc))["fields.design_exec.pick_from[0].region_from"]


def test_a_role_only_a_person_field_uses_is_in_use() -> None:
    assert roles_used(migrate(draft([DESIGN, {"role": "lead"}]))) == {
        "lead": ["field design_exec (who it may pick)"]
    }


def test_matches() -> None:
    none: frozenset[str] = frozenset()

    def fits(entry: Any, *members: str, roles: frozenset[str] = none, **values: Any) -> bool:
        return picks.matches(entry, [m.split(":") for m in members], roles, values)

    assert fits(DESIGN, "design:1") and fits(DESIGN, "design:1:west")
    assert not fits(DESIGN, "design:2") and not fits(DESIGN, "legal:1")
    assert fits({"department": "design"}, "design:2")  # or above, unset
    assert fits({"role": "lead"}, roles=frozenset({"lead"})) and not fits({"role": "lead"})
    assert fits(REGION, "legal:1", "bd:2:west", zone="west")
    assert not fits(REGION, "bd:2:west", zone="east") and not fits(REGION, "bd:2", zone="west")
    # the region is that of the membership the entry names, not of another one they hold
    assert not fits({**DESIGN, **REGION}, "design:1:east", "bd:1:west", zone="west")
    for unknown in ({}, {"zone": None}, {"zone": ""}, {"zone": ["west"]}):
        assert not fits(REGION, "bd:2:west", **unknown) and not fits(REGION, "bd:2", **unknown)
    assert not fits({}, "bd:2")
