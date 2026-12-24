"""Rule tables → DMN and business rule tasks (issue 228)."""

import json
from pathlib import Path
from typing import Any
from xml.etree import ElementTree as ET

import pytest

from zm_compiler import compile
from zm_compiler.bpmn import CompileError
from zm_compiler.conditions import juel
from zm_compiler.dmn import feel, unary_test
from zm_schema import migrate
from zm_schema.models import RuleCell, RuleOutputRule

RULES = Path(__file__).parents[2] / "schema" / "tests" / "valid" / "rule_tables.json"
DMN = "{https://www.omg.org/spec/DMN/20191111/MODEL/}"
BPMN = "{http://www.omg.org/spec/BPMN/20100524/MODEL}"
OPERATON = "{http://operaton.org/schema/1.0/bpmn}"


def rule_doc() -> dict[str, Any]:
    return json.loads(RULES.read_text())


def test_each_table_is_a_decision_beside_the_bpmn() -> None:
    r = compile(migrate(rule_doc()), "pilot")
    root = ET.fromstring(r.bpmn["zm_pilot__rule__approver_matrix.dmn"])
    (decision,) = root.iter(f"{DMN}decision")
    assert decision.get("id") == "zm_pilot__rule__approver_matrix"
    (dt,) = decision.iter(f"{DMN}decisionTable")
    assert dt.get("hitPolicy") == "FIRST"
    inputs = [e.findtext(f"{DMN}inputExpression/{DMN}text") for e in dt.iter(f"{DMN}input")]
    assert inputs == ["region", "category", "amount"]
    assert [o.get("name") for o in dt.iter(f"{DMN}output")] == ["level", "zm_row"]
    rows = [
        [e.findtext(f"{DMN}text") for e in rule if e.tag != f"{DMN}description"]
        for rule in dt.iter(f"{DMN}rule")
    ]
    assert rows == [
        ['"north"', '"it"', "> 1000000", '"finance__L3"', "1"],
        ["", "", "> 5000000", '"management__L2"', "2"],
        ["", "", "", '"finance__L2"', "3"],
    ]


def test_a_rule_step_is_a_business_rule_task_whose_outputs_are_plain_variables() -> None:
    r = compile(migrate(rule_doc()), "pilot")
    root = ET.fromstring(r.bpmn["zm_pilot__capex__approval.bpmn"])
    (task,) = root.iter(f"{BPMN}businessRuleTask")
    assert task.get("id") == "pick_approver"
    assert task.get(f"{OPERATON}decisionRef") == "zm_pilot__rule__approver_matrix"
    assert task.get(f"{OPERATON}decisionRefBinding") == "deployment"
    assert task.get(f"{OPERATON}mapDecisionResult") == "singleResult"
    assert task.get(f"{OPERATON}resultVariable") is None  # a Map the engine can't store (D5)
    (param,) = task.iter(f"{OPERATON}outputParameter")
    assert param.get("name") == "approver_matrix__level"
    assert param.text == (
        "${decisionResult.isEmpty() ? null : decisionResult.getSingleResult().getEntry('level')}"
    )
    approval = next(
        t for t in root.iter(f"{BPMN}userTask") if t.get("id").startswith("confirm__appr_")
    )
    assert approval.get("id") == "confirm__appr_rule_approver_matrix_level"
    assert approval.get(f"{OPERATON}candidateGroups") == (
        "${execution.getVariable('approver_matrix__level') != null"
        " ? execution.getVariable('approver_matrix__level') : 'finance__L2'}"
    )
    # the inputs reach the engine from the start form that fills them (D5)
    assert r.routing_vars["start:capex"][2:] == ["region", "category", "amount"]


def test_a_condition_reads_the_output_null_safe() -> None:
    cond = RuleOutputRule.model_validate({"rule": "m", "output": "level", "is": "finance__L3"})
    assert juel(cond, {}, {}) == "(execution.getVariable('m__level') == 'finance__L3')"
    yes = RuleOutputRule.model_validate({"rule": "m", "output": "ok", "is": True})
    assert juel(yes, {}, {}) == "(execution.getVariable('m__ok') == true)"


@pytest.mark.parametrize(
    ("cell", "test"),
    [
        ({"op": "any"}, ""),
        ({"op": "eq", "value": 5}, "5"),
        ({"op": "ne", "value": "a"}, 'not(null, "a")'),
        ({"op": "gte", "value": 1.5}, ">= 1.5"),
        ({"op": "lt", "value": -2}, "< -2"),
        ({"op": "between", "value": [1, 10]}, "[1..10]"),
        ({"op": "in", "value": ["a", "b"]}, '"a", "b"'),
        ({"op": "not_in", "value": ["a", "b"]}, 'not(null, "a", "b")'),
        ({"op": "is_true"}, "true"),
        ({"op": "is_false"}, "false"),
    ],
)
def test_each_cell_op_is_a_feel_unary_test(cell: dict[str, Any], test: str) -> None:
    assert unary_test(RuleCell.model_validate(cell)) == test


def test_feel_literals_have_no_exponent_and_refuse_quotes() -> None:
    assert feel(1e20) == "100000000000000000000"
    assert feel(0.1) == "0.1"
    with pytest.raises(CompileError):
        feel('a "b"')


def test_a_unique_table_compiles_with_its_hit_policy() -> None:
    d = rule_doc()
    d["rules"]["approver_matrix"]["hit"] = "unique"
    # its approver needs a default row: the only row
    d["rules"]["approver_matrix"]["rows"] = d["rules"]["approver_matrix"]["rows"][2:]
    r = compile(migrate(d), "pilot")
    assert b'hitPolicy="UNIQUE"' in r.bpmn["zm_pilot__rule__approver_matrix.dmn"]


def test_the_rule_step_and_the_approval_it_picks_share_the_stage_process() -> None:
    """The step's output parameters set `<rule>__<output>` in the stage's own process (a call
    activity's child instance): the approval reads it there, and the case's main process holds
    neither, so a variable set on the main instance can't stand in for it."""
    r = compile(migrate(rule_doc()), "pilot")
    stage = r.bpmn["zm_pilot__capex__approval.bpmn"].decode()
    main = r.bpmn["zm_pilot__capex.bpmn"].decode()
    assert "businessRuleTask" in stage and "approver_matrix__level" in stage
    assert "businessRuleTask" not in main and "approver_matrix__level" not in main


def test_dates_and_people_are_read_as_feel_reads_them() -> None:
    """Issue 498: a date is compared as one; a person's cell looks for one of their groups."""
    d = rule_doc()
    d["fields"] |= {
        "signed": {"type": "date", "label": "Signed"},
        "owner": {"type": "user", "label": "Owner"},
    }
    d["forms"]["request"]["sections"][0]["rows"] += [[{"field": "signed"}], [{"field": "owner"}]]
    d["org"]["regions"] = [{"key": "west", "name": "West"}]
    t = d["rules"]["approver_matrix"]
    t["inputs"] = ["signed", "initiator", "owner"]
    lead = {"op": "is", "value": {"department": "finance", "level": 2, "or_above": True}}
    west = {"op": "is", "value": {"department": "bd", "region": "west"}}
    t["rows"] = [
        {"when": [w, a, b], "then": {"level": "finance__L2"}}
        for w, a, b in (
            ({"op": "between", "value": ["2026-04-01", "2027-03-31"]}, lead, {"op": "any"}),
            ({"op": "after", "value": "2027-03-31"}, {"op": "any"}, west),
            ({"op": "any"}, {"op": "any"}, {"op": "any"}),
        )
    ]
    r = compile(migrate(d), "pilot")
    root = ET.fromstring(r.bpmn["zm_pilot__rule__approver_matrix.dmn"])
    inputs = [e.findtext(f"{DMN}inputExpression/{DMN}text") for e in root.iter(f"{DMN}input")]
    assert inputs == ["date(signed)", "initiator_groups", "owner_groups"]
    rows = [
        [e.findtext(f"{DMN}text") for e in x.iter(f"{DMN}inputEntry")]
        for x in root.iter(f"{DMN}rule")
    ]
    assert rows == [
        [
            '[date("2026-04-01")..date("2027-03-31")]',
            'contains(?, ",finance__L2,") or contains(?, ",finance__L3,")',
            "",
        ],
        ['> date("2027-03-31")', "", 'contains(?, ",bd__L1__r_west,")'],
        ["", "", ""],
    ]
    # the person's groups reach the engine with the form that names them, not the person
    assert r.routing_vars["start:capex"][2:] == ["signed", "owner_groups"]


def test_a_table_that_asks_waits_for_a_person_who_gives_its_outputs() -> None:
    d = rule_doc()
    t = d["rules"]["approver_matrix"]
    t["rows"].pop()  # no default row: small amounts match nothing
    t["ask"] = {"department": "finance", "level": 2, "or_above": True}
    r = compile(migrate(d), "pilot")
    root = ET.fromstring(r.bpmn["zm_pilot__capex__approval.bpmn"])
    ask = next(x for x in root.iter(f"{BPMN}userTask") if x.get("id") == "pick_approver__ask")
    assert ask.get(f"{OPERATON}candidateGroups") == "finance__L2,finance__L3"
    into = next(f for f in root.iter(f"{BPMN}sequenceFlow") if f.get("targetRef") == ask.get("id"))
    assert into.findtext(f"{BPMN}conditionExpression") == (
        "${execution.getVariable('approver_matrix__level') == null}"
    )
    schema = r.forms["pick_approver__ask"].schema
    assert schema["required"] == ["approver_matrix__level"]
    level = schema["properties"]["approver_matrix__level"]
    assert level["title"] == "Level" and "finance__L3" in level["enum"]
    assert schema["x-zm-show"] == ["region", "category", "amount"]
    assert r.routing_vars["pick_approver__ask"] == ["approver_matrix__level"]
    # an approval the case reaches with nobody chosen goes to who would have been asked
    approval = next(x for x in root.iter(f"{BPMN}userTask") if "__appr_" in x.get("id", ""))
    assert "'finance__L2,finance__L3'" in approval.get(f"{OPERATON}candidateGroups", "")


def test_who_is_asked_sees_the_people_the_table_read_and_their_groups() -> None:
    d = rule_doc()
    d["fields"]["owner"] = {"type": "user", "label": "Owner"}
    d["forms"]["request"]["sections"][0]["rows"].append([{"field": "owner"}])
    t = d["rules"]["approver_matrix"]
    t["inputs"] += ["initiator", "owner"]
    for row in t["rows"]:
        row["when"] += [{"op": "any"}, {"op": "is", "value": {"department": "finance"}}]
    t["ask"] = {"department": "finance", "level": 2}
    schema = compile(migrate(d), "pilot").forms["pick_approver__ask"].schema
    assert schema["x-zm-show"] == [
        *("region", "category", "amount"),
        *("initiator", "initiator_groups", "owner", "owner_groups"),
    ]
