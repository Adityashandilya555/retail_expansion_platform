"""#53: the computed-field formula, on the cases @zm/forms' evaluator is held to as well."""

import json
from pathlib import Path

import pytest

from zm_schema import formula

CASES = json.loads((Path(__file__).parent / "fixtures" / "formula_cases.json").read_text())


@pytest.mark.parametrize(
    "case", CASES["cases"], ids=[c["formula"] or "(empty)" for c in CASES["cases"]]
)
def test_shared_cases(case: dict) -> None:
    if "error" in case:
        with pytest.raises(formula.FormulaError) as e:
            formula.compute(case["formula"], CASES["values"])
        assert str(e.value).startswith(case["error"]), str(e.value)
    else:
        assert formula.compute(case["formula"], CASES["values"]) == case["value"]


def test_references() -> None:
    node = formula.parse("sum(capex) * (1 + gst_rate / 100) - rent")
    assert formula.references(node) == ({"gst_rate", "rent"}, {"capex"})
