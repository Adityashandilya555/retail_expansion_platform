"""A case's priority (issue 558): what a flow may set, and which row of a table a case matches."""

import copy
from typing import Any

import pytest

from zm_schema import WorkflowV1, validate
from zm_schema.models import RuleCell, RuleRow, RuleTable
from zm_schema.rules import CELL_OPS, look_up
from zm_schema.semantics import priority_warnings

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


@pytest.mark.parametrize("person", ["initiator", "manager"])
def test_the_table_cant_test_a_person(doc: dict[str, Any], person: str) -> None:
    """Rule tables may (issue 498); a priority looked up with one would fail every list."""
    doc["fields"]["manager"] = {"type": "user", "label": "Manager"}
    doc["forms"]["codes"]["sections"][0]["rows"].append([{"field": "manager"}])
    doc["rules"]["urgency"]["inputs"][0] = person
    message = f"'urgency' reads who '{person}' is: a priority can't follow a person"
    assert ("flows[0].priority.table.rule", message) in errors(doc)


def test_who_may_set_it_exists(doc: dict[str, Any]) -> None:
    doc["flows"][0]["priority"]["set_by"] = [{"role": "cfo"}, {"department": "bd", "level": 9}]
    assert [p for p, _ in errors(doc)] == [
        "flows[0].priority.set_by[0]",
        "flows[0].priority.set_by[1].level",
    ]


def test_a_table_that_takes_every_row_gives_no_priority(doc: dict[str, Any]) -> None:
    """Issue 557: its rows together fill a field, and none of them is the case's."""
    doc["rules"]["urgency"] |= {"hit": "collect", "into": "city"}
    message = "'urgency' takes every row that matches: a priority needs one that takes one"
    assert ("flows[0].priority.table.rule", message) in errors(doc)


def test_a_field_named_as_the_priority_column_is_a_warning(doc: dict[str, Any]) -> None:
    """A list's `case_priority` column shows the flow's field: advice, the draft stays valid."""

    def warned() -> list[str]:
        assert errors(doc) == []
        return [e.path for e in priority_warnings(WorkflowV1.model_validate(doc))]

    assert warned() == []
    doc["fields"]["case_priority"] = {"type": "text", "label": "Landlord's priority"}
    assert warned() == []  # no step of the flow fills it
    doc["forms"]["codes"]["sections"][0]["rows"].append([{"field": "case_priority"}])
    assert warned() == ["flows[0].priority"]
    doc["flows"][0]["priority"] = None
    assert warned() == []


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


def matches(op: str, value: Any, held: Any, ftype: str) -> bool:
    """Whether one cell matches; built unchecked, as issue 498's ops may not be in the model yet."""
    cell = RuleCell.model_construct(op=op, value=value)
    row = RuleRow.model_construct(when=[cell], then={"level": "high"})
    table = RuleTable.model_construct(inputs=["f"], rows=[row])
    return look_up(table, {"f": held}, {"f": ftype}) is not None


@pytest.mark.parametrize(
    ("op", "value", "days"),
    [
        ("before", "2026-05-10", [9]),
        ("on_or_before", "2026-05-10", [9, 10]),
        ("after", "2026-05-10", [11]),
        ("on_or_after", "2026-05-10", [10, 11]),
        ("between", ["2026-05-10", "2026-05-11"], [10, 11]),
    ],
)
def test_a_date_matches_as_in_the_engine(op: str, value: Any, days: list[int]) -> None:
    """The date cells of issue 498, both ends of `between` included."""
    assert [d for d in (9, 10, 11) if matches(op, value, f"2026-05-{d:02}", "date")] == days


@pytest.mark.parametrize("blank", [None, ""])
def test_an_empty_field_meets_only_any(blank: Any) -> None:
    """`ne` and `not_in` included, as the compiled table's `not(null, …)` has it: what an empty
    value means elsewhere (issue 492) changes no table's cell."""
    ops = {**CELL_OPS, "date": ("any", "before", "after", "on_or_before", "on_or_after", "between")}
    for ftype, op in [(t, o) for t, found in ops.items() if t != "user" for o in found]:
        one: Any = "2026-05-10" if ftype == "date" else "a"
        if ftype in ("number", "currency", "percent", "rating"):
            one = 5
        value = [one, one] if op in ("between", "in", "not_in") else one
        assert matches(op, value, blank, ftype) is (op == "any"), (ftype, op)
