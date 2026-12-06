"""Form and document rules (#221): what the validator refuses, and the date bounds."""

import copy
import json
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from zm_schema import validate
from zm_schema.forms import _bound, pattern_problem

WF = json.loads(
    (Path(__file__).parents[2] / "compiler" / "tests" / "fixtures" / "form_rules.json").read_text()
)


def errors(change: Any) -> list[str]:
    doc = copy.deepcopy(WF)
    change(doc)
    return [f"{e.path}: {e.message}" for e in validate(doc)]


def test_the_fixture_is_valid() -> None:
    assert errors(lambda d: None) == []


@pytest.mark.parametrize(
    ("change", "error"),
    [
        (
            lambda d: d["fields"]["gstin"]["validate"].update(min=1),
            "fields.gstin.validate.min: a text field takes no min",
        ),
        (
            lambda d: d["fields"]["turnover"]["validate"].update(min=5, max=1),
            "fields.turnover.validate.min: min is more than max",
        ),
        (
            lambda d: d["fields"]["gstin"]["validate"].update(pattern="(a+)+"),
            "fields.gstin.validate.pattern: not RE2-safe: no repeat of a group that repeats",
        ),
        (
            lambda d: d["fields"]["gstin"]["validate"].update(pattern="(?=a)b"),
            "fields.gstin.validate.pattern: not RE2-safe",
        ),
        (
            lambda d: d["fields"]["gstin"]["validate"].update(pattern="[a-"),
            "fields.gstin.validate.pattern: not a valid pattern",
        ),
        (
            lambda d: d["fields"]["turnover"]["validate"].update(message="Bad"),
            "fields.turnover.validate.message",
        ),
        (
            lambda d: d["fields"]["site_photos"]["document"].update(min_files=4),
            "fields.site_photos.document.min_files: min_files is more than max_files",
        ),
        (
            lambda d: d["fields"]["gstin"].update(pick_from={"department": "bd"}),
            "fields.gstin.pick_from: only a user field has pick_from",
        ),
        (
            lambda d: d["fields"]["gstin"].update(visible_if={"field": "gstin", "op": "is_set"}),
            "fields.gstin.visible_if: 'gstin' is not on form 'start' (or is the field)",
        ),
        (
            lambda d: d["fields"]["gstin"].update(
                required_if={"outcome": {"task": "legal_review", "is": "approve"}}
            ),
            "fields.gstin.required_if: a form rule reads only fields",
        ),
        (
            lambda d: d["forms"]["start"]["sections"][1].update(
                visible_if={"field": "udyam_no", "op": "is_set"}
            ),
            "visible_if: 'udyam_no' is not on form 'start' outside it",
        ),
        (
            lambda d: d["fields"]["starts_on"]["validate"].update(min_date={"field": "gstin"}),
            "fields.starts_on.validate.min_date.field: 'gstin' is not another date field",
        ),
    ],
)
def test_the_validator_refuses(change: Any, error: str) -> None:
    found = errors(change)
    assert any(error in e for e in found), found


def test_a_pattern_python_and_the_browser_both_read() -> None:
    assert pattern_problem("[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z[0-9A-Z]") is None
    assert pattern_problem("(?:ab)+c") is None
    assert pattern_problem(r"(a)\1") is not None  # a back-reference
    assert pattern_problem("x" * 201) is not None


@pytest.mark.parametrize(
    ("bound", "day"),
    [
        ("today", "2026-01-31"),
        ("P30D", "2026-03-02"),
        ("-P1W", "2026-01-24"),
        ("P1M", "2026-02-28"),  # 31 Jan + a month: the end of February
        ("-P1Y", "2025-01-31"),
        ({"field": "signed_on"}, "2026-01-05"),
        ({"field": "nothing"}, None),
    ],
)
def test_date_bounds(bound: Any, day: str | None) -> None:
    assert _bound(bound, {"signed_on": "2026-01-05"}, date(2026, 1, 31)) == day
