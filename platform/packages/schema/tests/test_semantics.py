import copy
import json
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from zm_schema import WorkflowV1, group_id, validate
from zm_schema.approvals import task_sla
from zm_schema.models import Backdrop, Sla, Task
from zm_schema.semantics import breaches, roles_used, sla_at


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
            "outcome": "end",
        }
    ]
    assert validate(minimal) == []
    t["route"][0]["to"] = "@later"
    assert [e.path for e in validate(minimal)] == ["flows[0].stages[0].tasks[0].route[0].to"]


@pytest.mark.parametrize("to", ["@reject", "@close", "@end"])
def test_a_route_goes_to_a_buttons_endings(minimal: dict[str, Any], to: str) -> None:
    """Issue 495; its own status only where it ends the case, from the flow's `statuses`."""
    flow = minimal["flows"][0]
    flow["statuses"] = [{"key": "small", "label": "Too small"}]
    t = flow["stages"][0]["tasks"][0]
    low = {"when": {"field": "monthly_rent", "op": "lt", "value": 30}, "to": to, "label": "Low"}
    t["route"] = [low]
    assert validate(minimal) == []
    at = "flows[0].stages[0].tasks[0].route[0].sets_status"
    low["sets_status"] = "small"
    assert [e.path for e in validate(minimal)] == ([at] if to == "@end" else [])
    low["sets_status"] = "gone"
    assert at in [e.path for e in validate(minimal)]


def test_a_route_in_a_lane_cant_end_the_stage(minimal: dict[str, Any]) -> None:
    """Issue 495: as a button there; it can end the case."""
    stage = minimal["flows"][0]["stages"][0]
    t = stage["tasks"][0]
    low = {"when": {"field": "monthly_rent", "op": "lt", "value": 30}, "to": "@end", "label": "Low"}
    t["route"] = [low]
    beside = {"id": "beside", "name": "Beside", "performer": t["performer"]}
    stage["tasks"] = [{"key": "both", "lanes": [[t], [beside]]}, *stage["tasks"][1:]]
    [error] = validate(minimal)
    assert error.path.endswith("route[0].to") and "can't end the stage" in error.message
    low["to"] = "@reject"
    assert validate(minimal) == []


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


def test_repair_by_names_levels_or_roles_of_the_org(minimal: dict[str, Any]) -> None:
    """#511: repair_by takes the entries the other policies take, checked like them."""
    flow = minimal["flows"][0]
    flow["repair_by"] = [{"role": "cfo"}, {"department": "nope", "level": 1}]
    found = [(e.path, e.message) for e in validate(minimal)]
    assert ("flows[0].repair_by[0]", "role 'cfo' is not in org.roles") in found
    assert ("flows[0].repair_by[1].department", "unknown department 'nope'") in found
    flow["repair_by"] = [{"role": "cfo"}, {"department": "bd", "level": 1}]
    assert validate(_with_role(minimal)) == []


def test_correct_by_names_who_may_correct_which_fields(minimal: dict[str, Any]) -> None:
    """Issue 476: each entry reaches every field, or `only` those of a field, a form or a
    department that a form of the flow holds; a name that reaches none is an error."""
    flow = _with_role(minimal)["flows"][0]
    minimal["org"]["departments"].append(
        {"key": "legal", "name": "Legal", "levels": [{"n": 1, "name": "Legal"}]}
    )
    minimal["fields"]["unused"] = {"type": "text", "label": "Unused"}
    flow["correct_by"] = [
        {"role": "cfo"},
        {"role": "cfo", "only": {"fields": ["monthly_rent"], "forms": ["site_start"]}},
        {"department": "bd", "level": 1, "only": {"departments": ["bd"]}},
    ]
    assert validate(minimal) == []
    flow["correct_by"] = [
        {"role": "nobody"},
        {"department": "nope", "level": 1},
        {"role": "cfo", "only": {}},
        {"role": "cfo", "only": {"fields": ["monthly_rent", "unused"], "forms": ["nope"]}},
        {"role": "cfo", "only": {"departments": ["legal"]}},
    ]
    at = "flows[0].correct_by"
    assert {e.path for e in validate(minimal)} == {
        f"{at}[0]",
        f"{at}[1].department",
        f"{at}[2].only",
        f"{at}[3].only.fields[1]",
        f"{at}[3].only.forms[0]",
        f"{at}[4].only.departments[0]",
    }


def test_the_step_policy_names_who_may_act_and_where(minimal: dict[str, Any]) -> None:
    """Issue 501: levels and roles that exist and may act, rules over fields, and exceptions for
    a stage or a step of the flow, each once."""
    flow, stage = minimal["flows"][0], minimal["flows"][0]["stages"][0]
    task = stage["tasks"][0]["id"]
    minimal["fields"]["amount"] = {"type": "currency", "label": "Amount"}
    big = {"field": "amount", "op": "gt", "value": 1000000}
    _with_role(minimal)["org"]["roles"].append(
        {"key": "observer", "name": "Observer", "read_only": True}
    )
    flow["reassign"] = {
        "by": [{"role": "cfo", "when": big}, {"department": "bd", "level": 1}],
        "exceptions": [
            {"stage": stage["key"], "by": "same_or_above"},
            {"stage": stage["key"], "only": "work", "by": [{"role": "cfo"}]},
            {"step": task, "by": [{"role": "cfo", "when": big}]},
            {"only": "approvals", "by": [{"role": "cfo"}]},
        ],
    }
    assert validate(minimal) == []
    flow["reassign"] = {
        "by": [
            {"role": "observer"},
            {"role": "nobody"},
            {"department": "nope", "level": 1},
            {"role": "cfo", "when": {"field": "gone", "op": "eq", "value": "x"}},
            {"role": "cfo", "when": {"outcome": {"task": task, "is": "approve"}}},
        ],
        "exceptions": [
            {"by": "level_above"},
            {"stage": "nope", "by": "level_above"},
            {"step": "nope", "by": [{"role": "observer"}]},
            {"stage": stage["key"], "step": task, "by": "level_above"},
            {"step": task, "only": "approvals", "by": "level_above"},
            {"stage": stage["key"], "by": "level_above"},
            {"stage": stage["key"], "by": "same_or_above"},
        ],
    }
    at = "flows[0].reassign"
    assert {e.path for e in validate(minimal)} == {
        f"{at}.by[0]",  # read-only: its holders only look
        f"{at}.by[1]",
        f"{at}.by[2].department",
        f"{at}.by[3].when.field",
        f"{at}.by[4].when",
        f"{at}.exceptions[0]",
        f"{at}.exceptions[1].stage",
        f"{at}.exceptions[2].step",
        f"{at}.exceptions[2].by[0]",
        f"{at}.exceptions[3].stage",
        f"{at}.exceptions[4].only",
        f"{at}.exceptions[6]",
    }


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


def _with_start_case(doc: dict[str, Any], at: int = 1, **start_case: Any) -> dict[str, Any]:
    spec = {"flow": "store_closure", "map": {"site_name": "site_name"}, "wait": False}
    step = {"id": "open_closure", "name": "Open a closure", "start_case": {**spec, **start_case}}
    doc["flows"][0]["stages"][0]["tasks"].insert(at, step)
    return doc


def test_start_case_step_flow_and_map_must_exist(two_flows: dict[str, Any]) -> None:
    assert validate(_with_start_case(copy.deepcopy(two_flows))) == []
    at = "flows[0].stages[0].tasks[1].start_case"

    def paths(**kw: Any) -> list[str]:
        return [e.path for e in validate(_with_start_case(copy.deepcopy(two_flows), **kw))]

    assert paths(flow="nope") == [f"{at}.flow"]
    assert paths(flow="site_launch") == [f"{at}.flow"]  # its own flow
    assert paths(map={"site_name": "site_name", "ghost": "site_name"}) == [f"{at}.map.ghost"]
    # a value filled only after the step (monthly_rent is bd_qualify's form) is not available
    doc = _with_start_case(copy.deepcopy(two_flows), at=0, map={"site_name": "monthly_rent"})
    assert [e.path for e in validate(doc)] == [
        "flows[0].stages[0].tasks[0].start_case.map.site_name"
    ]
    assert paths(map={"site_name": "unknown_field"}) == [f"{at}.map.site_name"]


def test_start_case_must_map_every_required_start_field(two_flows: dict[str, Any]) -> None:
    errors = validate(_with_start_case(copy.deepcopy(two_flows), map={}))
    assert [e.path for e in errors] == ["flows[0].stages[0].tasks[1].start_case.map"]
    assert "site_name" in errors[0].message


def test_start_case_step_id_is_unique_with_the_task_ids(two_flows: dict[str, Any]) -> None:
    doc = _with_start_case(copy.deepcopy(two_flows))
    doc["flows"][0]["stages"][0]["tasks"][1]["id"] = "bd_qualify"
    assert [e.path for e in validate(doc)] == ["flows[0].stages[0].tasks[1].id"]


def test_start_case_step_id_is_not_a_stage_key(two_flows: dict[str, Any]) -> None:
    """#216 with #223: a stage sets `<stage>_result` and a waiting step `<step>_result`."""
    doc = _with_start_case(copy.deepcopy(two_flows))
    doc["flows"][0]["stages"][0]["tasks"][1]["id"] = "legal_dd"
    assert [e.path for e in validate(doc)] == ["flows[0].stages[0].tasks[1].id"]


def test_start_case_refuses_a_document_field_on_either_side(two_flows: dict[str, Any]) -> None:
    two_flows["fields"]["scan"] = {
        "type": "document",
        "label": "Scan",
        "document": {"accept": ["pdf"], "max_mb": 5},
    }
    msg = "A document can't be copied into another case"
    for key, value in (("site_name", "scan"), ("scan", "site_name")):
        doc = _with_start_case(copy.deepcopy(two_flows), map={"site_name": "site_name", key: value})
        if key == "scan":  # the child's start form must have the document field to be a target
            doc["forms"]["site_start"]["sections"][0]["rows"].append([{"field": "scan"}])
        errors = [e for e in validate(doc) if e.message == msg]
        assert [e.path for e in errors] == [f"flows[0].stages[0].tasks[1].start_case.map.{key}"]


def _step_in_subflow(doc: dict[str, Any]) -> dict[str, Any]:
    """A sub-flow `prep` whose step maps `monthly_rent`, used by both flows: bd_qualify fills
    it before the use in site_launch; store_closure fills nothing."""
    step = {
        "id": "open_closure",
        "name": "Open a closure",
        "start_case": {"flow": "store_closure", "map": {"site_name": "monthly_rent"}},
    }
    doc["subflows"] = {
        "prep": {
            "name": "Prep",
            "stages": [{"key": "pr", "name": "Pr", "department": "bd", "tasks": [step]}],
        }
    }
    doc["flows"][0]["stages"].append(
        {"use": "prep", "key": "prep_use", "after": ["bd_qualification"]}
    )
    return doc


def test_start_case_in_a_subflow_is_checked_for_each_calling_flow(
    two_flows: dict[str, Any],
) -> None:
    doc = _step_in_subflow(copy.deepcopy(two_flows))
    assert validate(doc) == []  # the one caller fills monthly_rent before the use
    doc["flows"][1]["stages"].append({"use": "prep", "key": "prep_use2", "after": []})
    step = doc["subflows"]["prep"]["stages"][0]["tasks"][0]
    step["start_case"]["limit"] = 1  # store_closure now opens itself (issue 487)
    errors = validate(doc)
    assert [e.path for e in errors] == ["subflows.prep.stages[0].tasks[0].start_case.map.site_name"]
    assert "store_closure" in errors[0].message and "monthly_rent" in errors[0].message


def _skip_on_step(doc: dict[str, Any], result: str = "rejected") -> dict[str, Any]:
    """The step (waiting, first of BD qualification) and a later stage's task skipped on it."""
    doc["flows"][0]["stages"][1]["tasks"][0]["skip_if"] = {
        "outcome": {"task": "open_closure", "is": result}
    }
    return doc


def test_outcome_rule_reads_a_waiting_steps_result(two_flows: dict[str, Any]) -> None:
    doc = _with_start_case(copy.deepcopy(two_flows), wait=True)
    for result in ("completed", "rejected", "withdrawn"):
        assert validate(_skip_on_step(copy.deepcopy(doc), result)) == []
    errors = validate(_skip_on_step(copy.deepcopy(doc), "approved"))
    assert [e.path for e in errors] == ["flows[0].stages[1].tasks[0].skip_if.outcome.is"]
    # a step of the same stage that comes after the rule's task isn't decided yet
    late = _with_start_case(copy.deepcopy(two_flows), at=1, wait=True)
    late["flows"][0]["stages"][0]["tasks"][0]["skip_if"] = {
        "outcome": {"task": "open_closure", "is": "rejected"}
    }
    assert [e.path for e in validate(late)] == ["flows[0].stages[0].tasks[0].skip_if.outcome.task"]


def test_outcome_rule_on_a_step_that_does_not_wait_is_refused(two_flows: dict[str, Any]) -> None:
    doc = _skip_on_step(_with_start_case(copy.deepcopy(two_flows), wait=False))
    errors = validate(doc)
    assert [(e.path, e.message) for e in errors] == [
        (
            "flows[0].stages[1].tasks[0].skip_if.outcome.task",
            "Step 'open_closure' doesn't wait, so it has no result",
        )
    ]


def _ring(doc: dict[str, Any], **step: Any) -> dict[str, Any]:
    """site_launch opens a store_closure, which opens a site_launch (issue 487)."""
    doc = _with_start_case(copy.deepcopy(doc))
    spec = {"flow": "site_launch", "map": {"site_name": "site_name"}, **step}
    back = {"id": "open_site", "name": "Open a site", "start_case": spec}
    doc["flows"][1]["stages"][0]["tasks"].append(back)
    return doc


def test_flows_that_open_each_other_need_a_limit(two_flows: dict[str, Any]) -> None:
    out = "flows[0].stages[0].tasks[1].start_case.flow"
    closing = len(two_flows["flows"][1]["stages"][0]["tasks"])
    home = f"flows[1].stages[0].tasks[{closing}].start_case.flow"
    errors = validate(_ring(two_flows))
    assert [e.path for e in errors] == [out, home]
    assert all("limit" in e.message for e in errors)
    assert validate(_ring(two_flows), rules=False) == []  # a published one still deploys
    assert validate(_ring(two_flows, limit=3)) == []  # one of them is enough
    assert [e.path for e in validate(_ring(two_flows, limit=0))] == [
        home.replace(".flow", ".limit")
    ]


def test_a_sub_flow_that_opens_a_flow_using_it_is_a_loop(two_flows: dict[str, Any]) -> None:
    doc = _step_in_subflow(copy.deepcopy(two_flows))
    step = doc["subflows"]["prep"]["stages"][0]["tasks"][0]
    step["start_case"]["flow"] = "site_launch"
    assert [e.path for e in validate(doc)] == ["subflows.prep.stages[0].tasks[0].start_case.flow"]
    step["start_case"]["limit"] = 2
    assert validate(doc) == []


def test_a_schedule_per_case_can_close_the_loop(two_flows: dict[str, Any]) -> None:
    doc = copy.deepcopy(two_flows)
    doc["fields"]["site_name"]["required"] = False
    doc["flows"][1]["schedule"] = {"every": "P3M", "for_each": {"flow": "store_closure"}}
    at = "flows[1].schedule.for_each.flow"
    assert [e.path for e in validate(doc)] == [at]  # each period doubles them
    doc = _ring(doc)
    del doc["flows"][0]["stages"][0]["tasks"][1]  # only the way back is a step
    doc["flows"][1]["schedule"]["for_each"]["flow"] = "site_launch"
    paths = [e.path for e in validate(doc)]
    assert at in paths and any(p.endswith("start_case.flow") for p in paths)
    doc["flows"][1]["stages"][0]["tasks"][-1]["start_case"]["limit"] = 3
    assert validate(doc) == []


def test_a_date_rule_that_copies_its_date_to_the_next_case_is_a_loop(
    two_flows: dict[str, Any],
) -> None:
    """The copy is due at once, and opens the next. A new date each time is a renewal."""
    rule = {"flow": "store_closure", "copy_fields": ["contract_end"]}
    doc = _with_date_rule(copy.deepcopy(two_flows), **rule)
    doc["flows"][1]["start"]["form"] = "closure_start"
    rows = [[{"field": "site_name"}], [{"field": "contract_end"}]]
    form = {"sections": [{"key": "s", "title": "S", "rows": rows}]}
    doc["forms"]["closure_start"] = form
    assert [e.path for e in validate(doc)] == ["date_rules[0].start_flow"]
    doc["date_rules"][0]["copy_fields"] = ["site_name"]
    assert validate(doc) == []


def test_a_date_that_comes_back_another_way_is_a_loop(two_flows: dict[str, Any]) -> None:
    """Greptile and Codex on #612: the date rule opens a closure with its date; a schedule, or a
    step that gives it another name, brings the date back to a site."""
    doc = _with_date_rule(copy.deepcopy(two_flows), copy_fields=["contract_end"])
    for s in doc["flows"][0]["stages"]:  # a schedule opens it: it has no initiator
        for t in s["tasks"]:
            t["performer"] = {"department": "bd", "level": 1}
    doc["fields"]["old_end"] = {"type": "date", "label": "Old end"}
    for name in ("site_start", "closure_start"):
        rows = [[{"field": f}] for f in ("site_name", "contract_end", "old_end")]
        doc["forms"][name] = {"sections": [{"key": "s", "title": "S", "rows": rows}]}
    for flow, form in zip(doc["flows"], ("site_start", "closure_start"), strict=True):
        flow["start"]["form"] = form
    at = "date_rules[0].start_flow"
    assert validate(doc) == []

    by_schedule = copy.deepcopy(doc)
    sched = {"every": "P1M", "for_each": {"flow": "store_closure", "status": "any"}}
    by_schedule["flows"][0]["schedule"] = {**sched, "copy_fields": ["contract_end"]}
    assert at in [e.path for e in validate(by_schedule)]
    by_schedule["flows"][0]["schedule"]["copy_fields"] = ["old_end"]
    assert validate(by_schedule) == []  # a site without the date: someone fills in a new one

    spec = {"flow": "site_launch", "map": {"old_end": "contract_end"}}
    step = {"id": "open_site", "name": "Open a site", "start_case": spec}
    doc["flows"][1]["stages"][0]["tasks"].append(step)
    assert validate(doc) == []  # no rule watches the name it comes back under
    both = {**doc["date_rules"][0], "key": "again", "field": "old_end"}
    doc["date_rules"].append({**both, "copy_fields": ["old_end"]})
    assert validate(doc) == []  # `old_end` opens a closure without the `contract_end` it maps
    spec["map"] = {"old_end": "contract_end", "contract_end": "old_end"}
    paths = [e.path for e in validate(doc)]
    assert paths == [at, "date_rules[1].start_flow"]  # the two rules take turns


def _date_ring(doc: dict[str, Any], *offsets: str) -> dict[str, Any]:
    """Date rules that hand on the date they watch, from flow to flow and back to the first."""
    doc = _with_date_rule(copy.deepcopy(doc))
    rows = [[{"field": f}] for f in ("site_name", "contract_end")]
    doc["forms"]["dated"] = {"sections": [{"key": "s", "title": "S", "rows": rows}]}
    closure = doc["flows"][1] | {"start": {**doc["flows"][1]["start"], "form": "dated"}}
    doc["flows"], doc["apps"] = [], {}
    for i in range(len(offsets)):
        flow = json.loads(json.dumps(closure).replace('"id": "', f'"id": "f{i}_'))
        doc["flows"].append(flow | {"key": f"f{i}", "name": f"F{i}"})
    doc["date_rules"] = [
        {"key": f"r{i}", "flow": f"f{i}", "field": "contract_end", "offset": x,
         "start_flow": f"f{(i + 1) % len(offsets)}", "copy_fields": ["contract_end"]}
        for i, x in enumerate(offsets)
    ]  # fmt: skip
    return doc


@pytest.mark.parametrize(
    ("offsets", "endless"),
    [
        (["P0D"], True),
        (["P1Y"], True),  # by itself it is always due again
        (["P0D", "P0D"], True),
        (["P0D", "P29D"], True),
        (["P0D", "P30D"], False),
        (["P0D", "P1M"], True),  # 28 days from a day in February
        (["P0D", "P1Y"], False),
        (["P1Y", "P0D"], False),
        (["P1Y", "P12M"], True),
        (["P11M", "P1Y"], True),
        (["P1Y", "P365D"], True),
        (["-P30D", "P0D"], False),
        (["-P30D", "-P1D"], True),
        (["-P1M", "P2D"], False),  # from 1 March: 30 days, never fewer
        (["-P1M", "P1D"], True),
        (["-P15D", "P15D"], False),
        (["P0D", "P20D", "P40D"], False),  # each two are near, not all three
        (["P0D", "P10D", "P20D"], True),
        (["P7999Y", "P7998Y"], False),  # from 2000: in the calendar's last month
        (["P7999Y", "P7999Y"], True),
        (["P0D", "P9999Y"], False),  # past the calendar's end: never due
    ],
)
def test_date_rules_too_far_apart_to_be_due_together_are_no_loop(
    two_flows: dict[str, Any], offsets: list[str], endless: bool
) -> None:
    """Greptile on #612: the worker skips what fell due 30 days ago, so the first is over once the
    last is due."""
    paths = [e.path for e in validate(_date_ring(two_flows, *offsets))]
    assert paths == ([f"date_rules[{i}].start_flow" for i in range(len(offsets))] * endless)


def test_a_ring_of_near_date_rules_inside_a_wider_one_is_a_loop(two_flows: dict[str, Any]) -> None:
    doc = _date_ring(two_flows, "P0D", "P5D", "P1Y")
    assert validate(doc) == []
    doc["date_rules"].append({**doc["date_rules"][1], "key": "back", "start_flow": "f0"})
    assert [e.path for e in validate(doc)] == [
        "date_rules[0].start_flow",
        "date_rules[3].start_flow",
    ]


def test_rules_on_two_dates_are_not_told_apart_by_their_offsets(two_flows: dict[str, Any]) -> None:
    """One date may well be a year before the other: both rules are then due on the same day."""
    doc = _date_ring(two_flows, "P0D", "P1Y")
    doc["fields"]["old_end"] = {"type": "date", "label": "Old end"}
    doc["forms"]["dated"]["sections"][0]["rows"].append([{"field": "old_end"}])
    for rule in doc["date_rules"]:
        rule["copy_fields"] = ["contract_end", "old_end"]
    assert validate(doc) == []
    doc["date_rules"][1]["field"] = "old_end"
    assert len(validate(doc)) == 2
    # but each date's own rules must be near
    copied = ["contract_end", "old_end"]
    rules = _date_ring(two_flows, "P0D", "P0D", "P1Y", "P1Y")
    doc["flows"], doc["date_rules"] = rules["flows"], rules["date_rules"]
    for i, rule in enumerate(doc["date_rules"]):
        rule |= {"copy_fields": copied, "field": copied[i % 2]}
    assert validate(doc) == []
    doc["date_rules"][2]["offset"] = doc["date_rules"][3]["offset"] = "P3W"
    assert len(validate(doc)) == 4


def test_a_step_on_the_way_keeps_the_dates_apart(two_flows: dict[str, Any]) -> None:
    """The date a step hands on is still the first one, whatever its name."""
    doc = _date_ring(two_flows, "P0D", "P1Y", "P0D")
    doc["date_rules"].pop()
    spec = {"flow": "f0", "map": {"contract_end": "contract_end"}}
    step = {"id": "again", "name": "Again", "start_case": spec}
    doc["flows"][2]["stages"][0]["tasks"].append(step)
    assert validate(doc) == []
    doc["date_rules"][1]["offset"] = "P29D"
    assert len(validate(doc)) == 2


def _with_date_rule(doc: dict[str, Any], **rule: Any) -> dict[str, Any]:
    """`contract_end` (a date) is filled by site_launch's qualify form; a renewal opens one"""
    doc["fields"]["contract_end"] = {"type": "date", "label": "Contract end"}
    doc["fields"]["site_name"]["required"] = False
    doc["forms"]["qualify"]["sections"][0]["rows"].append([{"field": "contract_end"}])
    spec = {
        "key": "renewal",
        "flow": "site_launch",
        "field": "contract_end",
        "offset": "-P30D",
        "start_flow": "store_closure",
    }
    doc["date_rules"] = [{**spec, **rule}]
    return doc


def test_date_rule_field_must_be_a_date_of_its_flow(two_flows: dict[str, Any]) -> None:
    assert validate(_with_date_rule(copy.deepcopy(two_flows))) == []

    def paths(**rule: Any) -> list[str]:
        return [e.path for e in validate(_with_date_rule(copy.deepcopy(two_flows), **rule))]

    assert paths(field="site_name") == ["date_rules[0].field"]  # not a date
    assert paths(field="ghost") == ["date_rules[0].field"]
    assert paths(flow="store_closure") == ["date_rules[0].field"]  # a date, but not filled there
    assert paths(flow="nope") == ["date_rules[0].flow"]
    assert paths(start_flow="nope") == ["date_rules[0].start_flow"]
    assert paths(offset="30 days") == ["date_rules[0].offset"]
    assert paths(offset="P1M2D") == ["date_rules[0].offset"]  # one unit only
    assert paths(copy_fields=["contract_end"]) == ["date_rules[0].copy_fields[0]"]  # not in both
    assert paths(copy_fields=["site_name"]) == []


def test_copy_fields_must_be_on_the_destination_s_start_form(two_flows: dict[str, Any]) -> None:
    # monthly_rent is on a step form of both flows, but not on store_closure's start form
    doc = _with_date_rule(copy.deepcopy(two_flows), copy_fields=["monthly_rent", "site_name"])
    doc["flows"][1]["stages"][0]["tasks"][0]["form"] = "qualify"
    errors = validate(doc)
    assert [(e.path, e.message) for e in errors] == [
        ("date_rules[0].copy_fields[0]", "'monthly_rent' isn't on store_closure's start form")
    ]
    doc["date_rules"][0]["copy_fields"] = ["site_name"]
    assert validate(doc) == []


def test_a_child_start_form_s_required_fields_must_be_copied(two_flows: dict[str, Any]) -> None:
    doc = _with_date_rule(copy.deepcopy(two_flows))
    doc["fields"]["site_name"]["required"] = True
    assert [e.path for e in validate(doc)] == ["date_rules[0].copy_fields"]
    doc["date_rules"][0]["copy_fields"] = ["site_name"]
    assert validate(doc) == []


def test_automatic_flow_cannot_give_a_step_to_the_initiator(two_flows: dict[str, Any]) -> None:
    # site_launch's first step is the initiator's: the system user can't sign in to do it
    doc = _with_date_rule(copy.deepcopy(two_flows), start_flow="site_launch", flow="store_closure")
    doc["forms"]["site_start"]["sections"][0]["rows"].append([{"field": "contract_end"}])
    errors = validate(doc)
    assert [(e.path, e.message) for e in errors] == [
        (
            "date_rules[0].start_flow",
            "A flow started automatically can't give a step to its initiator",
        )
    ]
    sched = copy.deepcopy(two_flows)
    sched["fields"]["site_name"]["required"] = False
    sched["flows"][0]["schedule"] = {"every": "P1M"}
    assert [e.path for e in validate(sched)] == ["flows[0].schedule"]
    sched["flows"][0]["schedule"] = {"every": "P1M", "starts": "2026-01-01"}
    sched["flows"][1]["schedule"] = {"every": "P3M", "for_each": {"flow": "site_launch"}}
    assert [e.path for e in validate(sched)] == ["flows[0].schedule"]
    sched["flows"][0].pop("schedule")
    assert validate(sched) == []
    sched["flows"][1]["schedule"] = {"every": "P3M", "for_each": {"flow": "nope"}}
    assert [e.path for e in validate(sched)] == ["flows[1].schedule.for_each.flow"]
    sched["flows"][1]["schedule"] = {"every": "weekly"}
    assert [e.path for e in validate(sched)] == ["flows[1].schedule.every"]
    for every in ("-P1M", "P0D"):  # a schedule moves forward
        sched["flows"][1]["schedule"] = {"every": every}
        assert [e.path for e in validate(sched)] == ["flows[1].schedule.every"]


def test_add_period_clamps_to_month_end() -> None:
    from datetime import date

    from zm_schema.semantics import add_period, calendar_period

    assert add_period(date(2026, 1, 31), calendar_period("P1M")) == date(2026, 2, 28)
    assert add_period(date(2028, 1, 31), calendar_period("P1M")) == date(2028, 2, 29)
    assert add_period(date(2028, 2, 29), calendar_period("P1Y")) == date(2029, 2, 28)
    assert add_period(date(2026, 3, 31), calendar_period("-P1M")) == date(2026, 2, 28)
    assert add_period(date(2026, 3, 1), calendar_period("-P30D")) == date(2026, 1, 30)
    assert add_period(date(2026, 3, 1), calendar_period("P2W")) == date(2026, 3, 15)
    assert add_period(date(2026, 3, 1), calendar_period("P0D")) == date(2026, 3, 1)
    for bad in ("", "P", "P1M2D", "1M", "PT5M", "P-1D", "P1.5D", "--P1D"):
        with pytest.raises(ValueError):
            calendar_period(bad)


# ── SLAs (#219) ──


def _task(minimal: dict[str, Any]) -> dict[str, Any]:
    return minimal["flows"][0]["stages"][0]["tasks"][0]


def _levelled(minimal: dict[str, Any]) -> dict[str, Any]:
    """bd_qualify done by bd L1; bd has levels 1 and 2; one date and one user field."""
    minimal["org"]["departments"][0]["levels"].append({"n": 2, "name": "BD Manager"})
    minimal["fields"]["visit"] = {"type": "date", "label": "Visit"}
    minimal["fields"]["owner"] = {"type": "user", "label": "Owner", "required": True}
    rows = minimal["forms"]["site_start"]["sections"][0]["rows"]
    rows += [[{"field": "owner"}], [{"field": "visit"}]]
    _task(minimal)["performer"] = {"department": "bd", "level": 1}
    return minimal


def test_sla_durations_reject_months_and_years(minimal: dict[str, Any]) -> None:
    sla = _task(minimal)["sla"] = {"due": "P2D", "remind": ["PT4H"]}
    assert validate(minimal) == []
    for bad in ("P1M", "P1Y", "P", "PT", "2D", "P1DT"):
        sla["due"] = bad
        assert validate(minimal), bad


def test_next_level_past_the_top_is_an_error(minimal: dict[str, Any]) -> None:
    _levelled(minimal)
    t = _task(minimal)
    t["sla"] = {"due": "P1D", "escalate": [{"after": "P1D", "to": "next_level"}]}
    assert validate(minimal) == []
    t["performer"] = {"department": "bd", "level": 2}
    assert [e.path for e in validate(minimal)] == ["flows[0].stages[0].tasks[0].sla.escalate[0].to"]
    t["performer"] = {"initiator": True}  # not a level performer
    assert len(validate(minimal)) == 1


def test_what_escalating_by_hand_does_needs_someone_to_escalate_to(minimal: dict[str, Any]) -> None:
    """Issue 506: alone, the setting would do nothing, without a word."""
    minimal["flows"][0]["escalate_action"] = "reassign"
    assert [e.path for e in validate(minimal)] == ["flows[0].escalate_action"]
    minimal["flows"][0]["escalate_to"] = ["next_level"]
    assert validate(minimal) == []


def test_who_gives_more_time_is_a_ladder_that_climbs(minimal: dict[str, Any]) -> None:
    """Issue 720."""
    _levelled(minimal)
    minimal["org"]["roles"] = [{"key": "cfo", "name": "CFO"}]
    flow, task = minimal["flows"][0], _task(minimal)
    good = {"rungs": [{"who": "level_above", "max_days": 3}, {"who": {"role": "cfo"}}]}
    flow["extend_by"] = good | {"exceptions": [{"step": task["id"], "rungs": good["rungs"]}]}
    flow["controls"] = {"hold": {"who": [{"initiator": True}], "extend_by": [{"role": "cfo"}]}}
    assert validate(minimal) == []

    def wrong(rungs: list[Any], exceptions: list[Any] | None = None) -> list[str]:
        flow["extend_by"] = {"rungs": rungs, "exceptions": exceptions or []}
        return [e.path for e in validate(minimal)]

    top, at = {"who": "top_level", "max_days": 3}, "flows[0].extend_by"
    assert wrong([{"who": "level_above"}, top]) == [f"{at}.rungs[0]"]  # the next is never asked
    assert wrong([{"who": "level_above", "max_days": 3}, top]) == [f"{at}.rungs[1].max_days"]
    assert wrong([{"who": {"role": "nobody"}}]) == [f"{at}.rungs[0].who"]
    assert wrong([top], [{"rungs": [top]}]) == [f"{at}.exceptions[0]"]
    assert wrong([top], [{"stage": "gone", "rungs": [top]}]) == [f"{at}.exceptions[0].stage"]
    twice = {"step": task["id"], "rungs": [top]}
    assert wrong([top], [twice, twice]) == [f"{at}.exceptions[1]"]
    flow["extend_by"] = None
    flow["controls"]["hold"]["extend_by"] = [{"role": "nobody"}]
    assert [e.path for e in validate(minimal)] == ["flows[0].controls.hold.extend_by[0]"]


def test_escalation_targets_and_due_field_must_exist(minimal: dict[str, Any]) -> None:
    _levelled(minimal)
    t = _task(minimal)
    t["sla"] = {
        "due": {"field": "owner"},
        "escalate": [
            {"after": "P1D", "to": {"role": "cfo"}},
            {"after": "P1D", "to": {"from_field": "visit"}},
            {"after": "P1D", "to": {"department": "bd", "level": 3}},
            {"after": "P1D", "to": "initiator"},
        ],
    }
    base = "flows[0].stages[0].tasks[0].sla"
    assert [e.path for e in validate(minimal)] == [
        f"{base}.due.field",
        f"{base}.escalate[0].to",
        f"{base}.escalate[1].to.from_field",
        f"{base}.escalate[2].to.level",
    ]
    _with_role(minimal)
    t["sla"] = {
        "due": {"field": "visit"},
        "remind": ["P1D"],
        "escalate": [{"after": "P1D", "to": {"role": "cfo"}, "action": "reassign"}],
    }
    assert validate(minimal) == []
    t["sla"]["due"] = None
    assert [e.path for e in validate(minimal)] == [f"{base}.remind[0]", f"{base}.escalate[0]"]


def _due_on_visit(minimal: dict[str, Any]) -> list[str]:
    _task(minimal)["sla"] = {"due": {"field": "visit"}}
    return [f"{e.path}: {e.message}" for e in validate(minimal)]


def _visit_form(minimal: dict[str, Any], task_id: str) -> dict[str, Any]:
    """A task, done by the initiator, whose form collects `visit`."""
    minimal["forms"]["visit_form"] = {
        "sections": [{"key": "v", "title": "V", "rows": [[{"field": "visit"}]]}]
    }
    return {
        "id": task_id,
        "name": task_id,
        "performer": {"initiator": True},
        "form": "visit_form",
    }


def test_the_due_field_is_known_before_the_task_starts(minimal: dict[str, Any]) -> None:
    """The timers are set when the task is created: the date comes from the start form or
    from a task strictly before this one (#219)."""
    base = "flows[0].stages[0].tasks"
    tasks = minimal["flows"][0]["stages"][0]["tasks"]
    _levelled(minimal)
    assert _due_on_visit(minimal) == []  # on the start form

    start_rows = minimal["forms"]["site_start"]["sections"][0]["rows"]
    start_rows.pop()  # no longer on the start form
    # collected by the task's own form: too late
    minimal["forms"]["qualify"]["sections"][0]["rows"].append([{"field": "visit"}])
    (err,) = _due_on_visit(minimal)
    assert err.startswith(f"{base}[0].sla.due.field:")
    assert "'visit'" in err and "'bd_qualify'" in err
    minimal["forms"]["qualify"]["sections"][0]["rows"].pop()

    # collected by a later task: too late
    tasks.append(_visit_form(minimal, "bd_later"))
    (err,) = _due_on_visit(minimal)
    assert err.startswith(f"{base}[0].sla.due.field:") and "'bd_qualify'" in err

    # collected by an earlier task: fine
    tasks.insert(0, _visit_form(minimal, "bd_early"))
    tasks.pop()
    assert tasks[1]["id"] == "bd_qualify" and tasks[1]["sla"]
    assert validate(minimal) == []


def test_what_a_tasks_deadline_may_do(minimal: dict[str, Any]) -> None:
    """#219, issue 516: an approval's approve and reject aren't a task's; the rest is."""
    minimal["flows"][0]["statuses"] = [{"key": "lapsed", "label": "Lapsed"}]
    first = _task(minimal)
    t = {**first, "id": "bd_after", "name": "After", "outcomes": [{"id": "ok", "label": "Ok"}]}
    minimal["flows"][0]["stages"][0]["tasks"].append(t)
    base = "flows[0].stages[0].tasks[1].sla.on_breach"

    def paths(**breach: Any) -> list[str]:
        t["sla"] = {"due": "P1D", "on_breach": {"after": "P3D", **breach}}
        return [e.path.removeprefix(base) for e in validate(minimal)]

    assert paths(do="close_case") == []
    assert paths(do="reject_case", reason="No reply", sets_status="lapsed") == []
    assert paths(do="end_stage") == []
    assert paths(do="send_back", to=first["id"]) == []
    assert paths(do="outcome", outcome="ok") == []
    assert paths(do="reject") == [".do"]
    assert paths(do="outcome") == [".outcome"]
    assert paths(do="outcome", outcome="gone") == [".outcome"]
    assert paths(do="close_case", outcome="ok") == [".outcome"]
    assert paths(do="send_back") == [".to"]
    assert paths(do="send_back", to="bd_after") == [".to"]  # only an earlier step
    assert paths(do="close_case", to=first["id"]) == [".to"]
    assert paths(do="reject_case", sets_status="gone") == [".sets_status"]
    # answered by its own deadline, the earlier step would send the case round for ever
    first["outcomes"] = [{"id": "ok", "label": "Ok"}]
    first["sla"] = {"due": "P1D", "on_breach": {"after": "PT0S", "do": "outcome", "outcome": "ok"}}
    assert any("round for ever" in e.message for e in _errors_of(minimal, t, first["id"]))


def _errors_of(doc: dict[str, Any], t: dict[str, Any], to: str) -> list[Any]:
    t["sla"] = {"due": "P1D", "on_breach": {"after": "P3D", "do": "send_back", "to": to}}
    return validate(doc)


def test_a_deadlines_list_runs_in_order_before_what_ends_the_step(minimal: dict[str, Any]) -> None:
    """Issue 516: tell, then hand over, then reject; what comes after the end never happens."""
    minimal["org"]["departments"][0]["levels"].append({"n": 2, "name": "BD Manager"})
    base = "flows[0].stages[0].tasks[0].sla.escalate"

    def paths(*escalate: dict[str, Any]) -> list[str]:
        _task(minimal)["sla"] = {
            "due": "P1D",
            "escalate": list(escalate),
            "on_breach": {"after": "P30D", "do": "reject_case"},
        }
        return [e.path.removeprefix(base) for e in validate(minimal)]

    told = {"after": "PT0S", "action": "notify"}
    assert paths(
        {**told, "to": "performer"},
        {**told, "to": "holders_manager", "channel": "email"},
        {"after": "P7D", "to": {"department": "bd", "level": 2}, "action": "reassign"},
    ) == []  # fmt: skip
    assert paths({**told, "after": "P31D", "to": "initiator"}) == ["[0]"]
    assert paths({"after": "P1D", "to": "performer"}) == ["[0].to"]
    assert paths({"after": "P1D", "to": "initiator", "channel": "email"}) == ["[0].channel"]


def test_the_holders_manager_is_told_only_of_a_steps_deadline(minimal: dict[str, Any]) -> None:
    def paths(on: str) -> list[str]:
        minimal["flows"][0]["notify"] = [{"on": on, "to": "holders_manager", "channel": "in_app"}]
        return [e.path for e in validate(minimal)]

    assert paths("overdue") == paths("deadline_action") == paths("due_soon") == []
    assert paths("case_closed") == ["flows[0].notify[0].to"]


def test_send_back_breach_needs_one_target(minimal: dict[str, Any]) -> None:
    minimal["org"]["departments"][0]["levels"].append({"n": 2, "name": "BD Manager"})
    t = _task(minimal)
    t["approval"] = {
        "chain": [{"approver": {"department": "bd", "level": 2}}],
        "sla": {"due": "P1D", "on_breach": {"after": "P3D", "do": "send_back"}},
    }
    assert validate(minimal) == []
    t["approval"]["send_back_to"] = ["bd_qualify", "bd_qualify"]
    assert any("single send-back target" in e.message for e in validate(minimal))
    t["approval"]["send_back_to"] = ["bd_qualify"]
    assert validate(minimal) == []
    t["approval"]["sla"]["on_breach"]["do"] = "reject"
    t["approval"]["allow_reject"] = False
    assert any("allow_reject" in e.message for e in validate(minimal))


def test_people_from_field_on_a_single_user_field_is_refused(minimal: dict[str, Any]) -> None:
    _levelled(minimal)
    t = _task(minimal)
    t["performer"] = {"people_from_field": "owner"}
    path = "flows[0].stages[0].tasks[0].performer.people_from_field"
    errors = validate(minimal)
    assert [e.path for e in errors] == [path]
    assert "people_from_field needs a user field with multiple: true" in errors[0].message
    minimal["fields"]["owner"]["multiple"] = True
    assert validate(minimal) == []
    t["performer"] = {"from_field": "owner"}  # a list can't be one assignee
    assert [e.path for e in validate(minimal)] == [path.replace("people_from_field", "from_field")]
    minimal["fields"]["visit"]["multiple"] = True  # only a user field may be multiple
    assert "fields.visit.multiple" in [e.path for e in validate(minimal)]


def test_sets_status_must_name_a_flow_status(minimal: dict[str, Any]) -> None:
    flow = minimal["flows"][0]
    t = _task(minimal)
    t["sets_status"] = "won"
    t["outcomes"] = [{"id": "yes", "label": "Yes", "sets_status": "lost"}]
    flow["stages"][0]["sets_status"] = {"start": "won", "end": "nope"}
    paths = {e.path for e in validate(minimal)}
    assert paths == {
        "flows[0].stages[0].tasks[0].sets_status",
        "flows[0].stages[0].tasks[0].outcomes[0].sets_status",
        "flows[0].stages[0].sets_status.start",
        "flows[0].stages[0].sets_status.end",
    }
    flow["statuses"] = [{"key": "won", "label": "Won"}, {"key": "lost", "label": "Lost"}]
    flow["stages"][0]["sets_status"]["end"] = "won"
    assert validate(minimal) == []
    flow["statuses"].append({"key": "won", "label": "Again"})  # keys are unique
    assert [e.path for e in validate(minimal)] == ["flows[0].statuses[2].key"]
    flow["statuses"].pop()
    flow["notify"] = [{"on": "status_changed:gone", "to": "initiator", "channel": "email"}]
    assert [e.path for e in validate(minimal)] == ["flows[0].notify[0].on"]
    flow["notify"] = [
        {"on": "status_changed:won", "to": {"from_field": "visit"}, "channel": "in_app"},
        {"on": "approved", "to": {"role": "nobody"}, "channel": "in_app"},
    ]
    assert [e.path for e in validate(minimal)] == [
        "flows[0].notify[0].to.from_field",  # visit isn't a user field
        "flows[0].notify[1].to",
    ]


def test_due_soon_email_to_performer_is_refused(minimal: dict[str, Any]) -> None:
    flow = minimal["flows"][0]
    flow["notify"] = [{"on": "due_soon", "to": "performer", "channel": "email"}]
    errors = validate(minimal)
    assert [e.message for e in errors] == ["Reminders already email the performer"]
    flow["notify"] = [{"on": "due_soon", "to": "performer", "channel": "in_app"}]
    assert validate(minimal) == []
    flow["notify"] = []
    assert validate(minimal) == []


def test_the_step_and_help_events_can_be_notified_like_any_other(minimal: dict[str, Any]) -> None:
    """Issue 500."""
    flow = minimal["flows"][0]
    kinds = ("step_taken", "step_released", "step_reassigned", "help_asked", "help_answered")
    flow["notify"] = [{"on": k, "to": "performer", "channel": "email"} for k in kinds]
    assert validate(minimal) == []
    flow["notify"][0]["on"] = "step_stolen"
    assert [e.path for e in validate(minimal)] == ["flows[0].notify[0].on"]


def test_who_sees_taken_by_is_a_list_of_two_known_audiences(minimal: dict[str, Any]) -> None:
    """Issue 500: unset, empty or either; not twice, and nobody else."""
    flow = minimal["flows"][0]
    for given in (None, [], ["group"], ["previous_holder", "group"]):
        flow["taken_visible_to"] = given
        assert validate(minimal) == []
    flow["taken_visible_to"] = ["group", "group"]
    assert [e.path for e in validate(minimal)] == ["flows[0].taken_visible_to[1]"]
    flow["taken_visible_to"] = ["everyone"]
    assert [e.path for e in validate(minimal)] == ["flows[0].taken_visible_to[0]"]


def test_a_people_from_field_task_cannot_be_reassigned(minimal: dict[str, Any]) -> None:
    """Its candidates come from a field at run time, so a reassign can't remove them (#219)."""
    _levelled(minimal)
    _with_role(minimal)
    minimal["fields"]["owner"]["multiple"] = True
    t = _task(minimal)
    t["performer"] = {"people_from_field": "owner"}
    escalate = {"after": "P1D", "to": {"role": "cfo"}, "action": "reassign"}
    t["sla"] = {"due": "P1D", "escalate": [escalate]}
    errors = validate(minimal)
    assert [e.path for e in errors] == ["flows[0].stages[0].tasks[0].sla.escalate[0].action"]
    t["sla"]["escalate"][0]["action"] = "add"
    assert validate(minimal) == []


def test_kpi_flow_stages_and_audience_are_checked(two_flows: dict[str, Any]) -> None:
    """S3-41: a KPI's flow exists, its stages are that flow's, its audience is real, and the new
    types (open, overdue, stage_duration) take no milestones."""
    two_flows["kpis"] = [
        {"key": "ok", "label": "OK", "type": "count", "to": "legal_dd", "flow": "site_launch"},
        {"key": "f", "label": "F", "type": "open", "flow": "nope"},
        {"key": "s", "label": "S", "type": "count", "to": "closure_review", "flow": "site_launch"},
        {"key": "a", "label": "A", "type": "overdue", "visible_to": ["ghosts"]},
        {"key": "m", "label": "M", "type": "stage_duration", "to": "legal_dd"},
    ]
    found = {e.path: e.message for e in validate(two_flows)}
    assert found == {
        "kpis[1].flow": "unknown flow 'nope'",
        "kpis[2].to": "'closure_review' is not a stage of flow 'site_launch'",
        "kpis[3].visible_to[0]": "unknown department 'ghosts'",
        "kpis[4].to": "a stage_duration KPI takes no 'to'",
    }


def test_a_kpis_status_is_one_of_its_flow_and_whose_is_a_department(
    two_flows: dict[str, Any],
) -> None:
    """Issue 465: only `open` and `overdue` say how things stand, so only they take a status."""
    two_flows["flows"][0]["statuses"] = [{"key": "drawings", "label": "Drawings"}]
    flow, other = (f["key"] for f in two_flows["flows"])
    dept = two_flows["org"]["departments"][0]["key"]
    two_flows["kpis"] = [
        {"key": key, "label": "K", **more}
        for key, more in {
            "ok": {"type": "open", "status": "drawings", "status_of": dept, "flow": flow},
            "main": {"type": "overdue", "status": "drawings"},
            "count": {"type": "stage_duration", "status": "drawings"},
            "other": {"type": "open", "status": "drawings", "flow": other},
            "who": {"type": "open", "status": "drawings", "status_of": "ghosts"},
            "alone": {"type": "open", "status_of": dept},
        }.items()
    ]
    assert {e.path: e.message for e in validate(two_flows)} == {
        "kpis[2].status": "a stage_duration KPI takes no 'status'",
        "kpis[3].status": "unknown status 'drawings'",
        "kpis[4].status_of": "unknown department 'ghosts'",
        "kpis[5].status_of": "needs a 'status'",
    }


def test_a_sum_or_an_average_reads_a_number_its_flow_fills(two_flows: dict[str, Any]) -> None:
    """Issue 457."""
    flow = two_flows["flows"][0]
    form = two_flows["forms"][flow["start"]["form"]]
    kinds = {"token": "currency", "margin": "percent", "city": "select", "spare": "number"}
    for key, kind in kinds.items():
        two_flows["fields"][key] = {"type": kind, "label": key.title()}
        if key != "spare":
            form["sections"][0]["rows"].append([{"field": key}])
    two_flows["fields"]["city"]["options"] = [{"id": "pune", "label": "Pune"}]
    base = {"label": "L", "type": "sum", "field": "token", "flow": flow["key"]}
    stage = flow["stages"][0]["key"]
    two_flows["kpis"] = [
        {"key": "ok", **base, "by": {"field": "city"}, "per": "month"},
        {"key": "ok2", **base, "type": "average", "field": "margin", "to": stage},
        {"key": "ok3", **base, "by": "department"},
        {"key": "a", **base, "field": None},
        {"key": "b", **base, "field": "spare"},
        {"key": "c", **base, "field": "margin"},
        {"key": "d", **base, "by": {"field": "token"}},
        {"key": "e", **base, "by": "status"},
        {"key": "f", **base, "from": stage},
        {"key": "g", "label": "L", "type": "open", "field": "token", "by": "department"},
        {"key": "h", "label": "L", "type": "stage_duration", "by": "department"},
    ]
    found = {e.path: e.message for e in validate(two_flows)}
    of = f"in '{flow['key']}'"
    assert found == {
        "kpis[3]": "a sum KPI needs a 'field'",
        "kpis[4].field": f"'spare' is not a number filled {of}",
        "kpis[5].field": "'margin' is a percent: average it, a sum means nothing",
        "kpis[6].by.field": f"'token' is not a select field filled {of}",
        "kpis[7].by": "no flow here has business statuses (`statuses`)",
        "kpis[8].from": "a sum KPI takes no 'from'",
        "kpis[9].field": "a open KPI takes no 'field'",
        "kpis[10].by": "a stage_duration KPI takes no 'by'",
    }


def test_a_plan_is_a_date_of_a_count(two_flows: dict[str, Any]) -> None:
    flow = two_flows["flows"][0]
    two_flows["fields"]["due"] = {"type": "date", "label": "Planned launch"}
    two_flows["fields"]["note"] = {"type": "text", "label": "Note"}
    rows = two_flows["forms"][flow["start"]["form"]]["sections"][0]["rows"]
    rows += [[{"field": "due"}], [{"field": "note"}]]
    base = {"label": "L", "type": "count", "to": flow["stages"][0]["key"], "flow": flow["key"]}
    two_flows["kpis"] = [
        {"key": "ok", **base, "plan": "due"},
        {"key": "a", **base, "plan": "note"},
        {"key": "b", "label": "L", "type": "open", "plan": "due"},
    ]
    assert {e.path: e.message for e in validate(two_flows)} == {
        "kpis[1].plan": f"'note' is not a date filled in '{flow['key']}'",
        "kpis[2].plan": "a open KPI takes no 'plan'",
    }


def test_the_apps_backdrops_are_the_design_librarys() -> None:
    library = Path(__file__).parents[2] / "zm-blocks/library/library.schema.json"
    names = json.loads(library.read_text())["$defs"]["background"]["properties"]
    ours = Backdrop.model_json_schema()["properties"]
    assert ours.pop("kind")["enum"] == names.pop("kind")["enum"]
    names = {"scene" if k == "pattern" else k: v["enum"] for k, v in names.items() if k != "block"}
    assert {k: v["anyOf"][0]["enum"] for k, v in ours.items()} == names


def test_a_count_names_a_reason_and_a_value_its_flow_has(two_flows: dict[str, Any]) -> None:
    """Issue 458."""
    flow = two_flows["flows"][0]
    two_flows["fields"]["city"] = {
        "type": "select",
        "label": "City",
        "options": [{"id": "pune", "label": "Pune"}],
    }
    two_flows["forms"][flow["start"]["form"]]["sections"][0]["rows"].append([{"field": "city"}])
    who = {"department": two_flows["org"]["departments"][0]["key"], "level": 1}
    flow["stages"][0]["tasks"][0]["approval"] = {
        "chain": [{"approver": who}],
        "reject_reasons": [{"id": "legal", "label": "Legal"}],
    }
    pune = {"field": "city", "value": "pune"}
    base = {"label": "L", "type": "rejected", "flow": flow["key"]}
    two_flows["kpis"] = [
        {"key": "ok", **base, "reason": "legal", "where": pune, "range": "1m", "per": "month"},
        {"key": "ok2", **base, "type": "closed", "by": "reason"},
        {"key": "ok3", **base, "type": "open", "by": {"field": "city"}, "where": pune},
        {"key": "a", **base, "reason": "cost"},
        {"key": "b", **base, "where": {"field": "city", "value": "goa"}},
        {"key": "c", **base, "where": {"field": "nope", "value": "goa"}},
        {"key": "d", **base, "type": "open", "reason": "legal"},
        {"key": "e", **base, "type": "open", "by": "reason"},
        {"key": "f", **base, "type": "stage_duration", "where": pune},
        {"key": "g", **base, "to": flow["stages"][0]["key"]},
        {"key": "ok4", **base, "type": "closed", "with_withdrawn": False},
        {"key": "ok5", **base, "type": "withdrawn", "by": "department", "where": pune},
        {"key": "ok6", **base, "type": "in_cleanup", "by": "department"},
        {"key": "h", **base, "type": "withdrawn", "reason": "legal"},
        {"key": "i", **base, "with_withdrawn": False},
    ]
    of = f"in '{flow['key']}'"
    assert {e.path: e.message for e in validate(two_flows)} == {
        "kpis[3].reason": f"'cost' is not a reason a rejection gives {of}",
        "kpis[4].where.value": "'goa' is not an option of 'city'",
        "kpis[5].where.field": f"'nope' is not a select field filled {of}",
        "kpis[6].reason": "a open KPI takes no 'reason'",
        "kpis[7].by": "only a rejected or closed KPI is split by reason",
        "kpis[8].where": "a stage_duration KPI takes no 'where'",
        "kpis[9].to": "a rejected KPI takes no 'to'",
        "kpis[13].reason": "a withdrawn KPI takes no 'reason'",
        "kpis[14].with_withdrawn": "a rejected KPI takes no 'with_withdrawn'",
    }


def test_a_kpi_reads_a_field_only_a_connector_or_a_broadcast_fills(
    two_flows: dict[str, Any],
) -> None:
    """Issue 457: they are saved with the case as any other."""
    flow = two_flows["flows"][0]
    two_flows["fields"]["quote"] = {"type": "currency", "label": "Quote"}
    form = copy.deepcopy(two_flows["forms"][flow["start"]["form"]])
    form["sections"] = [{**form["sections"][0], "rows": [[{"field": "quote"}]]}]
    two_flows["forms"]["reply"] = form
    kpi = {"key": "q", "label": "Quotes", "type": "sum", "field": "quote", "flow": flow["key"]}
    two_flows["kpis"] = [kpi]
    refused = f"'quote' is not a number filled in '{flow['key']}'"
    assert refused in [e.message for e in validate(two_flows)]
    performer = {"department": two_flows["org"]["departments"][0]["key"], "level": 1}
    own = flow["stages"][0]["key"]
    step = {"id": "reply_step", "name": "Reply", "performer": performer, "form": "reply"}
    flow["broadcasts"] = [{"key": "ask", "label": "Ask", "step": step, "stages": [own]}]
    assert refused not in [e.message for e in validate(two_flows)]


def test_working_day_sla_and_the_calendar(minimal: dict[str, Any]) -> None:
    """Issue 257: `count: working` counts days, so not weeks; the calendar's timezone, weekly
    offs and region field are checked; unset, the calendar is Asia/Kolkata with Sunday off."""
    sla = _task(minimal)["sla"] = {"due": "P2D", "remind": ["PT4H"], "count": "working"}
    assert validate(minimal) == []
    assert WorkflowV1.model_validate(minimal).org.calendar is None
    sla["escalate"] = [{"after": "P1W", "to": "initiator"}]
    assert [e.path for e in validate(minimal)] == [
        "flows[0].stages[0].tasks[0].sla.escalate[0].after"
    ]
    sla["count"] = "calendar"
    assert validate(minimal) == []
    minimal["org"]["calendar"] = {"timezone": "Asia/Kolkata", "weekly_off": ["sat", "sun"]}
    assert validate(minimal) == []
    for end in ("24:00", "6pm", "9:00"):  # issue 515
        minimal["org"]["calendar"]["day_end"] = end
        assert [e.path for e in validate(minimal)] == ["org.calendar.day_end"], end
    minimal["org"]["calendar"]["day_end"] = "18:00"
    minimal["org"]["calendar"]["weekly_off"] = ["sun", "sun"]
    assert [e.path for e in validate(minimal)] == ["org.calendar.weekly_off"]
    minimal["org"]["calendar"] = {"timezone": "Mars/Base"}
    assert validate(minimal)
    minimal["org"]["calendar"] = {"region_field": "nope"}
    assert [e.path for e in validate(minimal)] == ["org.calendar.region_field"]
    minimal["org"]["regions"] = [{"key": "ka", "name": "Karnataka"}]
    minimal["fields"]["state"] = {
        "type": "select",
        "label": "State",
        "options": [{"id": "ka", "label": "Karnataka"}],
    }
    minimal["org"]["calendar"] = {"region_field": "state"}
    assert validate(minimal) == []


# --- issue 496: a route after a decision button -------------------------------------------------


def _decision(doc: dict[str, Any], *routes: dict[str, Any]) -> list[tuple[str, str]]:
    """The errors of a task with buttons Approve and Reject and these routes."""
    t = doc["flows"][0]["stages"][0]["tasks"][0]
    t["outcomes"] = [
        {"id": "approve", "label": "Approve"},
        {"id": "reject", "label": "Reject", "to": "@close"},
    ]
    big = {"field": "monthly_rent", "op": "gt", "value": 1000000}
    t["route"] = [{"when": big, "to": "bd_qualify", "label": "Big", **r} for r in routes]
    return [(e.path, e.message) for e in validate(doc)]


def test_a_route_beside_decision_buttons_names_the_button_it_follows(
    minimal: dict[str, Any],
) -> None:
    assert _decision(minimal, {"outcome": "approve"}, {"outcome": "reject"}) == []
    [(path, message)] = _decision(minimal, {"outcome": "approve"}, {})
    assert path == "flows[0].stages[0].tasks[0].route[1]"
    assert "decision buttons" in message and "`outcome`" in message
    assert "approve, reject" in message  # what to put there


def test_a_route_naming_a_button_the_task_lacks_is_refused(minimal: dict[str, Any]) -> None:
    at = "flows[0].stages[0].tasks[0].route[0].outcome"
    assert _decision(minimal, {"outcome": "maybe"}) == [
        (at, "'maybe' is not an outcome of this task")
    ]
    del minimal["flows"][0]["stages"][0]["tasks"][0]["outcomes"]
    assert [e.path for e in validate(minimal)] == [at]


def test_a_live_release_with_an_unscoped_route_still_loads(minimal: dict[str, Any]) -> None:
    """It ran with that route ignored: the deploy gate (`rules=False`) doesn't stop it now."""
    _decision(minimal, {})
    assert validate(minimal, rules=False) == []


# ── issue 514: SLA times count from the due date ──


def test_sla_times_count_from_due_unless_they_say_created(minimal: dict[str, Any]) -> None:
    minimal["schema_version"] = 9
    base = "flows[0].stages[0].tasks[0].sla"
    sla = _task(minimal)["sla"] = {
        "due": "P5D",
        "remind": ["P1D", {"after": "P1D"}, {"after": "P1D", "from": "created"}],
        "escalate": [{"after": "P1D", "to": "initiator"}, {"before": "P1D", "to": "initiator"}],
        "on_breach": {"after": "P7D", "from": "created", "do": "close_case"},
    }
    assert validate(minimal) == []
    found = WorkflowV1.model_validate(minimal).flows[0].stages[0].tasks[0].sla
    assert [e.from_ for e in found.escalate] == ["due", "due"]
    assert [(r.before, r.after, r.from_) for r in found.reminders] == [
        ("P1D", None, "due"),
        (None, "P1D", "due"),
        (None, "P1D", "created"),
    ]
    # exactly one of before and after, and nothing happens before the step opens
    for bad in (
        {"to": "initiator"},
        {"to": "initiator", "after": "P1D", "before": "P1D"},
        {"to": "initiator", "before": "P1D", "from": "created"},
        {"to": "initiator", "before": "P6D"},
    ):
        sla["escalate"] = [bad]
        assert [e.path for e in validate(minimal)] == [f"{base}.escalate[0]"], bad


def test_counting_from_due_needs_a_due(minimal: dict[str, Any]) -> None:
    minimal["schema_version"] = 9
    base = "flows[0].stages[0].tasks[0].sla"
    sla = _task(minimal)["sla"] = {
        "remind": ["P1D"],
        "escalate": [{"after": "P1D", "to": "initiator"}],
        "on_breach": {"after": "P2D", "do": "close_case"},
    }
    found = validate(minimal)
    assert [e.path for e in found] == [
        f"{base}.remind[0]",
        f"{base}.escalate[0]",
        f"{base}.on_breach",
    ]
    assert all("from: created" in e.message for e in found)
    sla["remind"] = [{"after": "PT4H", "from": "created"}]
    sla["escalate"][0]["from"] = sla["on_breach"]["from"] = "created"
    assert validate(minimal) == []


# ── issue 518: a part may count other days than its deadline ──


def test_a_part_counts_its_own_days(minimal: dict[str, Any]) -> None:
    minimal["schema_version"] = 9
    minimal["org"]["calendar"] = {"weekly_off": ["sat", "sun"]}
    base = "flows[0].stages[0].tasks[0].sla"
    sla = _task(minimal)["sla"] = {
        "due": "P30D",
        "remind": ["P1W", {"before": "P5D", "count": "working"}],
        "escalate": [{"before": "P3D", "to": "initiator", "count": "working"}],
        "on_breach": {"after": "P1W", "do": "close_case"},
    }
    assert validate(minimal) == []
    # weeks are refused where working days are counted, and only there
    sla["remind"][1]["before"] = sla["escalate"][0]["before"] = "P1W"
    assert [e.path for e in validate(minimal)] == [
        f"{base}.remind[1].before",
        f"{base}.escalate[0].before",
    ]
    _task(minimal)["sla"] = {
        "due": "P5D",
        "count": "working",
        "remind": [{"before": "P1W", "count": "calendar"}],
    }
    assert validate(minimal) == []


@pytest.mark.parametrize(
    ("due", "count", "before", "fits"),
    [
        ("P7D", "calendar", "P5D", True),  # five working days are a week, whichever they are
        ("P6D", "calendar", "P5D", False),
        ("P3D", "calendar", "P1D", True),  # from a Monday back to the Friday
        ("P2D", "calendar", "P1D", False),
        ("P5D", "working", "P5D", True),  # opened on a Sunday, due that Friday
        ("P5D", "working", "P6D", False),
        ("P5D", "working", "P7D", False),
        ("P6D", "working", "P8D", True),
        ("P6D", "working", "P9D", False),
        ("P10D", "working", "P12D", True),
        ("P10D", "working", "P13D", False),
        ("P15D", "working", "P19D", True),
        ("P15D", "working", "P20D", False),
        ("P4D", "working", "P4D", True),  # Monday to Friday
        ("P4D", "working", "P5D", False),
    ],
)
def test_nothing_of_other_days_falls_before_the_opening(
    minimal: dict[str, Any], due: str, count: str, before: str, fits: bool
) -> None:
    minimal["schema_version"] = 9
    minimal["org"]["calendar"] = {"weekly_off": ["sat", "sun"]}
    other = "calendar" if count == "working" else "working"
    late = {"before": before, "do": "close_case", "count": other}
    _task(minimal)["sla"] = {"due": due, "count": count, "on_breach": late}
    assert [e.path for e in validate(minimal)] == (
        [] if fits else ["flows[0].stages[0].tasks[0].sla.on_breach"]
    )


def test_working_days_on_both_sides_fall_before_an_opening_on_a_day_off(
    minimal: dict[str, Any],
) -> None:
    """Opened on a Sunday: due on Monday night, a working day before which is Friday's."""
    minimal["schema_version"] = 9
    late = {"before": "P1D", "do": "close_case"}
    sla = _task(minimal)["sla"] = {"due": "P1DT12H", "count": "working", "on_breach": late}
    for off, due, fits in (
        (["sat", "sun"], "P1DT12H", False),
        (["sat", "sun"], "P1D", False),
        (["sat", "sun"], "P2D", True),
        ([], "P1DT12H", True),
        ([], "P1D", True),
    ):
        minimal["org"]["calendar"] = {"weekly_off": off}
        sla["due"] = due
        found = [e.path for e in validate(minimal)]
        assert found == ([] if fits else ["flows[0].stages[0].tasks[0].sla.on_breach"]), (off, due)


@pytest.mark.parametrize(
    ("due", "tell", "end", "never"),
    [
        ("P30D", {"after": "P2D", "count": "working"}, {"after": "PT0S"}, True),
        ("P30D", {"after": "P3D", "count": "working"}, {"after": "P2D"}, True),
        # which comes first depends on the days off
        ("P30D", {"after": "P6D"}, {"after": "P5D", "count": "working"}, False),
        ("P30D", {"after": "P2D", "count": "working"}, {"after": "P2D"}, False),
        # from the same due date, however many days off come before it
        ("P30D", {"after": "P3D", "count": "working"}, {"after": "P2D", "count": "working"}, True),
        ("P30D", {"before": "P2D", "count": "working"}, {"before": "P1D"}, False),
        ("P30D", {"before": "P1D"}, {"before": "P2D", "count": "working"}, True),
        ("P2D", {"after": "P5D", "count": "working"}, {"after": "P4D", "from": "created"}, True),
    ],
)
def test_what_surely_comes_after_the_end_never_happens(
    minimal: dict[str, Any], due: str, tell: dict[str, Any], end: dict[str, Any], never: bool
) -> None:
    minimal["schema_version"] = 9
    _task(minimal)["sla"] = {
        "due": due,
        "escalate": [{**tell, "to": "initiator", "action": "notify"}],
        "on_breach": {**end, "do": "close_case"},
    }
    said = [e.message for e in validate(minimal)]
    assert said == (["never happens: on_breach ends the step by then"] if never else [])


# ── issue 519: each approval step its own deadline ──

CHAIN = "flows[0].stages[0].tasks[0].approval.chain"


def _chained(minimal: dict[str, Any], *own: dict[str, Any] | None) -> dict[str, Any]:
    """bd_qualify, approved by the role CFO, then by BD L2, its top level; `own`: their SLAs."""
    _with_role(_levelled(minimal))
    approvers = [{"role": "cfo"}, {"department": "bd", "level": 2}]
    chain = [
        {"approver": a} | ({} if s is None else {"sla": s})
        for a, s in zip(approvers, own, strict=True)
    ]
    _task(minimal)["approval"] = {"chain": chain}
    return minimal


def _up(**more: Any) -> dict[str, Any]:
    return {"due": "P1D", "escalate": [{"after": "P1D", "to": "next_level", **more}]}


def test_next_level_at_the_top_says_which_step_needs_top_level_to(minimal: dict[str, Any]) -> None:
    _chained(minimal, None, None)
    approval = _task(minimal)["approval"]
    approval["sla"] = _up()
    (e,) = validate(minimal)
    assert e.path == "flows[0].stages[0].tasks[0].approval.sla.escalate[0].to"
    assert "no level 3 above approval 2 of step 'bd_qualify'" in e.message
    assert "top_level_to" in e.message
    # the step's own deadline takes it out of the chain's; then nothing of the chain's has a level
    approval["chain"][1]["sla"] = _up()
    assert [e.path for e in validate(minimal)] == [
        f"{CHAIN}[1].sla.escalate[0].to",
        "flows[0].stages[0].tasks[0].approval.sla.escalate[0].to",
    ]
    approval["chain"][1]["sla"] = _up(top_level_to={"role": "cfo"})
    approval["sla"] = {"due": "P2D"}
    assert validate(minimal) == []
    _task(minimal)["performer"] = {"department": "bd", "level": 2}  # a task's own, too
    _task(minimal)["sla"] = _up()
    assert ["step 'bd_qualify'" in e.message for e in validate(minimal)] == [True]
    for to in ({"role": "cfo"}, {"department": "bd", "level": 1}, "holders_manager"):
        _task(minimal)["sla"] = _up(top_level_to=to)
        assert validate(minimal) == []


def test_top_level_to_must_exist_and_goes_with_next_level(minimal: dict[str, Any]) -> None:
    _chained(minimal, None, _up(top_level_to={"department": "bd", "level": 9}))
    at = f"{CHAIN}[1].sla.escalate[0].top_level_to"
    assert [e.path for e in validate(minimal)] == [f"{at}.level"]
    link = _task(minimal)["approval"]["chain"][1]
    link["sla"] = _up(top_level_to={"role": "nobody"})
    assert [e.path for e in validate(minimal)] == [at]
    link["sla"] = _up(top_level_to="holders_manager", action="reassign")
    assert [e.path for e in validate(minimal)] == [at]
    link["sla"] = _up(top_level_to={"role": "cfo"})
    link["sla"]["escalate"][0]["to"] = "initiator"
    assert [e.path for e in validate(minimal)] == [at]
    link["sla"] = _up(top_level_to="initiator")
    assert "top_level_to is" in validate(minimal)[0].message


def test_an_approval_steps_own_deadline_is_checked_as_the_chains(minimal: dict[str, Any]) -> None:
    late = {"after": "P1D", "do": "end_stage"}
    _chained(minimal, {"due": "P1D", "on_breach": late}, {})
    t = Task.model_validate(_task(minimal))
    assert [at for at, _ in breaches(t)] == ["approval.chain[0].sla.on_breach"]
    link = _task(minimal)["approval"]["chain"][0]
    link["sla"]["on_breach"] = {"after": "P1D", "do": "outcome", "outcome": "x"}
    assert [e.path for e in validate(minimal)] == [f"{CHAIN}[0].sla.on_breach.do"]
    link["sla"]["on_breach"] = {"after": "P1D", "do": "approve", "sets_status": "nope"}
    assert [e.path for e in validate(minimal)] == [f"{CHAIN}[0].sla.on_breach.sets_status"]


def test_the_two_readings_of_a_steps_deadline_agree(minimal: dict[str, Any]) -> None:
    """`approvals.task_sla` on a raw document, `sla_at` and `Approval.sla_of` on a model."""
    top = _up(top_level_to={"role": "cfo"})
    before = copy.deepcopy(minimal)
    for own in ((None, None), ({}, top), ({}, None), ({"due": "P9D"}, None)):
        minimal = _chained(copy.deepcopy(before), *own)
        _task(minimal)["approval"]["sla"] = _up(top_level_to={"department": "bd", "level": 1})
        _task(minimal)["sla"] = top
        wf = WorkflowV1.model_validate(minimal, context={"rules": False, "draft": True})
        t = wf.flows[0].stages[0].tasks[0]
        assert isinstance(t, Task) and t.approval is not None
        raw = _task(minimal)
        assert Sla.model_validate(task_sla(minimal, raw)) == sla_at(wf, t.sla, t.performer)
        for i, link in enumerate(t.approval.chain):
            got = sla_at(wf, t.approval.sla_of(link), link.approver)
            assert Sla.model_validate(task_sla(minimal, raw, i)) == got
