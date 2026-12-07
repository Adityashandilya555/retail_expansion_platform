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
    stage["tasks"] = [{"parallel": [first, second]}] if parallel else [first, second]
    return doc


def test_show_from_earlier_task_in_same_stage(minimal: dict[str, Any]) -> None:
    assert validate(_two_task_stage(minimal, parallel=False)) == []


def test_show_from_parallel_sibling_is_not_earlier(minimal: dict[str, Any]) -> None:
    errors = validate(_two_task_stage(minimal, parallel=True))
    assert [e.path for e in errors] == ["flows[0].stages[0].tasks[0].parallel[1].show[0]"]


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
    t["approval"] = {"chain": [{"department": "legal", "level": 1}]}
    assert [e.path for e in validate(minimal)] == [
        "flows[0].stages[0].tasks[0].approval.chain[0].department"
    ]


def test_branch_target_inside_parallel_group(minimal: dict[str, Any]) -> None:
    stage = minimal["flows"][0]["stages"][0]
    first = stage["tasks"][0]
    first.pop("show")
    p1 = {"id": "p_one", "name": "One", "performer": {"initiator": True}}
    p2 = {"id": "p_two", "name": "Two", "performer": {"initiator": True}}
    first["outcomes"] = [{"id": "x", "label": "X", "to": "p_one"}]
    stage["tasks"] = [first, {"parallel": [p1, p2]}]
    errors = validate(minimal)
    assert [e.path for e in errors] == ["flows[0].stages[0].tasks[0].outcomes[0].to"]
    assert "parallel group" in errors[0].message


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


# ── SLAs (#219) ──


def _task(minimal: dict[str, Any]) -> dict[str, Any]:
    return minimal["flows"][0]["stages"][0]["tasks"][0]


def _levelled(minimal: dict[str, Any]) -> dict[str, Any]:
    """bd_qualify done by bd L1; bd has levels 1 and 2; one date and one user field."""
    minimal["org"]["departments"][0]["levels"].append({"n": 2, "name": "BD Manager"})
    minimal["fields"]["visit"] = {"type": "date", "label": "Visit"}
    minimal["fields"]["owner"] = {"type": "user", "label": "Owner"}
    minimal["forms"]["site_start"]["sections"][0]["rows"].append([{"field": "visit"}])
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
    t["sla"] = {"escalate": [{"after": "P1D", "to": "next_level"}]}
    assert validate(minimal) == []
    t["performer"] = {"department": "bd", "level": 2}
    assert [e.path for e in validate(minimal)] == ["flows[0].stages[0].tasks[0].sla.escalate[0].to"]
    t["performer"] = {"initiator": True}  # not a level performer
    assert len(validate(minimal)) == 1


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
    assert [e.path for e in validate(minimal)] == [f"{base}.remind"]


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


def test_a_task_breach_may_only_close_the_case(minimal: dict[str, Any]) -> None:
    t = _task(minimal)
    t["sla"] = {"on_breach": {"after": "P3D", "do": "close_case"}}
    assert validate(minimal) == []
    t["sla"]["on_breach"]["do"] = "reject"
    assert [e.path for e in validate(minimal)] == ["flows[0].stages[0].tasks[0].sla.on_breach.do"]


def test_send_back_breach_needs_one_target(minimal: dict[str, Any]) -> None:
    minimal["org"]["departments"][0]["levels"].append({"n": 2, "name": "BD Manager"})
    t = _task(minimal)
    t["approval"] = {
        "chain": [{"department": "bd", "level": 2}],
        "sla": {"on_breach": {"after": "P3D", "do": "send_back"}},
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


def test_a_people_from_field_task_cannot_be_reassigned(minimal: dict[str, Any]) -> None:
    """Its candidates come from a field at run time, so a reassign can't remove them (#219)."""
    _levelled(minimal)
    _with_role(minimal)
    minimal["fields"]["owner"]["multiple"] = True
    t = _task(minimal)
    t["performer"] = {"people_from_field": "owner"}
    t["sla"] = {"escalate": [{"after": "P1D", "to": {"role": "cfo"}, "action": "reassign"}]}
    errors = validate(minimal)
    assert [e.path for e in errors] == ["flows[0].stages[0].tasks[0].sla.escalate[0].action"]
    t["sla"]["escalate"][0]["action"] = "add"
    assert validate(minimal) == []
