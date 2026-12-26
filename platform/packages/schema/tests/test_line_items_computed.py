"""#53: line items' starting rows and computed formulas, as validation checks them."""

import copy
from typing import Any

import pytest

from zm_schema import validate


def add(doc: dict[str, Any], **fields: dict[str, Any]) -> dict[str, Any]:
    """`fields` on the `qualify` form, one row each, after monthly_rent."""
    doc["fields"].update(fields)
    doc["forms"]["qualify"]["sections"][0]["rows"] += [[{"field": k}] for k in fields]
    return doc


def errors(doc: dict[str, Any]) -> dict[str, str]:
    return {e.path: e.message for e in validate(doc)}


def test_a_valid_line_items_and_computed(minimal: dict[str, Any]) -> None:
    doc = add(
        minimal,
        capex={"type": "line_items", "label": "Capex", "template_rows": ["Civil", "MEP"]},
        capex_again={"type": "line_items", "label": "Capex again", "seed_from": "capex"},
        yearly={"type": "computed", "label": "Yearly", "formula": "monthly_rent * 12 + sum(capex)"},
        total={"type": "computed", "label": "Total", "formula": "yearly * 2"},
    )
    assert validate(doc) == []


def test_rows_and_seeds_only_on_line_items(minimal: dict[str, Any]) -> None:
    doc = add(
        minimal,
        notes={"type": "text", "label": "Notes", "template_rows": ["x"]},
        capex={"type": "line_items", "label": "Capex", "seed_from": "notes"},
    )
    found = errors(doc)
    assert found["fields.notes"] == "template_rows and seed_from are for line_items fields"
    assert found["fields.capex.seed_from"] == "'notes' is not another line_items field"


def test_formulas_are_parsed_and_read_number_fields(minimal: dict[str, Any]) -> None:
    doc = add(
        minimal,
        bad={"type": "computed", "label": "Bad", "formula": "monthly_rent *"},
        texty={"type": "computed", "label": "Texty", "formula": "site_name + 1"},
        summed={"type": "computed", "label": "Summed", "formula": "sum(monthly_rent)"},
        stray={"type": "number", "label": "Stray", "formula": "1"},
    )
    found = errors(doc)
    assert found["fields.bad.formula"] == "expected a field or a number, found the end"
    assert found["fields.texty.formula"] == "'site_name' is not a number field"
    assert found["fields.summed.formula"] == "sum() takes a line_items field, not 'monthly_rent'"
    assert found["fields.stray.formula"] == "only a computed field has a formula"


def test_a_computed_field_reads_its_form_or_an_earlier_step_and_no_loop(
    minimal: dict[str, Any],
) -> None:
    minimal["fields"]["far"] = {"type": "number", "label": "Far"}  # on no form
    doc = add(
        minimal,
        uses_far={"type": "computed", "label": "Uses far", "formula": "far * 2"},
        a={"type": "computed", "label": "A", "formula": "b + 1"},
        b={"type": "computed", "label": "B", "formula": "a + 1"},
    )
    found = errors(doc)
    assert found["forms.qualify"] == (
        "computed 'uses_far' reads 'far', which this form doesn't place and no earlier step fills"
    )
    assert found["fields.a.formula"] == "the formula reads itself, through computed fields"

    del doc["fields"]["a"], doc["fields"]["b"]
    doc["forms"]["qualify"]["sections"][0]["rows"] = doc["forms"]["qualify"]["sections"][0]["rows"][
        :-2
    ]
    # issue 475: the start form is an earlier step; a start form itself has none
    doc["forms"]["site_start"]["sections"][0]["rows"].append([{"field": "far"}])
    assert validate(doc) == []
    doc["forms"]["site_start"]["sections"][0]["rows"][-1] = [{"field": "uses_far"}]
    assert "no earlier step fills" in errors(doc)["forms.site_start"]


def test_sum_is_not_a_field_key(minimal: dict[str, Any]) -> None:
    minimal["fields"]["sum"] = {"type": "number", "label": "Sum"}
    said = "'sum' is reserved: formulas use it. Name it e.g. 'sum_value'"
    assert errors(minimal)["fields.sum"] == said


def test_a_computed_field_shows_no_more_than_what_it_reads(minimal: dict[str, Any]) -> None:
    """#53 review: `formula: "secret * 1"` in a section everyone sees would show `secret`, hidden
    from them by its own section (#56), through the computed copy."""
    minimal["org"]["departments"][0]["levels"].append({"n": 2, "name": "Lead"})
    minimal["fields"].update(
        secret={"type": "number", "label": "Secret"},
        leak={"type": "computed", "label": "Leak", "formula": "secret * 1"},
        kept={"type": "computed", "label": "Kept", "formula": "secret * 2"},
        fine={"type": "computed", "label": "Fine", "formula": "monthly_rent * 12"},
    )
    sections = minimal["forms"]["qualify"]["sections"]
    sections[0]["rows"] += [[{"field": "leak"}], [{"field": "fine"}]]
    sections.append(
        {
            "key": "leads",
            "title": "Leads only",
            "visible_to": ["bd:2"],
            "rows": [[{"field": "secret"}], [{"field": "kept"}]],
        }
    )
    found = [e.message for e in validate(minimal) if e.path == "forms.qualify"]
    assert found == [
        "computed 'leak' in section 'terms' reads 'secret', which is hidden from some who see"
        " that section: place it with 'secret', or hide its section the same way"
    ]


def test_a_computed_field_shows_no_more_than_an_earlier_step_did(minimal: dict[str, Any]) -> None:
    """Issue 475: what it reads may be on another form, in a section hidden from some there."""
    minimal["org"]["departments"][0]["levels"].append({"n": 2, "name": "Lead"})
    minimal["fields"]["secret"] = {"type": "number", "label": "Secret"}
    minimal["forms"]["site_start"]["sections"].append(
        {"key": "l", "title": "L", "visible_to": ["bd:2"], "rows": [[{"field": "secret"}]]}
    )
    doc = add(
        minimal,
        leak={"type": "computed", "label": "Leak", "formula": "secret * 1"},
        copy={"type": "number", "label": "Copy", "default_from": {"field": "secret"}},
    )
    found = [e.message for e in validate(doc) if e.path == "forms.qualify"]
    assert len(found) == 2 and all("hidden from some who see" in m for m in found)
    doc["forms"]["qualify"]["sections"][0]["visible_to"] = ["bd:2"]
    assert validate(doc) == []


def starting(doc: dict[str, Any], source: dict[str, Any], **field: Any) -> dict[str, str]:
    """The errors of a field on `qualify` that starts from `source`, on the start form."""
    doc = copy.deepcopy(doc)
    doc["fields"]["source"] = {"label": "Source", **source}
    doc["forms"]["site_start"]["sections"][0]["rows"].append([{"field": "source"}])
    start = {"field": "source", **field.pop("default_from", {})}
    return errors(add(doc, mine={"label": "Mine", "default_from": start, **field}))


def test_a_limit_shows_no_more_than_the_field_that_gives_it(minimal: dict[str, Any]) -> None:
    """Issue 480: whoever is refused reads the limit."""
    doc = add(minimal, most={"type": "currency", "label": "Most", "required": True})
    doc["fields"]["offer"] = {
        "type": "currency",
        "label": "Offer",
        "validate": {"max": {"field": "most"}},
    }
    [main] = doc["forms"]["qualify"]["sections"]
    main["rows"].pop()
    hidden = {"key": "money", "title": "Money", "rows": [[{"field": "most"}]]}
    doc["forms"]["qualify"]["sections"].append(hidden)
    main["rows"].append([{"field": "offer"}])
    assert errors(doc) == {}
    hidden["hidden_below_level"] = {"department": "bd", "level": 2}
    assert "the limit of 'offer'" in errors(doc)["forms.qualify"]


def test_a_field_starts_from_an_earlier_field_of_its_kind(minimal: dict[str, Any]) -> None:
    """Issue 475."""
    money = {"type": "currency"}
    ab = [{"id": "a", "label": "A"}, {"id": "b", "label": "B"}]
    locked = {"edit": "locked"}
    fine: list[tuple[dict[str, Any], dict[str, Any]]] = [
        (money, money),
        (money, {"type": "number", "default_from": locked}),
        ({"type": "text"}, {"type": "textarea"}),
        ({"type": "select", "options": ab[:1]}, {"type": "select", "options": ab}),
        ({"type": "user"}, {"type": "user"}),
    ]
    for source, field in fine:
        assert starting(minimal, source, **field) == {}, field
    at = "fields.mine.default_from.field"
    wrong: list[tuple[dict[str, Any], dict[str, Any], str]] = [
        ({"type": "text"}, money, "a currency field can't start from a text field"),
        ({"type": "textarea"}, {"type": "text"}, "a text field can't start from a textarea field"),
        (
            {"type": "select", "options": ab},
            {"type": "select", "options": ab[:1]},
            "it lacks the options b of 'source'",
        ),
        (
            {"type": "user", "multiple": True},
            {"type": "user"},
            "one of them takes several people, the other one",
        ),
        ({"type": "line_items"}, {"type": "line_items"}, "a line_items field takes seed_from"),
        (money, {"type": "computed"}, "a computed field can't start from another field"),
    ]
    for source, field, message in wrong:
        assert starting(minimal, source, **field).get(at) == message, field
    # a locked value can't be put right by hand, so nothing on the field may refuse it
    said = starting(minimal, money, **money, default_from=locked, validate={"min": 5})
    assert "locked" in said["fields.mine.default_from.edit"]
    said = starting(minimal, {"type": "user"}, type="user", default_from=locked)
    assert "locked" in said["fields.mine.default_from.edit"]


@pytest.mark.parametrize("kind", ["select", "multi_select"])
def test_a_field_with_options_from_a_list_is_never_locked(
    minimal: dict[str, Any], kind: str
) -> None:
    """Issue 475: the list's owner may rename or stop an option after the earlier step took it."""
    minimal["lists"] = [
        {"key": "cities", "label": "Cities", "columns": [{"key": "name", "label": "Name"}]}
    ]
    listed = {"type": kind, "options_from": {"list": "cities", "label": "name"}}
    fixed = {"type": kind, "options": [{"id": "a", "label": "A"}]}
    locked = {"edit": "locked"}
    assert starting(minimal, listed, **listed) == {}
    assert starting(minimal, fixed, **fixed, default_from=locked) == {}
    said = starting(minimal, listed, **listed, default_from=locked)
    assert said == {
        "fields.mine.default_from.edit": "locked, nobody could put an option its list no longer "
        "offers right: make it editable"
    }
    # a list on one side only: refused as well
    assert starting(minimal, listed, **fixed, default_from=locked)
    assert starting(minimal, fixed, **listed, default_from=locked)


def test_a_field_starts_only_from_what_an_earlier_step_fills(minimal: dict[str, Any]) -> None:
    doc = add(
        minimal,
        later={"type": "number", "label": "Later"},
        mine={"type": "number", "label": "Mine", "default_from": {"field": "later"}},
    )
    assert "on this form too" in errors(doc)["forms.qualify"]
    doc["forms"]["qualify"]["sections"][0]["rows"].pop(-2)
    assert "no earlier step fills" in errors(doc)["forms.qualify"]
    doc["fields"]["mine"]["default_from"]["field"] = "nope"
    assert errors(doc)["fields.mine.default_from.field"] == "'nope' is not another field"


def test_a_checklist_needs_options(minimal: dict[str, Any]) -> None:
    doc = add(minimal, docs={"type": "checklist", "label": "Docs"})
    assert errors(doc)["fields.docs.options"] == "a checklist field needs options"
