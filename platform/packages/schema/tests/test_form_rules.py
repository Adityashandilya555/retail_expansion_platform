"""Form and document rules (#221): what the validator refuses, and the date bounds."""

import copy
import json
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from zm_schema import WorkflowV1, validate
from zm_schema.forms import (
    _bound,
    hidden_fields,
    limits_from,
    misfits,
    pattern_problem,
    submission_errors,
)
from zm_schema.semantics import limit_warnings, must_be_warnings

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


YES = {"validate": {"must_be": ["yes"]}, "required": True}
TABLE = {"type": "line_items", "label": "Budget"}


@pytest.mark.parametrize(
    ("field", "error"),
    [
        (YES | {"validate": {"must_be": ["maybe"]}}, "must_be[0]: 'maybe' is not one of its"),
        (YES | {"required": False}, "must_be: make the field `required` (or give it a"),
        (YES | {"validate": {"message": "No"}}, "message: a message is for a pattern or a must_be"),
        (YES | {"validate": {"min_rows": 2}}, "min_rows: a yes_no field takes no min_rows"),
        (YES | {"type": "text"}, "must_be: a text field takes no must_be"),
        (
            YES | {"type": "select", "options_from": {"list": "cities", "label": "name"}},
            "must_be: its options come from a list, which can change",
        ),
        (
            TABLE | {"validate": {"columns": {"amount": {"min_length": 1}}}},
            "columns.amount.min_length: a number field takes no min_length",
        ),
        (
            TABLE | {"validate": {"columns": {"amount": {"min": 5, "max": 1}}}},
            "columns.amount.min: min is more than max",
        ),
        (
            TABLE | {"validate": {"columns": {"label": {"pattern": "(a+)+"}}}},
            "columns.label.pattern: not RE2-safe",
        ),
        (TABLE | {"validate": {"columns": {"vendor": {"min": 1}}}}, "vendor"),
        (
            TABLE | {"validate": {"columns": {"amount": {"max": {"field": "turnover"}}}}},
            "columns.amount.max: a column's limit is a plain value",
        ),
    ],
)
def test_the_validator_refuses_a_check_that_cant_hold(field: dict[str, Any], error: str) -> None:
    """Issue 479: accepted answers, and a table's rows."""
    found = errors(lambda d: d["fields"]["msme_registered"].update(field))
    assert any(error in e for e in found), found


@pytest.mark.parametrize("when", [{}, {"required_if": {"field": "gstin", "op": "is_set"}}])
def test_a_field_takes_only_certain_answers_once_it_is_required(when: dict[str, Any]) -> None:
    field = YES | ({"required": False} | when if when else {})
    assert errors(lambda d: d["fields"]["msme_registered"].update(field)) == []


def _held(
    *buttons: tuple[str, str | None],
    field: dict[str, Any] | None = None,
    section: dict[str, Any] | None = None,
) -> list[str]:
    """The advice on a step whose form asks for `kyc` (Yes only, unless `field` changes it) and
    whose buttons, (label, where to), are `buttons`."""
    doc = copy.deepcopy(WF)
    doc["fields"]["kyc"] = {"type": "yes_no", "label": "KYC complete", **YES, **(field or {})}
    form = {"key": "k", "title": "K", "rows": [[{"field": "kyc"}]], **(section or {})}
    other = {"key": "o", "title": "O", "rows": [[{"field": "gstin"}]]}
    doc["forms"]["check"] = {"sections": [form, other]}
    stage = doc["flows"][0]["stages"][0]
    who = stage["tasks"][0]["performer"]
    outcomes = [
        {"id": label.lower(), "label": label, **({"to": to} if to else {})} for label, to in buttons
    ]
    stage["tasks"] = [
        {"id": "first", "name": "First", "performer": who},
        {"id": "check", "name": "C", "performer": who, "form": "check", "outcomes": outcomes},
        {"id": "last", "name": "Last", "performer": who},
    ]
    doc["flows"][0]["broadcasts"] = []
    wf = WorkflowV1.model_validate(doc)
    return [f"{w.path}: {w.message}" for w in must_be_warnings(wf)]


GO, NO = ("Approve", None), ("Reject", "@close")


def test_an_answer_the_form_must_have_that_also_blocks_reject_is_warned() -> None:
    """0advia on #611: whoever answers No to `KYC complete` can't press Reject either."""
    [warning] = _held(GO, NO)
    assert warning.startswith("flows[0].stages[0].tasks[1].outcomes[1]: step 'check': its form")
    assert "'KYC complete', so whoever answers otherwise can't press 'Reject' either" in warning
    assert len(_held(GO, ("Redo", "first"), NO)) == 2  # sent back, and closed
    assert len(_held(GO, ("Again", "check"))) == 1
    assert len(_held(GO, ("Reject", "@reject"))) == 1
    assert len(_held(GO, NO, section={"visible_to": ["bd"]})) == 1  # who does the step sees it
    three = [{"id": x, "label": x} for x in ("a", "b", "c")]
    for kind, must in (("select", ["a"]), ("multi_select", ["a"]), ("multi_select", ["a", "b"])):
        field = {"type": kind, "options": three, "validate": {"must_be": must}}
        assert len(_held(GO, NO, field=field)) == 1, (kind, must)


@pytest.mark.parametrize(
    ("buttons", "change"),
    [
        ([], {}),
        ([GO, ("Skip", "last")], {}),  # both go on
        ([("Withdraw", "@close"), ("Reject", "@reject")], {}),
        ([("Withdraw", "@close"), NO], {}),  # none does: the owner means it
        ([GO, NO], {"field": {"validate": {"must_be": ["no", "yes"]}}}),  # any answer will do
        ([GO, NO], {"field": {"validate": None}}),
        # not always asked for, so there may be a way to press Reject
        ([GO, NO], {"field": {"visible_if": {"field": "gstin", "op": "is_set"}}}),
        ([GO, NO], {"field": {"required": False, "required_if": {"field": "gstin", "op": "is_set"}}}),  # noqa: E501
        ([GO, NO], {"section": {"visible_if": {"field": "gstin", "op": "is_set"}}}),
    ],
)  # fmt: skip
def test_a_step_whose_reject_isnt_blocked_for_sure_has_no_warning(
    buttons: list[Any], change: dict[str, Any]
) -> None:
    assert _held(*buttons, **change) == []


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


def test_a_form_rule_reads_today_in_the_clients_timezone() -> None:
    """Issue 497: validate.test.ts asserts the same moments. An answer read again later is read as
    of when it was sent (`now`)."""
    soon = {"field": "expiry", "op": "before", "value": "P30D"}
    schema = {
        "type": "object",
        "properties": {
            "expiry": {"type": "string", "x-zm-type": "date"},
            "renewal": {
                "type": "string",
                "x-zm-type": "text",
                "x-zm-visible-if": soon,
                "x-zm-timezone": "Asia/Kolkata",
            },
            "note": {"type": "string", "x-zm-type": "text"},
        },
        "x-zm-layout": [
            {
                "key": "n",
                "title": "N",
                "rows": [[{"field": "note"}]],
                "visible_if": {**soon, "value": "today"},
                "timezone": "America/New_York",
            }
        ],
    }

    def hidden(expiry: str, now: str) -> set[str]:
        return hidden_fields(schema, {"expiry": expiry}, datetime.fromisoformat(now))

    assert hidden("2026-12-31", "2026-12-01T18:29:59Z") == {"note", "renewal"}
    assert hidden("2026-12-31", "2026-12-01T18:30:00Z") == {"note"}
    assert "note" in hidden("2026-12-01", "2026-12-02T04:59:59Z")
    assert "note" not in hidden("2026-12-01", "2026-12-02T05:00:00Z")
    assert hidden_fields(schema, {"expiry": "2000-01-01"}) == set()  # now: long past
