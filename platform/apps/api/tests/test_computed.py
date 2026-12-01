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


def test_a_value_that_cant_be_computed_yet_is_left_out() -> None:
    assert tasks.with_computed(FORM, {"items": [], "total": 5}) == {"items": []}
    # a computed field without a formula (before #53) has no value: one sent isn't taken
    assert tasks.with_computed(FORM, {"free": 3}) == {}


def test_an_int_too_big_for_a_float_or_an_infinite_result_is_no_value_not_a_crash() -> None:
    """#53 review: a number field sent as 10**400 (JSON allows it) or a product past 1e308
    must leave the computed field out, never raise (OverflowError) or store Infinity."""
    assert tasks.with_computed(FORM, {"items": [{"label": "A", "amount": 10**400}], "rate": 2}) == {
        "items": [{"label": "A", "amount": 10**400}],
        "rate": 2,
    }
    huge = {"items": [{"label": "A", "amount": 1e308}], "rate": 10}
    assert "total" not in tasks.with_computed(FORM, huge)


def test_values_sent_for_computed_fields_never_reach_validation() -> None:
    assert tasks.without_computed(FORM, {"rate": 1, "total": 5, "free": 2}) == {"rate": 1}
