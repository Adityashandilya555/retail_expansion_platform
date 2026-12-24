"""A case's priority (issue 558): what a flow may set, and which row of a table a case matches."""

import copy
from typing import Any

import pytest

from zm_schema import WorkflowV1, validate
from zm_schema.models import RuleTable
from zm_schema.rules import look_up

from .test_uniques import DRAFT

RULES: dict[str, Any] = {
    "urgency": {
        "name": "Urgency",
        "inputs": ["city", "rent"],
        "outputs": [{"key": "level", "type": "text"}],
        "rows": [
            {"when": [{"op": "eq", "value": "Mumbai"}, {"op": "gt", "value": 500000}],
             "then": {"level": "urgent"}},
            {"when": [{"op": "any"}, {"op": "lt", "value": 50000}], "then": {"level": "low"}},
        ],
    }
}  # fmt: skip
PRIORITY: dict[str, Any] = {
    "table": {"rule": "urgency", "output": "level"},
    "set_by": [{"department": "bd", "level": 2}, {"initiator": True}],
}


@pytest.fixture
def doc() -> dict[str, Any]:
    d = copy.deepcopy(DRAFT)
    d["fields"]["rent"] = {"type": "currency", "label": "Rent"}
    d["forms"]["codes"]["sections"][0]["rows"].append([{"field": "rent"}])
    d["rules"] = copy.deepcopy(RULES)
    d["flows"][0]["priority"] = copy.deepcopy(PRIORITY)
    return d


def errors(d: dict[str, Any]) -> list[tuple[str, str]]:
    return [(e.path, e.message) for e in validate(d)]


def test_a_flow_takes_a_level_a_table_and_who_may_set_it(doc: dict[str, Any]) -> None:
    assert errors(doc) == []
    found = WorkflowV1.model_validate(doc).flows[0].priority
    assert found is not None and found.level == "normal"  # when no row matches
    doc["flows"][0]["priority"] = {"level": "high"}
    assert errors(doc) == []


def test_the_table_gives_a_level_in_every_row(doc: dict[str, Any]) -> None:
    at = "flows[0].priority.table"
    doc["rules"]["urgency"]["rows"][1]["then"]["level"] = "whenever"
    assert errors(doc) == [
        (
            f"{at}.output",
            "row 2 of 'urgency' gives 'whenever': use low, normal, high or urgent",
        )
    ]
    doc["flows"][0]["priority"]["table"] = {"rule": "urgency", "output": "nope"}
    assert errors(doc) == [(f"{at}.output", "'nope' is not an output of rule table 'urgency'")]
    doc["flows"][0]["priority"]["table"] = {"rule": "nope", "output": "level"}
    assert errors(doc) == [(f"{at}.rule", "unknown rule table 'nope'")]


def test_the_table_reads_what_a_case_of_the_flow_has(doc: dict[str, Any]) -> None:
    """A field no step of the flow fills would leave every case without a match, unseen."""
    doc["rules"]["urgency"]["inputs"][0] = "unused"
    assert errors(doc) == [
        (
            "flows[0].priority.table.rule",
            "'urgency' reads 'unused', which no step of 'launch' fills",
        )
    ]


def test_who_may_set_it_exists(doc: dict[str, Any]) -> None:
    doc["flows"][0]["priority"]["set_by"] = [{"role": "cfo"}, {"department": "bd", "level": 9}]
    assert [p for p, _ in errors(doc)] == [
        "flows[0].priority.set_by[0]",
        "flows[0].priority.set_by[1].level",
    ]


@pytest.mark.parametrize(
    ("values", "level"),
    [
        ({"city": "Mumbai", "rent": 500001}, "urgent"),
        ({"city": "Mumbai", "rent": 500000}, None),  # over 5 lakh, not 5 lakh
        ({"city": "Pune", "rent": 900000}, None),
        ({"city": "Pune", "rent": 100}, "low"),
        ({"rent": 100}, "low"),  # `any` takes a blank too
        ({"city": "Mumbai"}, None),  # nobody filled the rent yet: no test of it holds
        ({}, None),
    ],
)
def test_a_case_matches_the_first_row_its_values_meet(
    values: dict[str, Any], level: str | None
) -> None:
    table = RuleTable.model_validate(RULES["urgency"])
    row = look_up(table, values, {"city": "text", "rent": "currency"})
    assert (row or {}).get("level") == level
