"""Issue 494: a rule compares with a limit the client's admins may change."""

import copy
from typing import Any

import pytest

from zm_schema import WorkflowV1, validate
from zm_schema.conditions import evaluate, limits_of
from zm_schema.models import FieldCondition

from .test_milestones import DRAFT
from .test_step_triggers import stage, step

ABOVE = {"field": "rent", "op": "gt", "value": {"limit": "cfo_above"}}


def draft(cond: Any = ABOVE, **limit: Any) -> dict[str, Any]:
    doc = copy.deepcopy(DRAFT)
    doc["fields"] |= {
        "rent": {"type": "currency", "label": "Rent", "required": True},
        "rows": {"type": "line_items", "label": "Rows", "required": True},
    }
    rows = [[{"field": "rent"}], [{"field": "rows"}]]
    doc["forms"]["rent"] = {"sections": [{"key": "r", "title": "Rent", "rows": rows}]}
    doc["limits"] = {"cfo_above": {"label": "CFO approves above", "value": 100, **limit}}
    tasks = [step("fill", form="rent"), step("next", skip_if=cond)]
    doc["flows"][0]["stages"] = [stage("a", tasks)]
    return doc


def errors(doc: dict[str, Any]) -> list[str]:
    return [f"{e.path}: {e.message}" for e in validate(doc)]


@pytest.mark.parametrize(
    "cond",
    [ABOVE, {"sum": "rows", "op": "lte", "value": {"limit": "cfo_above"}}, {"not": ABOVE}],
)
def test_a_number_may_be_compared_with_a_limit(cond: Any) -> None:
    assert errors(draft(cond, min=10, max=500, type="currency")) == []


@pytest.mark.parametrize(
    ("doc", "said"),
    [
        (draft({**ABOVE, "value": {"limit": "nope"}}), "unknown limit 'nope': add it first"),
        (draft({**ABOVE, "op": "between"}), "takes no {limit}"),
        (draft({**ABOVE, "field": "site_name", "op": "eq"}), "takes no {limit}"),
        (draft(min=200), "outside its own min and max"),
        (draft(max=50), "outside its own min and max"),
        (draft(min=500, max=5), "min (500) is more than max (5)"),
    ],
)
def test_what_a_limit_cant_be(doc: dict[str, Any], said: str) -> None:
    [error] = errors(doc)
    assert said in error


def test_only_a_rule_on_a_cases_way_reads_a_limit() -> None:
    """A form, or whoever looks at a list, has no case that holds one."""
    doc = draft()
    doc["fields"]["rows"]["visible_if"] = ABOVE
    assert any("a limit is read only on a case's way" in e for e in errors(doc))
    doc = draft()
    doc["flows"][0]["stages"][0]["watch"] = [
        {"key": "w", "when": ABOVE, "then": {"end_stage": True}}
    ]
    assert any("a limit is read only on a case's way" in e for e in errors(doc))


def test_a_rule_reads_the_cases_own_limit_else_the_published_one() -> None:
    wf = WorkflowV1.model_validate(draft())
    rule = wf.flows[0].stages[0].tasks[1].skip_if  # type: ignore[union-attr]
    assert limits_of(rule) == ["cfo_above"]  # type: ignore[arg-type]

    def holds(rent: Any, **held: Any) -> bool:
        return evaluate(rule, {"rent": rent, **held}, {"rent": "currency"})  # type: ignore[arg-type]

    assert holds(101) and not holds(100)
    assert holds(101, zm_limit__cfo_above=100) and not holds(101, zm_limit__cfo_above=200)
    # read on its own, with no document, there is nothing to compare with: it doesn't hold
    alone = FieldCondition.model_validate(ABOVE)
    assert evaluate(alone, {"rent": 101}, {"rent": "currency"}) is False


def test_a_send_back_that_only_a_limit_ends_is_still_checked() -> None:
    """Issue 487: the published value stands for the limit in what is worked out of a draft."""
    doc = draft()
    tasks = doc["flows"][0]["stages"][0]["tasks"]
    tasks[1] = step("next", route=[{"when": ABOVE, "to": "next", "label": "Again"}])
    assert any("is sent back every time" in e for e in errors(doc)), errors(doc)
