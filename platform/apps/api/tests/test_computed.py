"""#53: computed fields are computed by the API from the form's values, whatever was sent."""

from zm_api import tasks

FORM = {
    "schema": {
        "properties": {
            "items": {"type": "array", "x-zm-type": "line_items"},
            "rate": {"type": "number", "x-zm-type": "number"},
            "total": {
                "type": "number",
                "x-zm-type": "computed",
                "x-zm-formula": "sum(items) * rate",
            },
            "doubled": {"type": "number", "x-zm-type": "computed", "x-zm-formula": "total * 2"},
            "free": {"type": "number", "x-zm-type": "computed"},
        }
    }
}


def test_computed_values_replace_what_was_sent_and_chain() -> None:
    sent = {
        "items": [{"label": "A", "amount": 10}, {"label": "B", "amount": 5}],
        "rate": 2,
        "total": 999,
        "doubled": -1,
    }
    assert tasks.with_computed(FORM, sent) == {
        "items": sent["items"],
        "rate": 2,
        "total": 30.0,
        "doubled": 60.0,
    }


def test_a_value_that_cant_be_computed_is_null_so_no_older_one_stays_latest() -> None:
    """#53 review: a blank input stores null, not nothing, so a rework that blanks it doesn't
    leave the last value standing as the latest."""
    assert tasks.with_computed(FORM, {"items": [], "total": 5}) == {
        "items": [],
        "total": None,
        "doubled": None,
    }
    # a computed field without a formula (before #53) has no value: one sent isn't taken
    assert "free" not in tasks.with_computed(FORM, {"free": 3})


def test_an_absent_line_items_list_is_unknown_not_zero() -> None:
    """#53 review: `with_computed(F, {"rate": 2})` stored `total: 0.0`. Only an explicit `[]`
    sums to 0."""
    found = tasks.with_computed(FORM, {"rate": 2})
    assert found["total"] is None
    assert tasks.with_computed(FORM, {"items": [], "rate": 2})["total"] == 0.0


def test_a_computed_field_reading_a_field_hidden_from_the_sender_keeps_its_stored_value() -> None:
    """#53 review: L1 can't send `items` (hidden from them), so their submit leaves `total` and
    `doubled` (which reads it) alone instead of overwriting the real values."""
    shown = {"rate", "total", "doubled"}
    assert tasks.with_computed(FORM, {"rate": 2, "total": 7}, shown) == {"rate": 2}
    # with `items` on their form, it is theirs
    assert tasks.with_computed(FORM, {"rate": 2, "items": []}, shown | {"items"})["doubled"] == 0.0


def test_an_int_too_big_for_a_float_or_an_infinite_result_is_no_value_not_a_crash() -> None:
    """#53 review: a number field sent as 10**400 (JSON allows it) or a product past 1e308
    must store no number, never raise (OverflowError) or store Infinity."""
    big = {"items": [{"label": "A", "amount": 10**400}], "rate": 2}
    assert tasks.with_computed(FORM, big)["total"] is None
    huge = {"items": [{"label": "A", "amount": 1e308}], "rate": 10}
    assert tasks.with_computed(FORM, huge)["total"] is None


def test_values_sent_for_computed_fields_never_reach_validation() -> None:
    assert tasks.without_computed(FORM, {"rate": 1, "total": 5, "free": 2}) == {"rate": 1}
