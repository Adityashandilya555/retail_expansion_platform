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
