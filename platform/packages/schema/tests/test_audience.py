"""#56: `visible_to` on nav items, pages and sections: `"*"`, `"<dept>"`, `"<dept>:<n>"`."""

import copy
import json
from pathlib import Path
from typing import Any

import pytest

from zm_schema import audience, validate


@pytest.mark.parametrize(
    ("visible_to", "levels", "admitted"),
    [
        (None, {}, True),  # absent: everyone, as before #56
        (["*"], {}, True),
        (["legal"], {"legal": 1}, True),
        (["legal:2"], {"legal": 1}, False),
        (["legal:2"], {"legal": 2}, True),
        (["legal:2"], {"legal": 3}, True),  # or above
        (["legal:2"], {"bd": 2}, False),  # another department's level isn't legal's
        (["bd", "legal:2"], {"bd": 1}, True),  # any entry
        (["legal:x"], {"legal": 5}, False),  # malformed never widens access
        ([], {"legal": 1}, False),
    ],
)
def test_admits(visible_to: list[str] | None, levels: dict[str, int], admitted: bool) -> None:
    assert audience.admits(visible_to, levels) is admitted


def test_parse() -> None:
    assert audience.parse("*") is None
    assert audience.parse("legal") == ("legal", 1)
    assert audience.parse("legal:2") == ("legal", 2)
    for bad in ("legal:", "legal:0", "legal:-1", "legal:two", "legal:²"):
        with pytest.raises(ValueError, match="whole number"):
            audience.parse(bad)


def test_validation_checks_each_entry_on_nav_pages_and_sections(minimal: dict[str, Any]) -> None:
    minimal["forms"]["site_start"]["sections"][0]["visible_to"] = ["bd:1", "bd:2"]
    minimal["apps"] = {
        "pages": [{"key": "home", "layout": "standard", "visible_to": ["ops"]}],
        "nav": [{"page": "home", "label": "Home", "visible_to": ["*", "bd", "bd:x"]}],
    }
    errors = {e.path: e.message for e in validate(minimal)}
    assert errors == {
        "forms.site_start.sections[0].visible_to[1]": "department 'bd' has no level 2",
        "apps.pages[0].visible_to[0]": "unknown department 'ops'",
        "apps.nav[0].visible_to[2]": "'bd:x': the level after ':' must be a whole number from 1",
    }


def test_an_empty_visible_to_on_a_page_or_section_is_refused(minimal: dict[str, Any]) -> None:
    minimal["forms"]["site_start"]["sections"][0]["visible_to"] = []
    assert [e.path for e in validate(minimal)] == ["forms.site_start.sections[0].visible_to"]


def test_a_case_page_cant_have_visible_to(minimal: dict[str, Any]) -> None:
    """The shell opens any case on a default page: a rule there would hide nothing."""
    minimal["apps"] = {
        "pages": [
            {"key": "home", "layout": "standard"},
            {
                "key": "site",
                "layout": "case",
                "flow": minimal["flows"][0]["key"],
                "visible_to": ["bd"],
            },
        ],
        "nav": [{"page": "home", "label": "Home", "visible_to": ["*"]}],
    }
    errors = {e.path: e.message for e in validate(minimal)}
    assert (
        errors.get("apps.pages[1].visible_to")
        == "a case page can't have visible_to: cases follow scope"
    )


TEMPLATE = Path(__file__).resolve().parents[2] / "templates/matrix-retail/workflow.json"


def matrix() -> dict[str, Any]:
    return json.loads(TEMPLATE.read_text())


def section(doc: dict[str, Any], form: str) -> dict[str, Any]:
    return doc["forms"][form]["sections"][0]


@pytest.mark.parametrize(
    ("form", "rule", "path", "message"),
    [
        # legal_agreement is Legal L2's step: a section only BD sees hides agreement_status
        (
            "legal_agreement",
            {"visible_to": ["bd"]},
            "forms.legal_agreement.sections[0].visible_to",
            "'agreement_status' is required, but legal L2 fills this form and can't see it",
        ),
        # design_boq goes to whoever design_exec picks: any Design level
        (
            "design_boq",
            {"visible_to": ["design:2"]},
            "forms.design_boq.sections[0].visible_to",
            "'boq_estimate' is required, but design L1 fills this form and can't see it",
        ),
        (
            "design_boq",
            {"hidden_below_level": {"department": "design", "level": 2}},
            "forms.design_boq.sections[0].hidden_below_level",
            "'boq_estimate' is required, but design L1 fills this form and can't see it",
        ),
        # the start form: BD L1 and above start a case
        (
            "start",
            {"visible_to": ["bd:2"]},
            "forms.start.sections[0].visible_to",
            None,  # the message names the first required field, whichever it is
        ),
    ],
)
def test_a_section_hidden_from_who_fills_it_is_refused(
    form: str, rule: dict[str, Any], path: str, message: str | None
) -> None:
    """#56: the section would drop out of their form, required fields and all, and the step
    would complete without them."""
    doc = matrix()
    section(doc, form).update(rule)
    found = {e.path: e.message for e in validate(doc)}
    assert path in found, found
    if message:
        assert found[path] == message


def test_a_section_only_readers_miss_is_allowed() -> None:
    """Hidden from others, seen by whoever fills it; or its required field shown elsewhere."""
    doc = matrix()
    section(doc, "legal_agreement")["visible_to"] = ["legal:2"]  # Legal L2's own step
    assert validate(doc) == []
    doc = matrix()
    sections = doc["forms"]["design_boq"]["sections"]
    sections.append({**copy.deepcopy(sections[0]), "key": "again"})  # boq_estimate placed twice
    sections[0]["visible_to"] = ["design:2"]
    assert validate(doc) == []


def test_a_required_comment_in_a_hidden_section_is_refused(minimal: dict[str, Any]) -> None:
    """An outcome with `comment_required` compiles to a required `<task>_comment` (`then.required`).
    If a field of that name sits only in a section the performer can't see, they could never
    submit the outcome: refused, with the path of the outcome."""
    minimal["org"]["departments"][0]["levels"].append({"n": 2, "name": "BD Lead"})
    task = minimal["flows"][0]["stages"][0]["tasks"][0]  # bd_qualify, BD L1 (the initiator)
    task["outcomes"] = [
        {"id": "approve", "label": "Approve"},
        {"id": "decline", "label": "Decline", "comment_required": True},
    ]
    minimal["fields"]["bd_qualify_comment"] = {"type": "textarea", "label": "Why"}
    minimal["forms"]["qualify"]["sections"].append(
        {
            "key": "why",
            "title": "Why",
            "visible_to": ["bd:2"],
            "rows": [[{"field": "bd_qualify_comment"}]],
        }
    )
    errors = {e.path: e.message for e in validate(minimal)}
    path = "flows[0].stages[0].tasks[0].outcomes[1].comment_required"
    assert errors == {
        path: "outcome 'decline' requires 'bd_qualify_comment', but bd L1 fills this form and "
        "can't see the section holding it"
    }
    # visible to the performer: valid again
    minimal["forms"]["qualify"]["sections"][-1]["visible_to"] = ["bd"]
    assert validate(minimal) == []


def _role_doc() -> dict[str, Any]:
    doc = matrix()
    doc["org"]["roles"] = [{"key": "cfo", "name": "CFO"}]
    return doc


def test_a_role_step_is_checked_as_the_most_restricted_viewer() -> None:
    doc = _role_doc()
    step = next(
        t
        for s in doc["flows"][0]["stages"]
        for t in s["tasks"]
        if "id" in t and t.get("form") == "legal_agreement"
    )
    step["performer"] = {"role": "cfo"}
    assert validate(doc) == []
    section(doc, "legal_agreement")["visible_to"] = ["legal"]  # a holder's levels are unknown
    section(doc, "legal_agreement")["key"] = "terms"
    assert [(e.path, e.message) for e in validate(doc)] == [
        (
            "forms.legal_agreement.sections[0].visible_to",
            "a role holder may not see required field 'agreement_status' (section 'terms')",
        )
    ]
    section(doc, "legal_agreement").pop("visible_to")
    section(doc, "legal_agreement")["hidden_below_level"] = {"department": "legal", "level": 1}
    assert [e.path for e in validate(doc)] == [
        "forms.legal_agreement.sections[0].hidden_below_level"
    ]
    section(doc, "legal_agreement")["visible_to"] = ["*"]
    section(doc, "legal_agreement").pop("hidden_below_level")
    assert validate(doc) == []


def test_a_role_starter_is_checked_as_the_most_restricted_viewer() -> None:
    doc = _role_doc()
    flow = doc["flows"][0]
    flow["start"]["performers"] = [{"role": "cfo"}]
    assert validate(doc) == []
    form = flow["start"]["form"]
    section(doc, form)["visible_to"] = ["bd"]
    errors = validate(doc)
    assert [e.path for e in errors] == [f"forms.{form}.sections[0].visible_to"]
    assert errors[0].message.startswith("a role holder may not see required field '")


def test_a_group_listed_twice_is_accepted_and_collapsed_on_a_menu_item_a_page_and_a_section() -> (
    None
):
    from zm_schema.models import WorkflowV1

    doc = matrix()
    doc["apps"]["nav"][0]["visible_to"] = ["bd", "bd", "legal"]
    doc["apps"]["pages"][0]["visible_to"] = ["bd", "*", "bd"]
    section(doc, "start")["visible_to"] = ["bd", "bd"]
    assert validate(doc) == []
    wf = WorkflowV1.model_validate(doc)
    assert wf.apps.nav[0].visible_to == ["bd", "legal"]
    assert wf.apps.pages[0].visible_to == ["bd", "*"]
    assert wf.forms["start"].sections[0].visible_to == ["bd"]


# ── #510: roles in an audience, and a role's own reach ──


def test_a_role_entry_admits_its_holders_only() -> None:
    assert audience.role_of("role:business_admin") == "business_admin"
    assert audience.role_of("role:2") is None and audience.role_of("legal") is None
    assert audience.admits(["role:observer"], {}, {"observer"})
    assert not audience.admits(["role:observer"], {"legal": 5}, {"cfo"})
    assert audience.admits(["legal:2", "role:observer"], {"legal": 2})
    with pytest.raises(ValueError, match="names a role"):
        audience.parse("role:observer")


def with_roles(doc: dict[str, Any]) -> dict[str, Any]:
    doc["org"]["roles"] = [
        {"key": "observer", "name": "Observer", "sees": "all", "read_only": True},
        {
            "key": "admin",
            "name": "Business admin",
            "sees": {"when": {"field": "site_name", "op": "is_set"}},
            "may": ["hold"],
        },
    ]
    return doc


def test_pages_menu_items_and_kpis_may_show_to_a_role(minimal: dict[str, Any]) -> None:
    with_roles(minimal)
    minimal["apps"] = {
        "pages": [{"key": "home", "layout": "standard", "visible_to": ["role:admin"]}],
        "nav": [{"page": "home", "label": "Home", "visible_to": ["role:observer", "role:nobody"]}],
    }
    errors = {e.path: e.message for e in validate(minimal)}
    assert errors == {"apps.nav[0].visible_to[1]": "role 'nobody' is not in org.roles"}


def test_a_section_names_departments_not_roles(minimal: dict[str, Any]) -> None:
    with_roles(minimal)
    minimal["forms"]["site_start"]["sections"][0]["visible_to"] = ["bd", "role:observer"]
    errors = {e.path: e.message for e in validate(minimal)}
    assert errors["forms.site_start.sections[0].visible_to[1]"] == (
        "a section's audience names departments, not roles"
    )


def test_a_read_only_role_does_nothing(minimal: dict[str, Any]) -> None:
    with_roles(minimal)
    minimal["org"]["roles"][0]["may"] = ["withdraw"]
    minimal["flows"][0]["start"]["performers"] = [{"role": "observer"}]
    errors = {e.path: e.message for e in validate(minimal)}
    assert errors["org.roles[0].may"] == "a read-only role may do nothing"
    assert errors["flows[0].start.performers[0]"] == (
        "role 'observer' is read-only: its holders only look"
    )


def test_a_read_only_role_approves_nothing(minimal: dict[str, Any]) -> None:
    with_roles(minimal)
    task = minimal["flows"][0]["stages"][0]["tasks"][0]
    task["approval"] = {"chain": [{"approver": {"role": "observer"}}]}
    errors = {e.path: e.message for e in validate(minimal)}
    [message] = [m for path, m in errors.items() if ".approval.chain[0]" in path]
    assert message == "role 'observer' is read-only: its holders only look"


def test_what_a_role_sees_is_checked(minimal: dict[str, Any]) -> None:
    with_roles(minimal)
    minimal["org"]["roles"][1]["sees"] = {"when": {"field": "nope", "op": "is_set"}}
    minimal["org"]["roles"].append(
        {"key": "west", "name": "W", "sees": {"region_from": "site_name"}}
    )
    minimal["org"]["roles"].append(
        {"key": "late", "name": "L", "sees": {"when": {"stage": "x", "is": "completed"}}}
    )
    errors = {e.path: e.message for e in validate(minimal)}
    assert errors["org.roles[1].sees.when.field"] == "unknown field 'nope'"
    assert errors["org.roles[2].sees.region_from"].startswith("Set regions first")
    assert errors["org.roles[3].sees.when"] == (
        "a role sees by fields only: no outcome, initiator or stage"
    )


def test_roles_with_reach_validate(minimal: dict[str, Any]) -> None:
    assert validate(with_roles(minimal)) == []
