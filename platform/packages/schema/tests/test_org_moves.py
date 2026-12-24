"""Issue 332: `org.moves`, where people (and their open tasks) go when a release changes the org.
`from` names the live release's org, which only publish knows; here `to` must be in the draft,
each department or level moves once, and a move must move something."""

import copy
from typing import Any

import pytest

from zm_schema import CURRENT_VERSION, WorkflowV1, migrate, validate
from zm_schema.versioning import upgrade


def two_departments(minimal: dict[str, Any]) -> dict[str, Any]:
    doc = copy.deepcopy(minimal)
    doc["org"]["departments"].append(
        {
            "key": "compliance",
            "name": "Compliance",
            "levels": [{"n": 1, "name": "Analyst"}, {"n": 2, "name": "Head"}],
        }
    )
    return doc


def move(src: dict[str, Any], dst: dict[str, Any]) -> dict[str, Any]:
    return {"from": src, "to": dst}


def test_moves_are_optional_and_kept_by_alias(minimal: dict[str, Any]) -> None:
    assert validate(minimal) == []
    assert WorkflowV1.model_validate(minimal).org.moves == []
    doc = two_departments(minimal)
    doc["org"]["moves"] = [
        move({"department": "legal", "level": 3}, {"department": "compliance", "level": 2}),
        move({"department": "audit"}, {"department": "compliance"}),
    ]
    assert validate(doc) == []
    wf = WorkflowV1.model_validate(doc)
    dumped = wf.model_dump(mode="json", by_alias=True, exclude_unset=True)  # as publish does
    assert dumped["org"]["moves"] == doc["org"]["moves"]


def test_an_older_document_upgrades_with_no_moves(minimal: dict[str, Any]) -> None:
    assert CURRENT_VERSION == 8
    v4 = {**copy.deepcopy(minimal), "schema_version": 4}
    before = copy.deepcopy(v4)
    up = upgrade(dict(v4))
    assert v4 == before  # the stored document is never changed
    assert up["schema_version"] == 8 and up["org"]["moves"] == []
    assert migrate(v4).org.moves == []
    # a v4 draft the agent already gave moves keeps them
    v4["org"]["moves"] = [move({"department": "audit"}, {"department": "bd"})]
    assert upgrade(dict(v4))["org"]["moves"] == v4["org"]["moves"]


@pytest.mark.parametrize(
    ("moves", "path", "message"),
    [
        (
            [move({"department": "legal"}, {"department": "ops"})],
            "org.moves[0].to.department",
            "unknown department 'ops'",
        ),
        (
            [move({"department": "legal", "level": 1}, {"department": "compliance", "level": 3})],
            "org.moves[0].to.level",
            "department 'compliance' has no level 3",
        ),
        (
            [move({"department": "legal", "level": 1}, {"department": "compliance"})],
            "org.moves[0]",
            "give a level on both sides of a move, or on neither",
        ),
        (
            [move({"department": "legal"}, {"department": "compliance", "level": 1})],
            "org.moves[0]",
            "give a level on both sides of a move, or on neither",
        ),
        (
            [
                move(
                    {"department": "compliance", "level": 2},
                    {"department": "compliance", "level": 2},
                )
            ],  # noqa: E501
            "org.moves[0]",
            "nothing moves: 'compliance' stays where it is",
        ),
        (
            [move({"department": "bd"}, {"department": "bd"})],
            "org.moves[0]",
            "nothing moves",
        ),
        (
            [
                move({"department": "legal", "level": 1}, {"department": "compliance", "level": 1}),
                move({"department": "legal", "level": 1}, {"department": "compliance", "level": 2}),
            ],
            "org.moves[1].from",
            "legal L1 already moves",
        ),
        (
            [
                move({"department": "legal"}, {"department": "compliance"}),
                move({"department": "legal", "level": 2}, {"department": "bd", "level": 1}),
            ],
            "org.moves[1].from",
            "legal L2 already moves",
        ),
        (
            [
                move({"department": "legal", "level": 2}, {"department": "bd", "level": 1}),
                move({"department": "legal"}, {"department": "compliance"}),
            ],
            "org.moves[1].from",
            "legal already moves",
        ),
    ],
)
def test_each_bad_move_is_reported_at_its_path(
    minimal: dict[str, Any], moves: list[dict[str, Any]], path: str, message: str
) -> None:
    doc = two_departments(minimal)
    doc["org"]["moves"] = moves
    errors = validate(doc)
    assert [e.path for e in errors] == [path], errors
    assert message in errors[0].message


def test_a_renumber_inside_one_department_and_a_swap_are_valid(minimal: dict[str, Any]) -> None:
    doc = two_departments(minimal)
    doc["org"]["moves"] = [
        move({"department": "compliance", "level": 1}, {"department": "compliance", "level": 2}),
        move({"department": "compliance", "level": 2}, {"department": "compliance", "level": 1}),
    ]
    assert validate(doc) == []


def test_a_move_names_no_unknown_key(minimal: dict[str, Any]) -> None:
    doc = two_departments(minimal)
    doc["org"]["moves"] = [{"from": {"department": "legal"}, "to": {"department": "bd"}, "x": 1}]
    assert [e.path for e in validate(doc)] == ["org.moves[0].x"]
