"""Issue 644: whom replacing an answer asks why; the rest is in
test_overwrite_reviews_integration.py."""

import copy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest

from zm_api.overwrite_reviews import argued

from .test_ui import matrix_retail

OPENED = datetime(2027, 1, 1, 9, tzinfo=UTC)
ME, OTHER = uuid4(), uuid4()


def view(**more: Any) -> Any:
    """A step open since nine, in a flow with a rule that reads the rent."""
    doc = copy.deepcopy(matrix_retail())
    step = next(t for t in doc["flows"][0]["stages"][1]["tasks"] if "performer" in t)
    step["skip_if"] = {"field": "monthly_rent", "op": "gt", "value": 5}
    return SimpleNamespace(
        task={"created": "2027-01-01T09:00:00.000+0000"},
        me=SimpleNamespace(id=ME),
        hidden=more.pop("hidden", frozenset()),
        case=SimpleNamespace(flow="store_launch"),
        release=SimpleNamespace(workflow=doc),
    )


def row(**more: Any) -> Any:
    at = OPENED + timedelta(minutes=5)
    return SimpleNamespace(
        **{"field": "monthly_rent", "value": 1, "by_user": OTHER, "by_form": "legal_dd",
           "sent_at": at} | more
    )  # fmt: skip


def test_another_persons_answer_a_rule_reads_is_argued() -> None:
    assert argued(view(), [row()], {"monthly_rent": 5}) == [row()]


@pytest.mark.parametrize(
    "changed",
    [
        {"by_user": ME},
        {"by_user": None},  # an import or the case's start
        {"by_form": "integration:gstin"},
        {"by_form": "event:paid"},
        {"sent_at": OPENED - timedelta(minutes=5)},  # before this step opened
        {"sent_at": OPENED + timedelta(seconds=1)},  # the step this one opened after
        {"value": 5},  # the same answer
        {"value": None},
        {"field": "city"},  # no rule reads it
    ],
)
def test_nobody_is_asked_why_otherwise(changed: dict[str, Any]) -> None:
    assert argued(view(), [row(**changed)], {"monthly_rent": 5, "city": "Pune"}) == []


def test_a_field_hidden_from_them_is_never_asked_about() -> None:
    """They would be refused without being told what for, each time."""
    hidden = view(hidden=frozenset({"monthly_rent"}))
    assert argued(hidden, [row()], {"monthly_rent": 5}) == []
