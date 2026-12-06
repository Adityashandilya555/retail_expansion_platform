import copy
from typing import Any

import pytest
from pydantic import ValidationError

from zm_schema import WorkflowV1, group_id, validate
from zm_schema.semantics import roles_used


def test_two_flows_are_valid(two_flows: dict[str, Any]) -> None:
    assert validate(two_flows) == []


def test_same_task_id_in_both_flows_fails_at_second_occurrence(two_flows: dict[str, Any]) -> None:
    two_flows["flows"][1]["stages"][0]["tasks"][0]["id"] = "bd_qualify"
    errors = validate(two_flows)
    assert [e.path for e in errors] == ["flows[1].stages[0].tasks[0].id"]


def test_all_errors_are_reported(minimal: dict[str, Any]) -> None:
    minimal["fields"]["Bad"] = {"type": "text", "label": "Bad"}
    minimal["flows"][0]["start"]["performers"][0]["department"] = "ops"
    minimal["apps"] = {"nav": [{"page": "x", "label": "X", "visible_to": ["nobody"]}]}
    paths = {e.path for e in validate(minimal)}
    assert paths == {
        "fields.Bad",
        "flows[0].start.performers[0].department",
        "apps.nav[0].page",
        "apps.nav[0].visible_to[0]",
    }


def test_constructing_an_invalid_model_raises(minimal: dict[str, Any]) -> None:
    minimal["flows"][0]["stages"][0]["tasks"][0]["show"] = ["monthly_rent"]
    with pytest.raises(ValidationError, match="not filled by an earlier step"):
        WorkflowV1.model_validate(minimal)


def _two_task_stage(minimal: dict[str, Any], *, parallel: bool) -> dict[str, Any]:
    doc = copy.deepcopy(minimal)
    stage = doc["flows"][0]["stages"][0]
    first = stage["tasks"][0]
    first.pop("show")
    second = {
        "id": "bd_review",
        "name": "Review",
        "performer": {"department": "bd", "level": 1},
        "show": ["monthly_rent"],
    }
    stage["tasks"] = (
        [{"key": "both", "lanes": [[first], [second]]}] if parallel else [first, second]
    )
    return doc


def test_show_from_earlier_task_in_same_stage(minimal: dict[str, Any]) -> None:
    assert validate(_two_task_stage(minimal, parallel=False)) == []


def test_show_from_parallel_sibling_is_not_earlier(minimal: dict[str, Any]) -> None:
    errors = validate(_two_task_stage(minimal, parallel=True))
    assert [e.path for e in errors] == ["flows[0].stages[0].tasks[0].lanes[1][0].show[0]"]


def test_show_from_start_form_and_ancestor_stage(two_flows: dict[str, Any]) -> None:
    # lg_dd shows monthly_rent (filled in bd_qualification) and site_name (start form)
    two_flows["flows"][0]["stages"][1]["tasks"][0]["show"] = ["monthly_rent", "site_name"]
    assert validate(two_flows) == []


def test_show_from_unrelated_stage_is_not_earlier(two_flows: dict[str, Any]) -> None:
    two_flows["flows"][0]["stages"][1]["after"] = []
    errors = validate(two_flows)
    assert [e.path for e in errors] == ["flows[0].stages[1].tasks[0].show[0]"]


def test_terminal_outcomes_and_routes_in_stage(minimal: dict[str, Any]) -> None:
    t = minimal["flows"][0]["stages"][0]["tasks"][0]
    t["outcomes"] = [
        {"id": "close", "label": "Close", "to": "@close"},
        {"id": "end", "label": "End", "to": "@end"},
    ]
    t["route"] = [
        {
            "when": {"field": "monthly_rent", "op": "gt", "value": 0},
            "to": "bd_qualify",
            "label": "Again",
        }
    ]
    assert validate(minimal) == []
    t["route"][0]["to"] = "@close"
    assert [e.path for e in validate(minimal)] == ["flows[0].stages[0].tasks[0].route[0].to"]


def test_two_outcomes_with_one_id_fail_at_the_second(minimal: dict[str, Any]) -> None:
    # both would compile to the same XOR condition, so the second could never be taken
    minimal["flows"][0]["stages"][0]["tasks"][0]["outcomes"] = [
        {"id": "done", "label": "Done", "to": "@end"},
        {"id": "done", "label": "Close", "to": "@close"},
    ]
    assert [(e.path, e.message) for e in validate(minimal)] == [
        ("flows[0].stages[0].tasks[0].outcomes[1].id", "duplicate outcome id 'done'")
    ]


def test_rule_and_section_levels_are_checked(minimal: dict[str, Any]) -> None:
    t = minimal["flows"][0]["stages"][0]["tasks"][0]
    t["skip_if"] = {"initiator_at_least": {"department": "bd", "level": 5}}
    section = minimal["forms"]["qualify"]["sections"][0]
    section["hidden_below_level"] = {"department": "legal", "level": 1}
    paths = [e.path for e in validate(minimal)]
    assert paths == [
        "forms.qualify.sections[0].hidden_below_level.department",
        "flows[0].stages[0].tasks[0].skip_if.initiator_at_least.level",
    ]


def test_duplicates_and_layout_checks(two_flows: dict[str, Any]) -> None:
    two_flows["org"]["departments"].append(copy.deepcopy(two_flows["org"]["departments"][0]))
    two_flows["flows"][1]["key"] = "site_launch"
    two_flows["flows"][0]["stages"][1]["key"] = "bd_qualification"
    two_flows["apps"]["pages"].append(
        {"key": "sites", "layout": "department", "department": "ops", "flow": "nope"}
    )
    two_flows["kpis"] = [
        {"key": "k", "label": "K", "type": "count", "from": "nope"},
        {"key": "k", "label": "K2", "type": "duration", "to": "legal_dd"},
    ]
    paths = {e.path for e in validate(two_flows)}
    assert {
        "org.departments[2].key",
        "flows[1].key",
        "flows[0].stages[1].key",
        "apps.pages[1].key",
        "apps.pages[1].department",
        "apps.pages[1].flow",
        "kpis[0].from",
        "kpis[1].key",
    } <= paths


SITE = {"key": "site", "layout": "case", "flow": "site_launch"}


def test_the_menu_cant_open_a_case_page(two_flows: dict[str, Any]) -> None:
    two_flows["apps"]["pages"].append(SITE)
    two_flows["apps"]["nav"].insert(0, {"page": "site", "label": "Site", "visible_to": ["*"]})
    assert [str(e) for e in validate(two_flows)] == [
        "apps.nav[0].page: page 'site' is a case page: it opens on a case, not from the menu"
    ]


def test_pages_need_a_menu(two_flows: dict[str, Any]) -> None:
    two_flows["apps"]["nav"] = []
    assert [str(e) for e in validate(two_flows)] == [
        "apps.nav: the app opens on the menu's first page, so pages need a menu"
    ]
    two_flows["apps"]["pages"] = []  # no pages: a draft whose screens aren't built yet
    assert validate(two_flows) == []


def test_a_flow_has_one_case_page(two_flows: dict[str, Any]) -> None:
    two_flows["apps"]["pages"] += [SITE, {**SITE, "key": "site_again"}]
    assert [str(e) for e in validate(two_flows)] == [
        "apps.pages[2].flow: page 'site_again': flow 'site_launch' already has case page 'site'"
    ]


def test_row_span_and_document_rule(minimal: dict[str, Any]) -> None:
    minimal["fields"]["loi"] = {"type": "document", "label": "LOI"}
    row = minimal["forms"]["qualify"]["sections"][0]["rows"][0]
    row.append({"field": "site_name", "span": 8})
    paths = [e.path for e in validate(minimal)]
    assert paths == ["fields.loi.document", "forms.qualify.sections[0].rows[0]"]


def test_approval_chain_and_parallel_approval(minimal: dict[str, Any]) -> None:
    t = minimal["flows"][0]["stages"][0]["tasks"][0]
    t["approval"] = {"chain": [{"approver": {"department": "legal", "level": 1}}]}
    assert [e.path for e in validate(minimal)] == [
        "flows[0].stages[0].tasks[0].approval.chain[0].approver.department"
    ]


def test_branch_target_inside_parallel_group(minimal: dict[str, Any]) -> None:
    stage = minimal["flows"][0]["stages"][0]
    first = stage["tasks"][0]
    first.pop("show")
    p1 = {"id": "p_one", "name": "One", "performer": {"initiator": True}}
    p2 = {"id": "p_two", "name": "Two", "performer": {"initiator": True}}
    first["outcomes"] = [{"id": "x", "label": "X", "to": "p_one"}]
    stage["tasks"] = [first, {"key": "both", "lanes": [[p1], [p2]]}]
    errors = validate(minimal)
    assert [e.path for e in errors] == ["flows[0].stages[0].tasks[0].outcomes[0].to"]
    assert "another lane or branch" in errors[0].message


def test_unknown_form_and_show_field(minimal: dict[str, Any]) -> None:
    t = minimal["flows"][0]["stages"][0]["tasks"][0]
    t["form"] = "missing"
    t["show"] = ["nope"]
    paths = [e.path for e in validate(minimal)]
    assert paths == ["flows[0].stages[0].tasks[0].form", "flows[0].stages[0].tasks[0].show[0]"]


def test_group_id() -> None:
    assert group_id("legal", 2) == "legal__L2"


def test_names_the_engine_evaluates_cannot_hold_an_expression(minimal: dict[str, Any]) -> None:
    # Operaton evaluates a user task's name, and approval task names embed department names (#213)
    minimal["flows"][0]["stages"][0]["tasks"][0]["name"] = "${1+1}"
    minimal["org"]["departments"][0]["name"] = "BD #{x}"
    minimal["org"]["departments"][0]["levels"][0]["name"] = "Exec ${y}"
    assert sorted(e.path for e in validate(minimal)) == [
        "flows[0].stages[0].tasks[0].name",
        "org.departments[0].levels[0].name",
        "org.departments[0].name",
    ]


def test_route_and_skip_rules_are_checked_at_their_path(minimal: dict[str, Any]) -> None:
    task = minimal["flows"][0]["stages"][0]["tasks"][0]
    task["skip_if"] = {"field": "x", "op": "is_set"}
    task["route"] = [{"when": {"field": "y", "op": "is_set"}, "to": "bd_qualify", "label": "Again"}]
    paths = [e.path for e in validate(minimal)]
    assert paths == [
        "flows[0].stages[0].tasks[0].skip_if.field",
        "flows[0].stages[0].tasks[0].route[0].when.field",
    ]


def _with_role(minimal: dict[str, Any]) -> dict[str, Any]:
    minimal["org"]["roles"] = [{"key": "cfo", "name": "CFO", "department": "bd"}]
    return minimal


def test_a_role_performer_must_name_a_role_of_the_org(minimal: dict[str, Any]) -> None:
    task = minimal["flows"][0]["stages"][0]["tasks"][0]
    task["performer"] = {"role": "cfo"}
    errors = validate(minimal)
    assert [(e.path, e.message) for e in errors] == [
        (
            "flows[0].stages[0].tasks[0].performer",
            "role 'cfo' is not in org.roles",
        )
    ]
    assert validate(_with_role(minimal)) == []


def test_role_keys_are_unique_lowercase_and_their_department_exists(
    minimal: dict[str, Any],
) -> None:
    minimal["org"]["roles"] = [
        {"key": "cfo", "name": "CFO"},
        {"key": "cfo", "name": "CFO again", "department": "nope"},
    ]
    assert {e.path for e in validate(minimal)} == {
        "org.roles[1].key",
        "org.roles[1].department",
    }
    minimal["org"]["roles"] = [{"key": "CFO", "name": "CFO"}]
    with pytest.raises(ValidationError):
        WorkflowV1.model_validate(minimal)


def test_roles_used_lists_task_and_starter_uses(minimal: dict[str, Any]) -> None:
    _with_role(minimal)
    flow = minimal["flows"][0]
    flow["start"]["performers"].append({"role": "cfo"})
    flow["stages"][0]["tasks"][0]["performer"] = {"role": "cfo"}
    wf = WorkflowV1.model_validate(minimal)
    assert roles_used(wf) == {"cfo": [f"start of {flow['key']}", "task bd_qualify"]}


def test_approval_steps_are_checked(minimal: dict[str, Any]) -> None:
    """#217: a relative approver needs a level above a starter; a field approver a user field
    filled by then; a step's `when` reads what was filled by the approved task or earlier."""
    minimal["org"]["departments"][0]["levels"].append({"n": 2, "name": "BD Manager"})
    minimal["fields"]["later"] = {"type": "user", "label": "Later"}
    t = minimal["flows"][0]["stages"][0]["tasks"][0]
    at = "flows[0].stages[0].tasks[0].approval.chain"
    t["approval"] = {
        "chain": [
            {"approver": {"relative": "initiator", "up": 1}},
            {"approver": {"relative": "initiator", "up": 2}},
            {"approver": {"from_field": "site_name"}},
            {"approver": {"from_field": "later"}},
            {
                "approver": {"department": "bd", "level": 2},
                "when": {"field": "later", "op": "is_set"},
            },
            {
                "approver": {"department": "bd", "level": 2},
                "when": {"field": "monthly_rent", "op": "gt", "value": 5},
            },
        ]
    }
    paths = sorted(e.path for e in validate(minimal))
    assert paths == [
        f"{at}[1].approver.up",
        f"{at}[2].approver.from_field",
        f"{at}[3].approver.from_field",
        f"{at}[4].when.field",
    ]
    # the deploy gate checks only what the compiler needs: a field filled later reads null
    assert sorted(e.path for e in validate(minimal, rules=False)) == [
        f"{at}[1].approver.up",
        f"{at}[2].approver.from_field",
    ]
