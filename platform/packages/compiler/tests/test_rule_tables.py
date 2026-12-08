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
