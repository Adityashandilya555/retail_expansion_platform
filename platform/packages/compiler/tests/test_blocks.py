"""Decision blocks and parallel lanes compile to matched gateways (#215)."""

import copy
import json
import xml.etree.ElementTree as ET
from typing import Any

import pytest
from pydantic import TypeAdapter

from zm_compiler import Release, compile
from zm_schema.blocks import asked_field
from zm_schema.conditions import engine_value, evaluate, turns_on
from zm_schema.forms import submission_errors
from zm_schema.models import Condition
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
    data["schema_version"] = 9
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


# ── a rule that asks for an empty field first (issue 492) ──


def asking(field: str = "site_name", **more: Any) -> dict[str, Any]:
    ask = {"ask": {"department": "legal", "level": 1}}
    return {"field": field, "op": "eq", "value": "x", "if_empty": ask, **more}


EMPTY = "(site_name == null || site_name == '')"
MATCH = "(site_name == null || site_name == '' || {0})"
IS_X = "(site_name != null && site_name != '' && site_name == 'x')"


def test_a_rule_asks_before_it_is_read_and_reads_it_again() -> None:
    root = legal(step("a", skip_if=asking()), step("b"))
    out = [(t, c) for s, t, c in flows(root) if s == "a_skip"]
    turns_on = f"({EMPTY} && {MATCH.format(IS_X)} && !({IS_X}))"
    # the way to who is asked comes first: the engine takes the first way that holds
    assert out == [
        ("a__ask0_site_name", f"${{{turns_on}}}"),
        ("a", f"${{!({IS_X})}}"),
        ("b", f"${{{IS_X}}}"),
    ]
    assert ("a__ask0_site_name", "a_skip", None) in flows(root)
    asks = gateway(root, "a__ask0_site_name")
    assert asks.get("name") == "A"
    assert asks.get("{http://operaton.org/schema/1.0/bpmn}candidateGroups") == "legal__L1"


def test_every_kind_of_rule_a_case_can_wait_at_asks() -> None:
    chain = [{"approver": LEGAL}, {"approver": LEGAL, "when": asking()}]
    branch = {"label": "X", "when": asking(), "steps": [step("c")]}
    other = {"label": "Y", "when": asking(), "steps": [step("e")]}
    for item, gw, asks, rest in (
        (
            step("a", route=[{"label": "X", "when": asking(), "to": "b"}]),
            "a_gw",
            "a__ask1_site_name",
            2,
        ),
        (
            step("a", approval={"chain": chain}),
            "a__appr_legal_L1_1_when",
            "a__ask3_site_name",
            2,
        ),
        ({"key": "d", "name": "D", "branches": [branch]}, "d", "d__ask0_site_name", 2),
        # asked before the branches split, once
        (
            {"key": "d", "name": "D", "mode": "all", "branches": [branch, other]},
            "d",
            "d__ask0_site_name",
            1,
        ),
    ):
        items = [item] if gw != "d" else [step("a"), item]
        root = legal(*items, step("b"))
        ways = [t for s, t, _ in flows(root) if s == gw]
        assert ways[0] == asks and (asks, gw, None) in flows(root), ways
        assert len([w for w in ways if w != asks]) == rest, ways
        assert len([n for n in root.iter() if n.get("id") == asks]) == 1


def test_who_is_asked_gets_the_field_alone_required() -> None:
    data = copy.deepcopy(TWO_STAGE)
    data["schema_version"] = 7
    data["flows"][0]["stages"][1]["tasks"] = [step("a", skip_if=asking()), step("b")]
    release = compile(doc(data), "t")
    schema = release.forms["a__ask0_site_name"].schema
    assert list(schema["properties"]) == schema["required"] == ["site_name"]
    assert release.routing_vars["a__ask0_site_name"] == ["site_name"]


def test_a_rule_that_is_settled_without_the_field_asks_nobody() -> None:
    """Only a rule the empty field decides stops the case: `any` with a part that holds doesn't."""
    settled = {"any": [SET | {"field": "city"}, asking()]}
    types = {"site_name": "text", "city": "text"}
    cond: Any = TypeAdapter(Condition).validate_python(settled)
    asks = turns_on(cond, "site_name")
    assert evaluate(asks, {"city": "Pune"}, types) is False
    assert evaluate(asks, {}, types) is True
    assert evaluate(asks, {"site_name": "y"}, types) is False
    negated: Any = TypeAdapter(Condition).validate_python({"not": settled})
    assert evaluate(turns_on(negated, "site_name"), {}, types) is True
    assert evaluate(turns_on(negated, "site_name"), {"city": "Pune"}, types) is False


GROUPS = "{http://operaton.org/schema/1.0/bpmn}candidateGroups"


@pytest.mark.parametrize("mode", ["first", "all"])
def test_each_rule_of_a_gateway_asks_whom_it_names(mode: str) -> None:
    """Review of #624: a second branch naming someone else opened the first one's step."""
    whom = [LEGAL, {"department": "bd", "level": 1}, LEGAL]
    branches = [
        {"label": k, "when": asking(value=k, if_empty={"ask": who}), "steps": [step(k)]}
        for k, who in zip("xyz", whom, strict=True)
    ]
    decision = {"key": "d", "name": "D", "mode": mode, "branches": branches}
    root = legal(step("a"), decision, step("b"))
    # one person keeps the name it always had; only the second gets a number
    first, second = "d__ask0_site_name", "d__ask0_1_site_name"
    assert [t for s, t, _ in flows(root) if s == "d" and "__ask" in t] == [first, second, first]
    assert [gateway(root, k).get(GROUPS) for k in (first, second)] == ["legal__L1", "bd__L1"]
    for key in (first, second):
        assert asked_field(key) == "site_name"
        assert flows(root).count((key, "d", None)) == 1
        assert len([n for n in root.iter() if n.get("id") == key]) == 1


def with_fields(fields: dict[str, Any], *items: dict[str, Any]) -> Release:
    """A release whose start form has `fields` too, its legal stage's tasks being `items`."""
    data = copy.deepcopy(TWO_STAGE)
    data["schema_version"] = 8
    data["fields"] |= {k: {"label": k.title()} | f for k, f in fields.items()}
    data["forms"]["start"]["sections"][0]["rows"] += [[{"field": k}] for k in fields]
    data["flows"][0]["stages"][1]["tasks"] = list(items)
    return compile(doc(data), "t")


@pytest.mark.parametrize("limit", [None, 20, 9000])
def test_who_is_asked_gives_a_text_the_rule_reads_as_filled(limit: int | None) -> None:
    """Review of #624: "" passed the form, and a text the engine can't hold reads as empty: the
    rule asked again and again."""
    note = {"type": "text"} | ({"validate": {"max_length": limit}} if limit else {})
    release = with_fields({"note": note}, step("a", skip_if=asking("note")), step("b"))
    schema = release.forms["a__ask0_note"].schema

    def problems(value: str) -> list[str]:
        return [e["message"] for e in submission_errors(schema, {"note": value})]

    assert problems("") == ["Required"] and problems("x") == []
    assert problems("  ") == []  # a value to every rule and form, so nothing is asked again
    most = min(limit or 4000, 4000)
    assert problems("x" * most) == []
    assert problems("x" * (most + 1)) == [f"At most {most} characters"]


def test_a_checklist_answered_with_nothing_ticked_is_asked_once() -> None:
    """Review of #624: every item `no` or `na` is an answer, though the rule finds none ticked."""
    options = [{"id": "gst", "label": "GST"}, {"id": "pan", "label": "PAN"}]
    papers = {"type": "checklist", "options": options}
    rule = asking("papers", op="contains", value="gst")
    release = with_fields({"papers": papers}, step("a", skip_if=rule), step("b"))
    schema = release.forms["a__ask0_papers"].schema
    none_ticked = {"gst": "no", "pan": "na"}
    assert submission_errors(schema, {"papers": none_ticked}) == []
    assert submission_errors(schema, {"papers": {}}) != []
    root = ET.fromstring(release.bpmn["zm_t__store_launch__legal.bpmn"])
    [way] = [c for _, t, c in flows(root) if t == "a__ask0_papers"]
    assert str(way).startswith("${papers != ',,' && ")
    assert engine_value(none_ticked) == ",,"
    assert engine_value({}) is None  # nobody answered: that one is asked for


def test_an_answer_sends_the_computed_fields_that_read_it() -> None:
    """Review of #624: directly or through another, and only those a rule reads (D5)."""
    fields = {
        "amount": {"type": "currency"},
        "tax": {"type": "computed", "formula": "amount * 0.18"},
        "total": {"type": "computed", "formula": "amount + tax"},
        "unread": {"type": "computed", "formula": "tax * 2"},
    }
    small = {"op": "lt", "value": 5}
    release = with_fields(
        fields,
        step("a", skip_if=asking("amount") | small),
        step("b", skip_if={"field": "total"} | small),
        step("c", skip_if={"field": "tax"} | small),
    )
    assert release.routing_vars["a__ask0_amount"] == ["amount", "tax", "total"]


def stages_asking(*whom: dict[str, Any], split: int = 1) -> Release:
    """Legal's stages, the first `split` of them in the flow and the rest in a sub-flow, each with
    the decision `d` over the site name, asking the next of `whom`."""
    data = copy.deepcopy(TWO_STAGE)
    data["schema_version"] = 9
    flow = data["flows"][0]
    stage = flow["stages"].pop(1)

    def asks(n: int, who: dict[str, Any]) -> dict[str, Any]:
        rule = asking(if_empty={"ask": who})
        branches = [{"label": "Yes", "when": rule, "steps": [step(f"yes{n}")]}]
        decision = {"key": "d", "name": f"D{n}", "branches": branches}
        key = {"key": f"legal{n}", "name": f"Legal {n}"}
        return stage | key | {"tasks": [step(f"ask{n}", form="start"), decision]}

    made = [asks(n, who) for n, who in enumerate(whom)]
    flow["stages"] += made[:split]
    if made[split:]:
        first = [{k: v for k, v in s.items() if k != "after"} for s in made[split:]]
        data["subflows"] = {"shared": {"name": "Shared", "stages": first}}
        flow["stages"].append({"key": "sub1", "use": "shared", "after": ["legal0"]})
    return compile(doc(data), "t")


@pytest.mark.parametrize("other", [LEGAL, {"department": "bd", "level": 1}])
@pytest.mark.parametrize("split", [2, 1])
def test_a_decision_key_two_stages_use_asks_in_each(other: dict[str, Any], split: int) -> None:
    """Review of #624: the second stage's way led to a step only the first one had."""
    release = stages_asking(LEGAL, other, split=split)
    unit = "store_launch" if split == 2 else "sub__shared"
    ids = ["d__ask0_site_name", f"d__ask0_site_name.{unit}.legal1"]  # the first keeps its name
    found = {
        t.get("id"): (name, t.get(GROUPS))
        for name, xml in release.bpmn.items()
        for t in ET.fromstring(xml).iter(f"{NS}userTask")
        if "__ask" in str(t.get("id"))
    }
    assert sorted(found) == sorted(ids)
    assert [found[k][0].split("__")[-1] for k in ids] == ["legal0.bpmn", "legal1.bpmn"]
    assert found[ids[1]][1] == f"{other['department']}__L1"
    for key in ids:
        assert asked_field(key) == "site_name"
        assert key in release.forms and release.routing_vars[key] == ["site_name"]
