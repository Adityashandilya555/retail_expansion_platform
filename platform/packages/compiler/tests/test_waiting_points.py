"""Issue 844: where a case waits for an approval a release added after it passed the step."""

import copy
import re
from typing import Any

import pytest
from pydantic import ValidationError

from zm_compiler import compile
from zm_compiler.compile import milestone_flag, pass_var
from zm_schema import migrate, validate
from zm_schema.approvals import points
from zm_schema.models import StepRef


def step(id_: str, department: str, **kw: Any) -> dict[str, Any]:
    who = {"department": department, "level": 1}
    return {"id": id_, "name": id_, "performer": who, **kw}


def approved(*needed: list[str] | None, form: str | None = None) -> dict[str, Any]:
    """An approval with one step per entry, level 1 up, each naming those stages."""
    chain = []
    for n, names in enumerate(needed, 1):
        link: dict[str, Any] = {"approver": {"department": "legal", "level": n}}
        chain.append(
            link | ({"needed_by": names} if names else {}) | ({"form": form} if form else {})
        )
    return {"approval": {"chain": chain}}


def stage(key: str, department: str, after: list[str], *tasks: dict[str, Any], **kw: Any) -> Any:
    entry = {"key": key, "name": key.title(), "department": department, "tasks": list(tasks)}
    return entry | ({"after": after} if after else {}) | kw


def document(stages: list[dict[str, Any]], **more: Any) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "org": {
            "departments": [
                {"key": k, "name": k.title(), "levels": [{"n": n, "name": f"L{n}"} for n in (1, 2)]}
                for k in ("bd", "legal")
            ]
        },
        "flows": [
            {
                "key": "launch",
                "name": "Launch",
                "case_label": "Site",
                "case_code": {"pattern": "T-{seq:3}"},
                "start": {"performers": [{"department": "bd", "level": 1}], "form": "start"},
                "stages": stages,
            }
        ],
        "fields": {
            "site": {"type": "text", "label": "Site", "required": True},
            "rent": {"type": "number", "label": "Rent"},
        },
        "forms": {
            "start": {"sections": [{"key": "s", "title": "S", "rows": [[{"field": "site"}]]}]},
            "rent": {"sections": [{"key": "s", "title": "S", "rows": [[{"field": "rent"}]]}]},
        },
        **more,
    }


def bpmn(doc: dict[str, Any], sub: str | None = None) -> str:
    """The main process of the flow, or the sub-flow `sub`'s."""
    release = compile(migrate(copy.deepcopy(doc)), "t")
    key = release.subflow_keys[sub] if sub else release.process_keys["launch"]
    return release.bpmn[f"{key}.bpmn"].decode()


def into(xml: str, node: str) -> set[str]:
    return set(re.findall(rf'sourceRef="(\w+)" targetRef="{node}"', xml))


THREE = [
    stage("bd", "bd", [], step("bd_task", "bd")),
    stage("legal", "legal", ["bd"], step("check", "legal", **approved(None, ["fitout"]))),
    stage("design", "bd", ["bd"], step("recce", "bd")),
    stage("fitout", "bd", ["legal", "design"], step("build", "bd")),
]


def test_a_flow_without_an_approval_compiles_as_before() -> None:
    plain = [stage("bd", "bd", [], step("bd_task", "bd"))]
    assert "zm_pass_" not in (xml := bpmn(document(plain))) and "hold_" not in xml


def test_a_case_waits_before_the_named_stage_and_before_its_end() -> None:
    xml = bpmn(document(THREE))
    assert into(xml, "call_fitout") == {"hold_fitout"}
    assert into(xml, "hold_fitout") == {"join_fitout"}  # after its parallel stages have met
    assert into(xml, "completed_end") == {"hold__end"}
    assert into(xml, "call_design") == {"split_bd"}  # not named: nothing holds it
    assert "zm_pass_fitout') == execution.getProcessDefinitionId()" in xml


def test_a_case_that_starts_on_the_release_may_pass_every_point() -> None:
    start = (
        bpmn(document(THREE)).split('<bpmn:startEvent id="start"')[1].split("</bpmn:startEvent>")[0]
    )
    for point in ("fitout", "_end"):
        assert f"setVariable('zm_pass_{point}', execution.getProcessDefinitionId())" in start


def test_a_stage_and_a_step_of_the_same_key_have_marks_of_their_own() -> None:
    named = StepRef.model_validate({"stage": "legal", "step": "fitout"})
    assert pass_var("fitout") != milestone_flag(named)


def test_an_approval_nobody_named_a_stage_for_holds_the_end_only() -> None:
    xml = bpmn(document([stage("legal", "legal", [], step("check", "legal", **approved(None)))]))
    assert re.findall(r'<bpmn:intermediateCatchEvent id="(hold\w*)"', xml) == ["hold__end"]


@pytest.mark.parametrize("not_met", [None, "wait"])
def test_a_stage_with_a_rule_waits_after_it(not_met: str | None) -> None:
    rule: dict[str, Any] = {"run_if": {"field": "rent", "op": "gt", "value": 5}}
    rule |= {"if_not_met": not_met} if not_met else {}
    legal = step("check", "legal", form="rent", **approved(["fitout"]))
    doc = document([stage("legal", "legal", [], legal),
                    stage("fitout", "bd", ["legal"], step("build", "bd"), **rule)])  # fmt: skip
    xml = bpmn(doc)
    assert into(xml, "call_fitout") == {"hold_fitout"}  # a skipped stage waits for nobody
    assert into(xml, "hold_fitout") == {"run_fitout"} | ({"unruled_fitout"} if not_met else set())
    assert "holdrule_" not in xml


def test_a_rule_on_what_the_approver_fills_is_read_after_the_approval() -> None:
    doc = document([stage("legal", "legal", [],
                          step("check", "legal", **approved(["fitout"], form="rent"))),
                    stage("fitout", "bd", ["legal"], step("build", "bd"),
                          run_if={"field": "rent", "op": "gt", "value": 5})])  # fmt: skip
    xml = bpmn(doc)
    assert into(xml, "run_fitout") == {"holdrule_fitout"}
    assert into(xml, "holdrule_fitout") == {"call_legal"}
    assert into(xml, "call_fitout") == {"hold_fitout"}


def subflow() -> dict[str, Any]:
    inner = [stage("apply", "bd", [], step("form", "bd", **approved(["inspect"]))),
             stage("inspect", "bd", ["apply"], step("visit", "bd"))]  # fmt: skip
    return document([{"key": "permits", "use": "permit"}],
                    subflows={"permit": {"name": "Permit", "stages": inner}})  # fmt: skip


def test_a_sub_flow_has_its_own_points_and_its_approvals_hold_the_flows_end() -> None:
    doc = subflow()
    own = bpmn(doc, "permit")
    assert into(own, "call_inspect") == {"hold_inspect"}
    assert "setVariable('zm_pass_inspect'" in own and "hold__end" not in own
    assert "hold__end" in bpmn(doc) and "hold_inspect" not in bpmn(doc)
    assert points(doc, doc["flows"][0]) == {
        "inspect": ["form__appr_legal_L1"],
        "_end": ["form__appr_legal_L1"],
    }


@pytest.mark.parametrize(
    ("named", "why"),
    [
        ("nowhere", "unknown stage 'nowhere' in flow 'launch'"),
        ("legal", "this is the approval's own stage: name a later one"),
        ("bd", "stage 'bd' starts before 'legal': name a later one"),
    ],
)
def test_only_a_later_stage_of_the_flow_can_be_named(named: str, why: str) -> None:
    stages = copy.deepcopy(THREE)
    stages[1]["tasks"][0]["approval"]["chain"][1]["needed_by"] = [named]
    found = [e for e in validate(document(stages)) if "needed_by" in e.path]
    assert [(e.path, e.message) for e in found] == [
        ("flows[0].stages[1].tasks[0].approval.chain[1].needed_by[0]", why)
    ]
    with pytest.raises(ValidationError):
        bpmn(document(stages))


def test_a_stage_is_named_once() -> None:
    stages = copy.deepcopy(THREE)
    stages[1]["tasks"][0]["approval"]["chain"][1]["needed_by"] = ["fitout", "fitout"]
    assert ["listed twice"] == [e.message for e in validate(document(stages))]
