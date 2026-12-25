"""Form and document rules (#221): what the validator refuses, and the date bounds."""

import copy
import json
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from zm_schema import WorkflowV1, validate
from zm_schema.forms import _bound, limits_from, misfits, pattern_problem, submission_errors
from zm_schema.semantics import limit_warnings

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


@pytest.mark.parametrize(
    ("field", "bound", "ref", "why"),
    [
        ("turnover", "min", "gstin", "'gstin' is not another number field"),
        ("turnover", "max", "turnover", "'turnover' is not another number field"),
        ("turnover", "max", "nope", "'nope' is not another number field"),
        ("starts_on", "max_date", "turnover", "'turnover' is not another date field"),
    ],
)
def test_a_limit_names_another_field_of_its_kind(
    field: str, bound: str, ref: str, why: str
) -> None:
    found = errors(lambda d: d["fields"][field].update(validate={bound: {"field": ref}}))
    assert f"fields.{field}.validate.{bound}.field: {why}" in found


def test_limits_no_value_fits_are_warned_of_only_when_that_is_certain() -> None:
    """0advia on #622: the check of `min` against `max` compared two plain numbers only."""

    def said(least: Any, most: Any, **checks: Any) -> list[str]:
        doc = json.loads(json.dumps(WF))
        for key, own in (("least", least), ("most", most)):
            doc["fields"][key] = {"type": "number", "label": key, "validate": own}
        doc["fields"]["turnover"]["validate"] = checks
        wf = WorkflowV1.model_validate(doc, context={"structural_only": True})
        return [str(w) for w in limit_warnings(wf)]

    least, most = {"field": "least"}, {"field": "most"}
    [w] = said({"min": 200}, None, min=least, max=100)
    assert w.startswith("fields.turnover.validate.min") and "at least 200" in w
    assert len(said(None, {"max": 100}, min=200, max=most)) == 1
    assert len(said({"min": 200}, {"max": 100}, min=least, max=most)) == 1
    # may still leave one: an ordinary set-up, said nothing of
    assert said(None, None, min=least, max=100) == []
    assert said({"max": 500}, {"min": 1}, min=least, max=most) == []
    assert said({"min": 100}, None, min=least, max=100) == []
    assert said({"min": 200}, None, min=least) == []


def test_a_limit_from_an_earlier_step(minimal: dict[str, Any]) -> None:
    """Issue 480: a completion before the confirmed start is refused, as is more than the budget,
    or than what this form works out itself."""
    fields = {
        "ends": {"type": "string", "x-zm-type": "date"},
        "cost": {"type": "number", "x-zm-type": "currency"},
    }
    limits = ({"min_date": {"field": "starts"}}, {"min": 5, "max": {"field": "budget"}})
    for f, limit in zip(fields.values(), limits, strict=True):
        f["x-zm-validate"] = limit
    schema = {"type": "object", "properties": fields}
    assert limits_from(limits[1]) == {"max": "budget"}

    def refused(values: dict[str, Any], **given: Any) -> list[str]:
        return [e["message"] for e in submission_errors(schema, values, given=given)]

    assert refused({"ends": "2026-01-05"}, starts="2026-01-10") == ["On or after 2026-01-10"]
    assert refused({"ends": "2026-01-10"}, starts="2026-01-10") == []
    assert refused({"cost": 101}, budget=100.0) == ["At most 100"]
    assert refused({"cost": 100}, budget=100) == []
    assert refused({"ends": "2026-01-05", "cost": 101}, budget=None) == []  # nothing to compare
    # what is on this form now counts, not what the case had
    assert refused({"cost": 90, "budget": 80}, budget=100) == ["At most 80"]


def _with_reviewer(d: dict[str, Any], **rule: Any) -> None:
    """The legal review assigned from a `reviewer` user field on the start form's MSME section."""
    d["fields"]["reviewer"] = {"type": "user", "label": "Reviewer", **rule}
    d["forms"]["start"]["sections"][1]["rows"].append([{"field": "reviewer"}])
    d["flows"][0]["stages"][1]["tasks"][0]["performer"] = {"from_field": "reviewer"}


def test_a_field_that_assigns_a_step_is_never_hidden() -> None:
    """Hidden, it could never be filled, and the API would refuse every submit for it."""
    rule = {"field": "msme_registered", "op": "is_true"}
    found = errors(lambda d: _with_reviewer(d, visible_if=rule))
    assert any(
        e.startswith("fields.reviewer.visible_if: 'reviewer' assigns a step") for e in found
    ), found
    found = errors(lambda d: _with_reviewer(d))  # the MSME section itself has a visible_if
    assert any(
        e.startswith("forms.start.sections[1].visible_if: 'reviewer' assigns a step") for e in found
    ), found


def test_a_people_field_that_assigns_a_step_is_never_hidden() -> None:
    """#221 with #250: `people_from_field` assigns a step as `from_field` does."""

    def people(d: dict[str, Any]) -> None:
        rule = {"field": "msme_registered", "op": "is_true"}
        _with_reviewer(d, multiple=True, visible_if=rule)
        d["flows"][0]["stages"][1]["tasks"][0]["performer"] = {"people_from_field": "reviewer"}

    found = errors(people)
    assert any(
        e.startswith("fields.reviewer.visible_if: 'reviewer' assigns a step") for e in found
    ), found


def test_a_pattern_python_and_the_browser_both_read() -> None:
    assert pattern_problem("[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z[0-9A-Z]") is None
    assert pattern_problem("(?:ab)+c") is None
    assert pattern_problem(r"(a)\1") is not None  # a back-reference
    assert pattern_problem("x" * 201) is not None


@pytest.mark.parametrize(
    "pattern",
    [
        "((a+))+b",  # the repeat one group down
        "(?:a|a)*b",  # alternatives that overlap
        "(a|aa)*b",
        "(a?){30}a{30}",  # an optional inside a counted repeat
        "(?:[A-Z]{2,3}){3}",
    ],
)
def test_a_pattern_that_can_backtrack_without_end_is_refused(pattern: str) -> None:
    assert (pattern_problem(pattern) or "").startswith("not RE2-safe: no repeat of a group")


@pytest.mark.parametrize(
    "pattern",
    [
        r"\(?\d{3}\)?[- ]?\d{4}",  # an optional literal paren is not a (?...) group
        "[(?]x",
        "(?:-|/)?[0-9]+",  # alternatives, but never repeated
        "(?:[A-Z]{2}){3}",  # fixed counts
        r"[A-Z]{4}0[A-Z0-9]{6}",  # an IFSC
    ],
)
def test_a_safe_pattern_passes(pattern: str) -> None:
    assert pattern_problem(pattern) is None


def test_a_pattern_reads_digits_and_letters_as_the_browser_does() -> None:
    schema = {
        "type": "object",
        "properties": {"pin": {"type": "string", "x-zm-validate": {"pattern": r"\d{6}"}}},
    }
    assert submission_errors(schema, {"pin": "560001"}) == []
    assert submission_errors(schema, {"pin": "\u0967\u0968\u0969\u096a\u096b\u096c"}) == [
        {"path": "/pin", "message": "Not in the expected format"}
    ]


def test_today_on_the_server_is_any_date_it_is_somewhere_now() -> None:
    """The API can't know the sender's time zone: at 20:00 UTC it is already the 11th in
    India (and anywhere east of UTC+4), and still the 10th in London."""
    schema = {
        "type": "object",
        "properties": {
            "due": {"type": "string", "x-zm-validate": {"min_date": "today", "max_date": "today"}}
        },
    }
    late = datetime(2026, 3, 10, 20, 0, tzinfo=UTC)
    with patch("zm_schema.forms.datetime", wraps=datetime) as clock:
        clock.now.return_value = late
        for day in ("2026-03-10", "2026-03-11"):
            assert submission_errors(schema, {"due": day}) == [], day
        assert submission_errors(schema, {"due": "2026-03-09"}) == [
            {"path": "/due", "message": "On or after 2026-03-10"}
        ]
        assert submission_errors(schema, {"due": "2026-03-12"}) == [
            {"path": "/due", "message": "On or before 2026-03-11"}
        ]
    # a given `today` is the one date
    assert submission_errors(schema, {"due": "2026-03-11"}, date(2026, 3, 10)) == [
        {"path": "/due", "message": "On or before 2026-03-10"}
    ]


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


def test_misfits_are_the_values_a_field_no_longer_takes() -> None:
    """Issue 474: each alone, so nothing is said of what is missing."""
    schema = {
        "properties": {"n": {"type": "number"}, "o": {"enum": ["a"]}, "t": {"type": "string"}},
        "required": ["n", "o", "t"],
    }
    assert misfits(schema, {"n": "5", "o": "b"}) == {"n", "o"}
    assert misfits(schema, {"n": 5}) == set()
