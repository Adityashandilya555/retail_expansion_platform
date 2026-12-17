"""Issue 339: a number or computed field's `unit` (sq ft, months…), display only."""

from typing import Any, get_args

import pytest
from pydantic import ValidationError

from zm_schema import WorkflowV1, validate
from zm_schema.models import Unit


def add(doc: dict[str, Any], **fields: dict[str, Any]) -> dict[str, Any]:
    """`fields` on the `qualify` form, one row each."""
    doc["fields"].update(fields)
    doc["forms"]["qualify"]["sections"][0]["rows"] += [[{"field": k}] for k in fields]
    return doc


def errors(doc: dict[str, Any]) -> dict[str, str]:
    return {e.path: e.message for e in validate(doc)}


def test_the_units_are_the_closed_list() -> None:
    assert get_args(Unit) == (
        "sq_ft",
        "sq_m",
        "acre",
        "ft",
        "m",
        "km",
        "kg",
        "litre",
        "days",
        "months",
        "years",
        "people",
    )


def test_a_number_or_computed_field_takes_a_unit(minimal: dict[str, Any]) -> None:
    doc = add(
        minimal,
        carpet_area={
            "type": "number",
            "label": "Carpet area",
            "unit": "sq_ft",
            "validate": {"min": 200, "max": 5000},
        },
        lease_years={"type": "computed", "label": "Lease", "formula": "1 + 2", "unit": "years"},
    )
    assert validate(doc) == []
    assert WorkflowV1.model_validate(doc).fields["carpet_area"].unit == "sq_ft"


def test_a_field_without_a_unit_has_none(minimal: dict[str, Any]) -> None:
    doc = add(minimal, staff={"type": "number", "label": "Staff"})
    assert WorkflowV1.model_validate(doc).fields["staff"].unit is None


@pytest.mark.parametrize("kind", ["currency", "text", "date", "percent", "select"])
def test_a_unit_on_any_other_type_is_refused_naming_the_field(
    minimal: dict[str, Any], kind: str
) -> None:
    field: dict[str, Any] = {"type": kind, "label": "Odd", "unit": "sq_ft"}
    if kind == "select":
        field["options"] = [{"id": "a", "label": "A"}]
    found = errors(add(minimal, odd_one=field))
    assert found == {
        "fields.odd_one.unit": f"'odd_one' is a {kind} field: only a number or computed field"
        " takes a unit"
    }


def test_a_unit_off_the_list_is_refused(minimal: dict[str, Any]) -> None:
    doc = add(minimal, area={"type": "number", "label": "Area", "unit": "hectare"})
    with pytest.raises(ValidationError):
        WorkflowV1.model_validate(doc)
    assert any(e.path.startswith("fields.area.unit") for e in validate(doc))
