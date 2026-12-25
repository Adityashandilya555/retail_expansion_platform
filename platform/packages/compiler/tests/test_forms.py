import copy
import json
from pathlib import Path
from typing import Any

import pytest
from jsonschema import Draft202012Validator

from zm_compiler import compile
from zm_compiler.forms import field_schema
from zm_schema.models import FieldDef

from .conftest import TEMPLATES, doc, template

DOC = {"key": "sites/MX-0001/t/s/x.pdf", "sha256": "a" * 64, "name": "x.pdf"}


def validator(form_id: str) -> Draft202012Validator:
    r = compile(template("qsr"), "qsr")
    schema = r.forms[form_id].schema
    Draft202012Validator.check_schema(schema)
    return Draft202012Validator(schema)


def errors(form_id: str, payload: dict[str, Any]) -> list[str]:
    return [e.message for e in validator(form_id).iter_errors(payload)]


def test_valid_payload_passes() -> None:
    assert (
        errors(
            "qsr_licences",
            {"fssai_no": "123", "licence_valid_until": "2027-01-31", "fire_noc": DOC},
        )
        == []
    )


def test_missing_required_field_fails() -> None:
    assert any("'fssai_no' is a required property" in m for m in errors("qsr_licences", {}))


def test_unknown_field_fails() -> None:
    msgs = errors("qsr_licences", {"fssai_no": "1", "surprise": 1})
    assert any("Additional properties are not allowed" in m for m in msgs)


def test_outcome_enum_and_comment_rule() -> None:
    assert errors("qsr_site_signoff", {"qsr_site_signoff_outcome": "approve"}) == []
    assert errors("qsr_site_signoff", {"qsr_site_signoff_outcome": "maybe"})
    assert any(
        "'qsr_site_signoff_comment' is a required property" in m
        for m in errors("qsr_site_signoff", {"qsr_site_signoff_outcome": "send_back"})
    )
    assert (
        errors(
            "qsr_site_signoff",
            {"qsr_site_signoff_outcome": "reject", "qsr_site_signoff_comment": "no"},
        )
        == []
    )


def test_approval_form() -> None:
    v = validator("qsr_licences__appr_legal_L2")
    assert not list(v.iter_errors({"qsr_licences__appr_legal_L2_outcome": "approve"}))
    assert list(v.iter_errors({"qsr_licences__appr_legal_L2_outcome": "send_back"}))


def test_an_approval_shows_what_the_approved_step_filled() -> None:
    """The approver judges the step's answers and documents: its own fields join its `show`, so
    the Fire NOC the licences step uploaded is in the approver's panel (to preview or download)."""
    r = compile(template("qsr"), "qsr")
    shown = r.forms["qsr_licences__appr_legal_L2"].schema["x-zm-show"]
    assert shown == ["store_name", "fssai_no", "licence_valid_until", "fire_noc"]
    assert r.forms["qsr_licences"].schema["x-zm-show"] == [
        "store_name"
    ]  # the step itself: as before


def test_layout_and_metadata() -> None:
    r = compile(template("qsr"), "qsr")
    capex = r.forms["qsr_capex"].schema
    assert capex["x-zm-layout"][0]["hidden_below_level"] == {"department": "budget", "level": 1}
    assert capex["properties"]["capex_total"]["x-zm-type"] == "currency"
    assert capex["x-zm-show"] == ["fssai_no", "monthly_rent"]
    start = r.forms["start:store_launch"].schema
    assert start["required"] == ["store_name", "city"]


@pytest.mark.parametrize(
    ("ftype", "value", "ok"),
    [
        ("rating", 3, True),
        ("rating", 9, False),
        ("date_range", {"from": "2026-01-01", "to": "2026-02-01"}, True),
        ("multi_select", ["a", "a"], False),
        ("multi_select", ["a", "b"], True),
        ("checklist", {"a": "na", "b": "yes"}, True),
        ("checklist", {"a": "maybe"}, False),
        ("line_items", [{"label": "HVAC", "amount": 10}], True),
        ("address", {"text": "MG Road", "lat": 1.0}, True),
        ("yes_no", "yes", False),
        ("percent", 12.5, True),
        ("computed", 1.0, True),
    ],
)
def test_field_types(ftype: str, value: Any, ok: bool) -> None:
    options = [{"id": "a", "label": "A"}, {"id": "b", "label": "B"}]
    f = FieldDef.model_validate(
        {
            "type": ftype,
            "label": "X",
            **({"options": options} if "select" in ftype or ftype == "checklist" else {}),
        }
    )
    schema = field_schema("x", f)
    assert schema is not None and schema["x-zm-type"] == ftype
    assert (not list(Draft202012Validator(schema).iter_errors(value))) is ok


def test_info_fields_have_no_value() -> None:
    assert field_schema("x", FieldDef(type="info", label="Note")) is None


def test_line_items_and_computed_carry_how_they_start_and_compute() -> None:
    """#53: the renderer starts a list from x-zm-template-rows (or the case's x-zm-seed-from
    value, which the API sends), and shows x-zm-formula's value; computed stays read-only."""
    from zm_compiler.forms import field_schema
    from zm_schema.models import FieldDef

    rows = field_schema(
        "capex",
        FieldDef(type="line_items", label="Capex", template_rows=["Civil"], seed_from="budget"),
    )
    assert rows is not None
    assert (rows["x-zm-template-rows"], rows["x-zm-seed-from"]) == (["Civil"], "budget")
    total = field_schema("total", FieldDef(type="computed", label="Total", formula="sum(capex)"))
    assert total == {
        "type": "number",
        "readOnly": True,
        "title": "Total",
        "x-zm-type": "computed",
        "x-zm-formula": "sum(capex)",
    }


def test_a_field_carries_what_it_starts_from() -> None:
    """Issue 475: the API sends the value and marks a locked field read-only while there is one."""
    from zm_compiler.forms import field_schema
    from zm_schema.models import DefaultFrom, FieldDef

    rent = field_schema(
        "launch_rent",
        FieldDef(type="currency", label="Rent", default_from=DefaultFrom(field="loi_rent")),
    )
    assert rent is not None
    assert rent["x-zm-default-from"] == {"field": "loi_rent", "edit": "editable"}
    assert "readOnly" not in rent


def test_a_required_checklist_needs_every_item_answered() -> None:
    from zm_compiler.forms import field_schema
    from zm_schema.models import FieldDef, Option

    opts = [Option(id="power", label="Power"), Option(id="water", label="Water")]
    required = field_schema(
        "ready", FieldDef(type="checklist", label="R", required=True, options=opts)
    )
    optional = field_schema("ready", FieldDef(type="checklist", label="R", options=opts))
    assert required is not None and required["required"] == ["power", "water"]
    assert optional is not None and "required" not in optional


def test_a_required_line_items_needs_a_row() -> None:
    """#53 review: a required list was satisfied by `[]`."""
    schema = field_schema("x", FieldDef(type="line_items", label="X", required=True))
    assert schema is not None and schema["minItems"] == 1
    optional = field_schema("x", FieldDef(type="line_items", label="X"))
    assert optional is not None and "minItems" not in optional


# ── S3-55: the six types the app draws now ──────────────────────────────────


@pytest.mark.parametrize(
    ("value", "ok"),
    [
        ({"text": "12 MG Road"}, True),  # stored before S3-55: still valid (S2-25)
        ({"text": "12 MG Road", "lat": 12.9, "lng": 77.6}, True),
        (
            {
                "text": "12 MG Road, Indiranagar, Bengaluru, Karnataka 560038",
                "line1": "12 MG Road",
                "line2": "Indiranagar",
                "city": "Bengaluru",
                "state": "Karnataka",
                "pin": "560038",
            },
            True,
        ),
        ({"text": "x", "pin": "01234"}, False),
        ({"text": "x", "pin": "5600381"}, False),
        ({"text": "x", "state": "Atlantis"}, False),
        ({"line1": "12 MG Road"}, False),  # the one-line text stays required
    ],
)
def test_an_address_takes_optional_parts_and_a_six_digit_pin(value: Any, ok: bool) -> None:
    schema = field_schema("x", FieldDef(type="address", label="Address"))
    assert schema is not None
    assert (not list(Draft202012Validator(schema).iter_errors(value))) is ok


def test_the_address_states_are_india_s_28_states_and_8_union_territories() -> None:
    schema = field_schema("x", FieldDef(type="address", label="Address"))
    assert schema is not None
    states = schema["properties"]["state"]["enum"]
    assert len(states) == 36 == len(set(states))
    assert {"Karnataka", "Delhi", "Ladakh", "Puducherry", "Telangana"} <= set(states)


def test_a_required_multi_select_needs_a_choice() -> None:
    opts = [{"id": "a", "label": "A"}]
    multi = {"type": "multi_select", "label": "X", "options": opts}
    required = field_schema("x", FieldDef.model_validate({**multi, "required": True}))
    optional = field_schema("x", FieldDef.model_validate(multi))
    assert required is not None and required["minItems"] == 1
    assert optional is not None and "minItems" not in optional


def test_a_percent_is_checked_0_to_100_unless_its_validate_says_otherwise() -> None:
    plain = field_schema("x", FieldDef(type="percent", label="X"))
    assert plain is not None and plain["x-zm-validate"] == {"min": 0, "max": 100}
    low = FieldDef.model_validate({"type": "percent", "label": "X", "validate": {"min": 5}})
    bounded = field_schema("x", low)
    assert bounded is not None and bounded["x-zm-validate"] == {"min": 5, "max": 100}
    number = field_schema("x", FieldDef(type="number", label="X"))
    assert number is not None and "x-zm-validate" not in number


@pytest.mark.parametrize(
    ("validate", "compiled", "ok", "refused"),
    [
        ({"min": 150}, {"min": 150}, 150, 50),  # no max: 100 that no value could meet
        ({"max": -5}, {"max": -5}, -10, 0),  # a cut only: no min: 0
        ({"min": -10}, {"min": -10, "max": 100}, -5, 101),  # a cut allowed, still at most 100
        ({"max": 50}, {"min": 0, "max": 50}, 50, -1),
        ({"max": {"field": "y"}}, {"min": 0, "max": {"field": "y"}}, 500, -1),  # issue 480
    ],
)
def test_a_percent_s_default_bounds_never_contradict_its_validate(
    validate: dict[str, Any], compiled: dict[str, Any], ok: float, refused: float
) -> None:
    """S3-55 review: each 0-100 default only where `validate` leaves that bound unset and the
    bound it sets allows it, so a field is never impossible to fill."""
    from zm_schema import submission_errors

    f = FieldDef.model_validate({"type": "percent", "label": "X", "validate": validate})
    prop = field_schema("x", f)
    assert prop is not None and prop["x-zm-validate"] == compiled
    if not isinstance(compiled.get("max"), dict):
        assert compiled.get("min", float("-inf")) <= compiled.get("max", float("inf"))
    form = {"type": "object", "properties": {"x": prop}}
    assert submission_errors(form, {"x": ok}) == []
    assert [e["path"] for e in submission_errors(form, {"x": refused})] == ["/x"]


def test_a_required_address_needs_some_text() -> None:
    """S3-55 review: `{text: ""}` is no address; an optional one takes any text."""
    from zm_schema import submission_errors

    required = field_schema("a", FieldDef(type="address", label="A", required=True))
    optional = field_schema("a", FieldDef(type="address", label="A"))
    form = {"type": "object", "properties": {"a": required}, "required": ["a"]}
    said = submission_errors(form, {"a": {"text": ""}})
    assert said == [{"path": "/a/text", "message": "Required"}]
    assert submission_errors(form, {"a": {"text": "12 SV Road"}}) == []
    assert optional is not None and "minLength" not in optional["properties"]["text"]


def test_help_is_the_field_s_description_and_an_info_field_s_body() -> None:
    schema = field_schema("x", FieldDef(type="text", label="X", help="As on the **lease**."))
    assert schema is not None and schema["description"] == "As on the **lease**."
    wf = json.loads((Path(__file__).parent / "fixtures" / "field_types.json").read_text())
    form = compile(doc(wf), "t").forms["start:store_launch"].schema
    assert "noc_note" not in form["properties"]  # no value
    assert form["x-zm-info"] == {
        "noc_note": {
            "title": "Landlord's NOC",
            "description": "Attach the landlord's NOC **on letterhead**.\n\n- Signed\n- Dated",
        },
        # S3-55 review: an info field's own visible_if goes with it; its section's stays on the
        # section (x-zm-layout)
        "escalation_note": {
            "title": "High escalation",
            "description": "Above 10 % needs the CFO's sign-off.",
            "visible_if": {"field": "rent_escalation", "op": "gt", "value": 10},
        },
        "landlord_note": {
            "title": "Landlord meeting",
            "description": "Meet the landlord before the LOI.",
        },
    }


def test_a_lookup_takes_a_pick_and_names_its_source_columns_and_fills() -> None:
    f = FieldDef.model_validate(
        {
            "type": "lookup",
            "label": "Vendor",
            "required": True,
            "source": {"flow": "vendor", "status": ["completed"]},
            "show": ["vendor_name", "code"],
            "fills": [{"from": "gstin", "to": "vendor_gstin"}],
        }
    )
    s = field_schema("vendor", f)
    assert s is not None
    assert s["x-zm-lookup"] == {
        "source": "flow:vendor",
        "show": ["vendor_name", "code"],
        "fills": ["vendor_gstin"],
    }
    check = Draft202012Validator(s)
    assert check.is_valid({"source": "flow:vendor", "id": "VN-0012", "label": "Acme"})
    assert check.is_valid({"id": "VN-0012"})
    assert not check.is_valid({"id": ""}) and not check.is_valid({"id": "VN-1", "bank": "x"})
    lst = FieldDef.model_validate(
        {"type": "lookup", "label": "CC", "source": {"list": "cost_centres"}, "show": ["name"]}
    )
    assert field_schema("cc", lst)["x-zm-lookup"]["source"] == "list:cost_centres"  # type: ignore[index]


@pytest.mark.parametrize(
    ("ftype", "value"), [("select", "row-1"), ("multi_select", ["row-1", "row-2"])]
)
def test_options_from_a_list_take_any_row_id_for_the_api_to_check(ftype: str, value: Any) -> None:
    f = FieldDef.model_validate(
        {
            "type": ftype,
            "label": "City",
            "required": True,
            "options_from": {"list": "cities", "label": "name"},
        }
    )
    s = field_schema("city", f)
    assert (
        s is not None
        and "enum" not in s
        and s["x-zm-options-from"] == {"list": "cities", "label": "name"}
    )
    assert Draft202012Validator(s).is_valid(value)
    if ftype == "multi_select":
        assert not Draft202012Validator(s).is_valid([])


def _forms_json(wf: dict[str, Any]) -> bytes:
    r = compile(doc(wf), "t")
    return json.dumps({k: f.schema for k, f in r.forms.items()}, sort_keys=True).encode()


def test_a_unit_is_x_zm_unit_on_a_number_or_computed_field() -> None:
    """Issue 339: display only, beside the value's type; the value stays a plain number."""
    area = field_schema("area", FieldDef(type="number", label="Carpet area", unit="sq_ft"))
    lease = field_schema("lease", FieldDef(type="computed", label="Lease", unit="years"))
    assert area == {"type": "number", "title": "Carpet area", "x-zm-type": "number"} | {
        "x-zm-unit": "sq_ft"
    }
    assert lease is not None and lease["x-zm-unit"] == "years" and lease["type"] == "number"
    assert "x-zm-unit" not in (field_schema("n", FieldDef(type="number", label="N")) or {})


def test_a_draft_without_units_compiles_to_the_same_form_specs() -> None:
    """Issue 339: x-zm-unit only where a unit is set, so a release without one is byte-identical
    (a web app that doesn't know the keyword still compiles it)."""
    wf = json.loads((TEMPLATES / "matrix-retail" / "workflow.json").read_text())
    before = _forms_json(wf)
    assert b"x-zm-unit" not in before
    with_unit = copy.deepcopy(wf)
    with_unit["fields"]["carpet_area"]["unit"] = "sq_ft"
    after = _forms_json(with_unit)
    assert after.count(b'"x-zm-unit": "sq_ft"') >= 1
    assert after.replace(b', "x-zm-unit": "sq_ft"', b"") == before


@pytest.mark.parametrize(
    ("country", "region", "postal", "regions"),
    [
        ("IN", "State", "PIN code", True),
        ("AE", "Emirate", "P.O. Box", True),
        ("US", "State", "ZIP code", False),
        ("ZZ", "Region", "Postal code", False),
    ],
)
def test_an_address_takes_its_parts_from_the_client_s_country(
    country: str, region: str, postal: str, regions: bool
) -> None:
    schema = field_schema("x", FieldDef(type="address", label="Address"), country)
    assert schema is not None
    parts = schema["properties"]
    assert (parts["state"]["title"], parts["pin"]["title"]) == (region, postal)
    assert ("enum" in parts["state"]) is regions


def test_a_zip_code_is_checked_with_its_own_message_and_a_p_o_box_is_not() -> None:
    us = field_schema("x", FieldDef(type="address", label="Address"), "US")
    ae = field_schema("x", FieldDef(type="address", label="Address"), "AE")
    assert us is not None and ae is not None
    assert us["properties"]["pin"]["x-zm-message"] == "Enter a 5-digit ZIP code"
    assert not list(Draft202012Validator(us).iter_errors({"text": "x", "pin": "94103"}))
    assert list(Draft202012Validator(us).iter_errors({"text": "x", "pin": "400058x"}))
    assert not list(Draft202012Validator(ae).iter_errors({"text": "x", "pin": "12345"}))
    assert "pattern" not in ae["properties"]["pin"]
