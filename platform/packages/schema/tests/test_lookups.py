"""Data lists, lookup fields and options from a list (S3-56): `validate()` checks each lookup's
source, its columns and its fills."""

import copy
from typing import Any

import pytest

from zm_schema import validate
from zm_schema.semantics import fill_fits


def with_vendors(doc: dict[str, Any]) -> dict[str, Any]:
    """`doc` with a vendor flow (start form `vendor_start`: name, GSTIN), a cost centres list, and
    the site start form placing `vendor`, `vendor_gstin`, `cost_centre` and `cc_owner`."""
    doc = copy.deepcopy(doc)
    vendor = copy.deepcopy(doc["flows"][0])
    vendor |= {"key": "vendor", "name": "Vendor onboarding", "case_label": "Vendor"}
    vendor["case_code"] = {"pattern": "VN-{seq:4}"}
    vendor["start"] = {**vendor["start"], "form": "vendor_start"}
    vendor["stages"] = [
        {
            "key": "vendor_check",
            "name": "Vendor check",
            "department": "bd",
            "tasks": [{"id": "vendor_verify", "name": "Verify", "performer": {"initiator": True}}],
        }
    ]
    doc["flows"].append(vendor)
    doc["fields"] |= {
        "vendor_name": {"type": "text", "label": "Vendor name"},
        "gstin": {"type": "text", "label": "GSTIN"},
        "vendor": {
            "type": "lookup",
            "label": "Vendor",
            "source": {"flow": "vendor", "status": ["completed"]},
            "show": ["vendor_name", "code"],
            "fills": [{"from": "gstin", "to": "vendor_gstin"}],
        },
        "vendor_gstin": {"type": "text", "label": "Vendor GSTIN"},
        "cost_centre": {
            "type": "lookup",
            "label": "Cost centre",
            "source": {"list": "cost_centres"},
            "show": ["name"],
            "fills": [{"from": "owner", "to": "cc_owner"}],
        },
        "cc_owner": {"type": "user", "label": "Budget owner"},
        "city": {
            "type": "select",
            "label": "City",
            "options_from": {"list": "cities", "label": "name"},
        },
    }
    doc["forms"]["vendor_start"] = {
        "sections": [
            {
                "key": "v",
                "title": "Vendor",
                "rows": [[{"field": "vendor_name", "span": 6}, {"field": "gstin", "span": 6}]],
            }
        ]
    }
    doc["forms"]["site_start"]["sections"][0]["rows"] += [
        [{"field": "vendor", "span": 6}, {"field": "vendor_gstin", "span": 6}],
        [{"field": "cost_centre", "span": 6}, {"field": "cc_owner", "span": 6}],
        [{"field": "city"}],
    ]
    doc["lists"] = [
        {
            "key": "cost_centres",
            "label": "Cost centres",
            "columns": [
                {"key": "name", "label": "Name"},
                {"key": "owner", "label": "Budget owner", "type": "user"},
            ],
        },
        {"key": "cities", "label": "Cities", "columns": [{"key": "name", "label": "Name"}]},
    ]
    return doc


def errors(doc: dict[str, Any]) -> list[str]:
    return [str(e) for e in validate(doc)]


@pytest.fixture
def doc(minimal: dict[str, Any]) -> dict[str, Any]:
    return with_vendors(minimal)


def test_lookups_to_a_flow_and_a_list_and_options_from_a_list_are_valid(
    doc: dict[str, Any],
) -> None:
    assert errors(doc) == []


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (lambda d: d["fields"]["vendor"]["source"].update(flow="nope"), "unknown flow 'nope'"),
        (lambda d: d["fields"]["cost_centre"]["source"].update(list="nope"), "unknown list 'nope'"),
        (
            lambda d: d["fields"]["vendor"].update(show=["bank"]),
            "the source has no column or field 'bank'",
        ),
        (lambda d: d["fields"]["vendor"].update(show=[]), "a lookup shows at least one column"),
        (lambda d: d["fields"]["vendor"].pop("source"), "a lookup field needs a source"),
        (
            lambda d: d["fields"]["vendor"]["fills"][0].update({"from": "bank"}),
            "no column or field 'bank'",
        ),
        (
            lambda d: d["fields"]["vendor"]["fills"][0].update(to="nope"),
            "'nope' is not another field",
        ),
        (
            lambda d: d["fields"]["vendor"]["fills"][0].update(to="vendor"),
            "'vendor' is not another field",
        ),
        (
            lambda d: d["fields"]["vendor"]["fills"][0].update(to="cc_owner"),
            "a text value can't fill the user field",
        ),
        (
            lambda d: d["fields"]["vendor"]["fills"][0].update(to="vendor_name"),
            "places 'vendor' but not 'vendor_name'",
        ),
        (
            lambda d: d["fields"]["vendor"]["source"].update(
                where={"field": "bank", "op": "is_set"}
            ),
            "flow 'vendor' has no field 'bank'",
        ),
        (
            lambda d: d["fields"]["vendor"]["source"].update(flow="site_launch"),
            "needs allow_self: true",
        ),
        (lambda d: d["fields"]["gstin"].update(show=["x"]), "only a lookup field has show"),
        (
            lambda d: d["fields"]["gstin"].update(allow_self=True),
            "only a lookup field has allow_self",
        ),
        (lambda d: d["fields"]["city"]["options_from"].update(list="nope"), "unknown list 'nope'"),
        (
            lambda d: d["fields"]["city"]["options_from"].update(label="x"),
            "list 'cities' has no column 'x'",
        ),
        (
            lambda d: d["fields"]["city"].update(options=[{"id": "a", "label": "A"}]),
            "options_from replaces options",
        ),
        (
            lambda d: d["fields"]["gstin"].update(options_from={"list": "cities", "label": "name"}),
            "only a select or multi_select has options_from",
        ),
        (lambda d: d["lists"].append(dict(d["lists"][1])), "duplicate list key 'cities'"),
        (
            lambda d: d["lists"][1]["columns"].append({"key": "name", "label": "Again"}),
            "duplicate column key 'name'",
        ),
    ],
)
def test_lookup_mistakes_are_named(doc: dict[str, Any], change: Any, message: str) -> None:
    change(doc)
    assert any(message in e for e in errors(doc)), errors(doc)


def test_a_lookup_to_its_own_flow_is_valid_with_allow_self(doc: dict[str, Any]) -> None:
    doc["fields"]["vendor"]["source"] = {"flow": "site_launch"}
    doc["fields"]["vendor"] |= {"allow_self": True, "show": ["site_name"], "fills": []}
    assert errors(doc) == []


def test_a_select_needs_options_unless_they_come_from_a_list(doc: dict[str, Any]) -> None:
    doc["fields"]["city"].pop("options_from")
    assert any("a select field needs options" in e for e in errors(doc))


@pytest.mark.parametrize(
    ("source", "target", "fits"),
    [
        ("text", "textarea", True),
        ("number", "currency", True),
        ("select", "text", True),
        ("text", "number", False),
    ],
)
def test_what_a_value_may_fill(source: str, target: str, fits: bool) -> None:
    assert fill_fits(source, target) is fits


def test_a_rule_may_test_a_list_backed_select(doc: dict[str, Any]) -> None:
    """S3-56 review: a list's rows are data, so a rule's value for a list-backed select is any
    text, not one of fixed options; a select with fixed options still checks them."""
    doc["fields"]["vendor_gstin"]["visible_if"] = {"field": "city", "op": "eq", "value": "Mysuru"}
    doc["fields"]["cc_owner"]["visible_if"] = {
        "field": "city",
        "op": "in",
        "value": ["Mysuru", "Hubli"],
    }
    assert errors(doc) == []
    doc["fields"]["city"] = {
        "type": "select",
        "label": "City",
        "options": [{"id": "blr", "label": "Bengaluru"}],
    }
    assert any("'Mysuru' is not an option of this field" in e for e in errors(doc)), errors(doc)


def test_a_lookup_may_ask_for_withdrawn_cases(doc: dict[str, Any]) -> None:
    """S3-56 review: `withdrawn` is a case state of its own, as on the cases list."""
    doc["fields"]["vendor"]["source"]["status"] = ["rejected", "closed", "withdrawn"]
    assert errors(doc) == []
    doc["fields"]["vendor"]["source"]["status"] = ["archived"]
    assert errors(doc)
