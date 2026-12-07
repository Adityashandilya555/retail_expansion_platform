"""Decision blocks and parallel lanes compile to matched gateways (#215)."""

import copy
import json
import xml.etree.ElementTree as ET
from typing import Any

import pytest

from zm_compiler import compile
from zm_schema.versioning import upgrade

from .conftest import TWO_STAGE, doc
from .test_compile import EVERY

NS = "{http://www.omg.org/spec/BPMN/20100524/MODEL}"
LEGAL = {"department": "legal", "level": 1}
SET = {"field": "site_name", "op": "is_set"}


def step(task_id: str, **more: Any) -> dict[str, Any]:
    return {"id": task_id, "name": task_id.title(), "performer": LEGAL, **more}


def legal(*items: dict[str, Any]) -> ET.Element:
    """The legal stage's process, its tasks being `items`."""
    data = copy.deepcopy(TWO_STAGE)
    data["schema_version"] = 4
    data["flows"][0]["stages"][1]["tasks"] = list(items)
    xml = compile(doc(data), "t").bpmn["zm_t__store_launch__legal.bpmn"]
    return ET.fromstring(xml)


def flows(root: ET.Element) -> list[tuple[str, str, str | None]]:
    out = []
    for f in root.iter(f"{NS}sequenceFlow"):
        cond = f.find(f"{NS}conditionExpression")
        out.append((f.get("sourceRef"), f.get("targetRef"), None if cond is None else cond.text))
    return out


def gateway(root: ET.Element, gw_id: str) -> ET.Element:
    return next(g for g in root.iter() if g.get("id") == gw_id)


def default_target(root: ET.Element, gw_id: str) -> str:
    fid = gateway(root, gw_id).get("default")
    return next(f.get("targetRef") for f in root.iter(f"{NS}sequenceFlow") if f.get("id") == fid)


def test_first_is_an_exclusive_gateway_whose_default_is_otherwise() -> None:
    d = {
        "key": "spend",
        "name": "Spend",
        "branches": [{"label": "Big", "when": SET, "steps": [step("cfo")]}],
        "otherwise": [step("note")],
    }
    root = legal(step("intake"), d, step("after"))
    assert gateway(root, "spend").tag == f"{NS}exclusiveGateway"
    out = [(t, c) for s, t, c in flows(root) if s == "spend"]
    assert [t for t, c in out if c] == ["cfo"]
    assert default_target(root, "spend") == "note"
    assert ("cfo", "after", None) in flows(root) and ("note", "after", None) in flows(root)
    # an empty otherwise goes on to the next step
    d["otherwise"] = []
    assert default_target(legal(step("intake"), d, step("after")), "spend") == "after"


def test_all_runs_each_branch_that_holds_and_otherwise_when_none_does() -> None:
    d = {
        "key": "kit",
        "name": "Kit",
        "mode": "all",
        "branches": [
            {"label": "Laptop", "when": SET, "steps": [step("it")]},
            {"label": "Desk", "when": {"not": SET}, "steps": [step("facilities")]},
        ],
        "otherwise": [step("nothing")],
    }
    root = legal(step("intake"), d, step("after"))
    assert gateway(root, "kit__split").tag == f"{NS}parallelGateway"
    assert sorted(t for s, t, _ in flows(root) if s == "kit__split") == [
        "kit__b0",
        "kit__b1",
        "kit__b2",
    ]
    for lane, task in enumerate(["it", "facilities", "nothing"]):
        gw = f"kit__b{lane}"
        assert [t for s, t, c in flows(root) if s == gw and c] == [task]
        assert default_target(root, gw) == f"{gw}_end"  # not needed: straight to the join
        assert (task, f"{gw}_end", None) in flows(root)
        assert (f"{gw}_end", "kit__join", None) in flows(root)
    otherwise = next(c for s, t, c in flows(root) if s == "kit__b2" and c)
    held = [next(c for s, _, c in flows(root) if s == f"kit__b{i}" and c) for i in (0, 1)]
    assert otherwise == "${" + " && ".join(f"!({c[2:-1]})" for c in held) + "}"  # none held
    assert ("kit__join", "after", None) in flows(root)
    assert not list(root.iter(f"{NS}inclusiveGateway"))


def test_lanes_hold_sequences_with_approvals_and_loops() -> None:
    approval = {"chain": [{"approver": LEGAL}], "allow_self": True}
    lanes = {
        "key": "both",
        "lanes": [
            [step("draft", approval=approval)],
            [
                step("setup"),
                step(
                    "check",
                    outcomes=[
                        {"id": "ok", "label": "OK"},
                        {"id": "redo", "label": "Redo", "to": "setup"},
                    ],
                ),
            ],
        ],
    }
    root = legal(lanes, step("after"))
    f = flows(root)
    assert ("both", "both__split", None) in f
    assert sorted(t for s, t, _ in f if s == "both__split") == ["draft", "setup"]
    approve = next(t for s, t, c in f if s == "draft__appr_legal_L1_gw" and c and "approve" in c)
    assert approve == "both__lane0"  # the approval ends its lane
    assert ("check_gw", "setup") in [(s, t) for s, t, _ in f]  # the rework loop, in its lane
    assert sorted(s for s, t, _ in f if t == "both__join") == ["both__lane0", "both__lane1"]
    assert ("both__join", "after", None) in f


def test_a_default_flow_from_a_gateway_that_is_not_exclusive_is_a_compile_error() -> None:
    from zm_compiler.bpmn import CompileError, Proc

    p = Proc("p", "P", startable=False)
    p.node("a", "start", "A")
    p.node("b", "end", "B")
    with pytest.raises(CompileError, match="exclusive gateway"):
        p.flow("a", "b", default=True)


def test_a_start_case_step_in_a_lane_runs_and_waits_there() -> None:
    """#215 with #223: a start-case step is a step of a lane like any other; its wait sits
    between it and the lane's end."""
    data = upgrade(json.loads(EVERY.read_text()))
    tasks = data["flows"][0]["stages"][0]["tasks"]
    i = next(i for i, t in enumerate(tasks) if t.get("id") == "bd_open_follow_up")
    peers = next(t for t in tasks if t.get("id") == "bd_peers")
    tasks[i] = {"key": "follow", "lanes": [[tasks[i]], [peers]]}
    tasks.remove(peers)
    root = ET.fromstring(compile(doc(data), "ec").bpmn["zm_ec__every__bd.bpmn"])
    found = {(s, t) for s, t, _ in flows(root)}
    assert ("follow__split", "bd_open_follow_up") in found
    assert ("bd_open_follow_up", "bd_open_follow_up_wait") in found
    assert ("bd_open_follow_up_wait", "follow__lane0") in found
