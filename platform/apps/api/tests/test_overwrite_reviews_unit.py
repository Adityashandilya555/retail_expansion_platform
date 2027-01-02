"""Issue 644: whom replacing an answer asks why; the rest is in
test_overwrite_reviews_integration.py."""

import copy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest

from zm_api import approval_requests, overwrite_reviews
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
        release=SimpleNamespace(workflow=doc, sha256=more.pop("sha256", uuid4().hex)),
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


def test_a_releases_rules_are_read_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """It takes tens of milliseconds in which the API serves nobody, and a release never changes."""
    read: list[str] = []
    real = overwrite_reviews.rules_reading

    def reading(model: Any, flow: Any) -> Any:
        read.append(flow.key)
        return real(model, flow)

    monkeypatch.setattr(overwrite_reviews, "rules_reading", reading)
    monkeypatch.setattr(overwrite_reviews, "_READ_MAX", 2)
    for sha in ("a", "a", "b", "a"):
        assert argued(view(sha256=sha), [row()], {"monthly_rent": 5}) == [row()]
    assert len(read) == 2
    argued(view(sha256="c"), [row()], {"monthly_rent": 5})  # the least used goes: "b"
    argued(view(sha256="a"), [row()], {"monthly_rent": 5})
    assert len(read) == 3


def test_a_late_approval_opened_when_it_was_last_asked() -> None:
    """Not when the move wrote the request, nor when one of several approvers decided."""

    def at(minute: int) -> str:
        return f"2027-01-01T09:{minute:02}:00+00:00"

    def log(*entries: tuple[str, int]) -> Any:
        entries_ = [{"status": s, "at": at(m)} for s, m in entries]
        return SimpleNamespace(opened_at=OPENED, log=entries_)

    asked = approval_requests._asked_at
    assert asked(log(("open", 0))) == at(0)
    assert asked(log(("to_choose", 0), ("open", 5))) == at(5)
    assert asked(log(("open", 0), ("open", 7))) == at(0)
    assert asked(log(("open", 0), ("paused", 3), ("open", 9), ("open", 11))) == at(9)
