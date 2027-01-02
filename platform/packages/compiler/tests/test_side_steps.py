"""Issue 507: a step that doesn't hold its stage runs in the case's main process. What the engine
does with it: `apps/api/tests/test_side_steps_integration.py`."""

import copy
from html import unescape
from typing import Any

import pytest

from zm_compiler import compile
from zm_schema import migrate

from .conftest import TWO_STAGE

MAIN, BD = "zm_t__store_launch.bpmn", "zm_t__store_launch__bd.bpmn"


def built(sub_flow: bool = False, **photo: Any) -> dict[str, str]:
    doc = migrate(copy.deepcopy(TWO_STAGE)).model_dump(by_alias=True, exclude_unset=True)
    flow = doc["flows"][0]
    step = {"id": "photo", "name": "Photo", "performer": {"initiator": True}} | photo
    flow["stages"][0]["tasks"].append(step)
    if sub_flow:
        inner = {**flow["stages"][0], "key": "s", "tasks": [{**step, "id": "s1"}]}
        inner["tasks"][0].pop("holds_stage")
        doc["subflows"] = {"sub": {"name": "Sub", "stages": [inner]}}
        flow["stages"].append({"key": "u", "use": "sub", "after": ["bd"]})
    return {k: unescape(v.decode()) for k, v in compile(migrate(doc), "t").bpmn.items()}


def test_the_step_is_in_the_main_process_and_its_stage_only_opens_it() -> None:
    out = built(holds_stage=False)
    assert '<bpmn:userTask id="photo"' in out[MAIN]
    assert '<bpmn:subProcess id="zm_side__photo" name="Photo" triggeredByEvent="true">' in out[MAIN]
    assert '<bpmn:userTask id="photo"' not in out[BD]
    assert '<bpmn:intermediateThrowEvent id="photo" name="Photo opens">' in out[BD]
    # a stage's copy of the case would put back what the step has set since
    assert all("removeVariable('zm_side_photo')" in x for k, x in out.items() if k != MAIN)
    assert "terminateEventDefinition" in out[MAIN]  # one nobody did ends with the case


@pytest.mark.parametrize("how", ["stay_open", "close", "move_to_case"])
def test_each_way_for_it_to_end(how: str) -> None:
    main = built(holds_stage=False, at_stage_end=how)[MAIN]
    assert ("zm_side__photo-close" in main) == (how == "close")
    assert ('id="zm_sides_done"' in main) == (how == "move_to_case")


def test_a_step_that_says_the_default_compiles_as_before() -> None:
    assert built(holds_stage=True) == built()


def test_what_a_stage_and_a_side_step_both_fill_goes_to_the_case_at_once() -> None:
    """A step, a wait's event, a sub-flow's step: none is left for the stage's end."""
    doc = migrate(copy.deepcopy(TWO_STAGE)).model_dump(by_alias=True, exclude_unset=True)
    me = {"performer": {"initiator": True}, "form": "shots"}
    doc["fields"]["shots"] = {"type": "number", "label": "Shots"}
    rows = [[{"field": "shots"}]]
    doc["forms"]["shots"] = {"sections": [{"key": "s", "title": "S", "rows": rows}]}
    sets = [{"field": "shots", "from": "shots"}]
    doc["events"] = [{"key": "came", "label": "Came", "case_code_from": "code", "sets": sets}]
    bd = doc["flows"][0]["stages"][0]
    bd["tasks"] += [
        {"id": "mine", "name": "Mine", **me},
        {"id": "hold", "name": "Hold", "wait": {"event": "came"}},
        {"id": "photo", "name": "Photo", "holds_stage": False, **me},
        {"id": "last", "name": "Last", "performer": {"initiator": True}}
        | {"skip_if": {"field": "shots", "op": "gt", "value": 3}},
    ]
    inner = {
        "key": "s",
        "name": "S",
        "department": "bd",
        "tasks": [{"id": "s1", "name": "S1"} | me],
    }
    doc["subflows"] = {"sub": {"name": "Sub", "stages": [inner]}}
    doc["flows"][0]["stages"].append({"key": "u", "use": "sub", "after": ["bd"]})
    out = {k: unescape(v.decode()) for k, v in compile(migrate(doc), "t").bpmn.items()}
    gives = "'shots', execution.getVariable('shots'))"
    assert out[BD].count(gives) == 2  # as `mine` is done and as the event came; not as photo opens
    assert 'event="complete"' in out["zm_t__sub__sub__s.bpmn"]
    assert "removeVariable('shots')" in out[BD]
    assert "removeVariable('shots')" in out["zm_t__sub__sub.bpmn"]
    assert "removeVariable('shots')" not in out["zm_t__sub__sub__s.bpmn"]  # its sub-flow reads it


def test_a_sub_flow_beside_it_drops_its_flag_too() -> None:
    out = built(sub_flow=True, holds_stage=False)
    assert "removeVariable('zm_side_photo')" in out["zm_t__sub__sub.bpmn"]


# --- issue 775: a step the case may go on without -------------------------------------------------


def lanes(**cost: Any) -> dict[str, str]:
    doc = migrate(copy.deepcopy(TWO_STAGE)).model_dump(by_alias=True, exclude_unset=True)
    doc["fields"]["cost"] = {"type": "number", "label": "Cost", "required": True}
    rows = [[{"field": "cost"}]]
    doc["forms"]["cost"] = {"sections": [{"key": "s", "title": "S", "rows": rows}]}
    me = {"performer": {"initiator": True}}
    late = {"id": "costing", "name": "Costing", "form": "cost", **me} | cost
    big = {"field": "cost", "op": "gt", "value": 3}
    doc["flows"][0]["stages"][0]["tasks"] += [
        {"key": "both", "lanes": [[{"id": "plan", "name": "Plan", **me}], [late]]},
        {"id": "sum", "name": "Sum", "skip_if": big, **me},
    ]
    return {k: unescape(v.decode()) for k, v in compile(migrate(doc), "t").bpmn.items()}


def test_a_step_the_case_may_go_on_without_runs_beside_it_and_its_stage_waits() -> None:
    who = [{"department": "bd", "level": 1}]
    out = lanes(go_on_without=who)
    assert '<bpmn:userTask id="costing"' in out[MAIN]
    assert '<bpmn:userTask id="costing"' not in out[BD]
    assert '<bpmn:intermediateCatchEvent id="costing__go_on"' in out[BD]
    # done in time, the stage's rules read what it filled; the stage never gives that back
    gate = out[BD].split('id="costing__go_on"')[1].split("</bpmn:extensionElements>")[0]
    assert "execution.setVariable('cost', " in gate
    for name in ("cost", "zm_side_costing", "zm_went_on_costing", "zm_open_costing"):
        assert f"removeVariable('{name}')" in out[BD]
    assert "zm_side__costing-close" in out[MAIN]  # unless somebody went on without it


def test_a_lane_nobody_may_go_on_without_compiles_as_before() -> None:
    assert lanes(go_on_without=[]) == lanes()
    assert '<bpmn:userTask id="costing"' in lanes()[BD]
