"""Multi-person steps (issue 218): N-of-M approval steps and for-each blocks."""

import copy
import xml.etree.ElementTree as ET
from typing import Any

import pytest

from zm_compiler import compile
from zm_schema import validate
from zm_schema.blocks import for_each_count, for_each_items

from .conftest import TWO_STAGE, doc, unmarked

LEGAL = "zm_t__store_launch__legal.bpmn"
NS = {"bpmn": "http://www.omg.org/spec/BPMN/20100524/MODEL"}
STEP = "legal_review__appr_legal_L2"
OPTIONS = [{"id": f"s{i}", "label": f"Store {i}"} for i in (1, 2, 3)]


def n_of_m(mode: str = "at_least", **step: Any) -> dict[str, Any]:
    """Legal's review, then an approval by `of` (3) Legal L2 people: `k` (2) of them, or all."""
    data = copy.deepcopy(TWO_STAGE)
    data["schema_version"] = 6
    link = {"approver": {"department": "legal", "level": 2}, "mode": mode, "of": 3}
    if mode == "at_least":
        link["k"] = 2
    data["flows"][0]["stages"][1]["tasks"][0]["approval"] = {
        "chain": [link | step],
        "allow_self": True,
    }
    return data


def per_store(kind: str = "multi_select") -> dict[str, Any]:
    """A `stores` field on the start form; Legal reviews each store's fit-out, then decides."""
    data = copy.deepcopy(TWO_STAGE)
    data["schema_version"] = 6
    field: dict[str, Any] = {"type": kind, "label": "Stores"}
    if kind != "line_items":
        field["options"] = OPTIONS
    data["fields"]["stores"] = field
    data["forms"]["start"]["sections"][0]["rows"].append([{"field": "stores"}])
    legal = data["flows"][0]["stages"][1]
    review = {
        "id": "fit_out",
        "name": "Fit-out review",
        "performer": {"department": "legal", "level": 1, "or_above": True},
    }
    legal["tasks"] = [
        {"key": "each_store", "for_each": "stores", "steps": [review]},
        *legal["tasks"],
    ]
    return data


def _root(data: dict[str, Any]) -> ET.Element:
    return ET.fromstring(compile(doc(data), "t").bpmn[LEGAL])


@pytest.mark.parametrize(("mode", "k"), [("at_least", 2), ("all", 3)])
def test_an_n_of_m_step_is_a_multi_instance_ended_by_k_approvals_or_one_no(
    mode: str, k: int
) -> None:
    root = _root(n_of_m(mode))
    task = root.find(f".//bpmn:userTask[@id='{STEP}']", NS)
    assert task is not None
    assert task.get("{http://operaton.org/schema/1.0/bpmn}candidateGroups") == "legal__L2"
    mi = task.find("bpmn:multiInstanceLoopCharacteristics", NS)
    assert mi is not None and mi.get("isSequential") is None  # parallel
    assert mi.find("bpmn:loopCardinality", NS).text == "3"  # type: ignore[union-attr]
    assert (
        mi.find("bpmn:completionCondition", NS).text  # type: ignore[union-attr]
        == f"${{{STEP}_ap >= {k} || {STEP}_rj >= 1}}"
    )
    xml = compile(doc(n_of_m(mode)), "t").bpmn[LEGAL].decode()
    # each completion counts its answer; every way in starts both counts at 0
    assert xml.count('<operaton:taskListener event="complete"') == 2
    assert f"{STEP}_ap + ({STEP}_outcome == 'approve' ? 1 : 0)" in xml
    ways_in = [f for f in root.iter(f"{{{NS['bpmn']}}}sequenceFlow") if f.get("targetRef") == STEP]
    assert ways_in
    for f in ways_in:
        listeners = [x.get("expression") for x in f.iter() if x.get("event") == "take"]
        assert listeners == [
            f"${{execution.setVariable('{STEP}_ap', 0)}}",
            f"${{execution.setVariable('{STEP}_rj', 0)}}",
        ]
    name = task.get("name") or ""
    assert name.endswith("(2 of 3)" if mode == "at_least" else "(all 3)")


def test_mode_one_and_no_for_each_add_nothing() -> None:
    plain = compile(doc(n_of_m("one", of=None)), "t").bpmn[LEGAL]
    assert b"multiInstance" not in plain and b"subProcess" not in plain
    assert b"taskListener" not in unmarked(plain)


@pytest.mark.parametrize("kind", ["multi_select", "checklist", "line_items"])
def test_a_for_each_is_a_multi_instance_subprocess_over_the_fields_count(kind: str) -> None:
    release = compile(doc(per_store(kind)), "t")
    root = ET.fromstring(release.bpmn[LEGAL])
    sub = root.find(".//bpmn:subProcess[@id='each_store']", NS)
    assert sub is not None
    card = sub.find("bpmn:multiInstanceLoopCharacteristics/bpmn:loopCardinality", NS)
    assert card is not None and card.text == "${stores_count == null ? 0 : stores_count}"
    assert sub.find("bpmn:userTask[@id='fit_out']", NS) is not None
    assert root.find("bpmn:process/bpmn:userTask[@id='fit_out']", NS) is None  # inside only
    xml = release.bpmn[LEGAL].decode()
    assert 'sourceRef="start" targetRef="each_store"' in xml
    assert 'sourceRef="each_store" targetRef="legal_review"' in xml
    assert 'sourceRef="each_store__fe_start" targetRef="fit_out"' in xml
    assert 'sourceRef="fit_out" targetRef="each_store__fe_end"' in xml
    # the start form sends the count, and the sub-process has a diagram of its own
    assert "stores_count" in release.routing_vars["start:store_launch"]
    assert 'bpmnElement="each_store" isExpanded="false"' in xml
    assert 'id="plane_each_store" bpmnElement="each_store"' in xml


def test_items_and_counts_agree_for_each_field_type() -> None:
    picked = ["s3", "s1"]
    assert for_each_items({"options": OPTIONS}, picked) == ["Store 3", "Store 1"]
    ticked = {"s3": "yes", "s1": "yes", "s2": "no"}
    assert for_each_items({"options": OPTIONS}, ticked) == ["Store 1", "Store 3"]
    rows = [{"label": "Pune", "amount": 1}, {"label": "Goa", "amount": 2}]
    assert for_each_items({}, rows) == ["Pune", "Goa"]
    for value in (picked, ticked, rows):
        assert for_each_count(value) == len(for_each_items({"options": OPTIONS}, value))
    assert for_each_count(None) == 0


def _paths(data: dict[str, Any]) -> list[str]:
    return [e.path for e in validate(data)]


AT = "flows[0].stages[1].tasks[0].approval.chain[0]"


@pytest.mark.parametrize(
    ("step", "path"),
    [
        ({"mode": "at_least", "of": 3, "k": None}, f"{AT}.k"),
        ({"mode": "at_least", "of": 3, "k": 4}, f"{AT}.k"),
        ({"mode": "all", "of": None}, f"{AT}.of"),
        ({"mode": "all", "of": 3, "k": 2}, f"{AT}.k"),
        ({"mode": "one", "of": 3}, f"{AT}.of"),
    ],
)
def test_of_and_k_must_fit_the_mode(step: dict[str, Any], path: str) -> None:
    data = n_of_m()
    link = data["flows"][0]["stages"][1]["tasks"][0]["approval"]["chain"][0]
    link.pop("k", None)
    link.update(step)
    assert path in _paths(data)


def test_a_field_approver_is_one_person() -> None:
    data = n_of_m()
    data["fields"]["boss"] = {"type": "user", "label": "Boss"}
    data["forms"]["start"]["sections"][0]["rows"].append([{"field": "boss"}])
    link = data["flows"][0]["stages"][1]["tasks"][0]["approval"]["chain"][0]
    link["approver"] = {"from_field": "boss"}
    assert f"{AT}.mode" in _paths(data)


EACH = "flows[0].stages[1].tasks[0]"


def test_a_for_each_needs_a_list_field_filled_before_it() -> None:
    data = per_store()
    data["flows"][0]["stages"][1]["tasks"][0]["for_each"] = "site_name"
    assert f"{EACH}.for_each" in _paths(data)
    data = per_store()
    data["forms"]["start"]["sections"][0]["rows"].pop()  # nothing fills `stores` now
    assert f"{EACH}.for_each" in _paths(data)


def test_steps_inside_a_for_each_cant_leave_it_or_end_the_stage() -> None:
    data = per_store()
    review = data["flows"][0]["stages"][1]["tasks"][0]["steps"][0]
    review["outcomes"] = [{"id": "skip", "label": "Skip", "to": "legal_review"}]
    assert f"{EACH}.steps[0].outcomes[0].to" in _paths(data)
    review["outcomes"] = [{"id": "skip", "label": "Skip", "to": "@end"}]
    assert any("can't end the stage" in e.message for e in validate(data))
    review["outcomes"] = [{"id": "stop", "label": "Stop", "to": "@close"}]
    assert _paths(data) == []  # closing the case is fine: the error leaves the sub-process


def test_inside_a_for_each_no_n_of_m_no_case_opened_no_end_stage_and_no_nesting() -> None:
    data = per_store()
    review = data["flows"][0]["stages"][1]["tasks"][0]["steps"][0]
    review["approval"] = {
        "chain": [{"approver": {"department": "legal", "level": 2}, "mode": "all", "of": 2}],
        "on_reject": "end_stage",
        "allow_self": True,
    }
    paths = _paths(data)
    assert f"{EACH}.steps[0].approval.chain[0].mode" in paths
    assert f"{EACH}.steps[0].approval.on_reject" in paths
    data = per_store()
    steps = data["flows"][0]["stages"][1]["tasks"][0]["steps"]
    steps.append({"key": "again", "for_each": "stores", "steps": [copy.deepcopy(steps[0])]})
    steps[1]["steps"][0]["id"] = "fit_out_2"
    assert f"{EACH}.steps[1]" in _paths(data)


def test_a_for_each_key_is_a_block_key() -> None:
    data = per_store()
    data["flows"][0]["stages"][1]["tasks"][0]["key"] = "fit_out"
    assert f"{EACH}.key" in _paths(data)


def test_inside_a_for_each_an_approval_is_one_step_and_sets_no_approved_status() -> None:
    """Review of issue 218: a chain's rounds are per task id, not per item, and one item's
    approval doesn't approve the case."""
    data = per_store()
    review = data["flows"][0]["stages"][1]["tasks"][0]["steps"][0]
    review["approval"] = {
        "chain": [
            {"approver": {"department": "legal", "level": 1}},
            {"approver": {"department": "legal", "level": 2}},
        ],
        "sets_status": {"approved": "ok"},
        "allow_self": True,
    }
    paths = _paths(data)
    assert f"{EACH}.steps[0].approval.chain" in paths
    assert f"{EACH}.steps[0].approval.sets_status.approved" in paths


def test_nothing_inside_a_for_each_reads_a_field_filled_inside_it() -> None:
    """Review of issue 218: every item writes the block's fields to the one case at once."""
    data = per_store()
    data["fields"]["amount"] = {"type": "number", "label": "Amount"}
    data["fields"]["owner"] = {"type": "user", "label": "Owner"}
    data["forms"]["quote"] = {
        "sections": [
            {"key": "q", "title": "Q", "rows": [[{"field": "amount"}, {"field": "owner"}]]}
        ]
    }
    steps = data["flows"][0]["stages"][1]["tasks"][0]["steps"]
    steps[0]["form"] = "quote"
    steps[0]["approval"] = {
        "chain": [
            {
                "approver": {"department": "legal", "level": 2},
                "when": {"field": "amount", "op": "gt", "value": 1000000},
            }
        ],
        "allow_self": True,
    }
    steps.append(
        {"id": "sign", "name": "Sign", "performer": {"from_field": "owner"}, "show": ["amount"]}
    )
    paths = _paths(data)
    assert f"{EACH}.steps[0].approval.chain[0].when.field" in paths
    assert f"{EACH}.steps[1].performer.from_field" in paths
    assert f"{EACH}.steps[1].show[0]" in paths
    assert any("every item overwrites it" in e.message for e in validate(data))


def test_an_approval_inside_a_for_each_shows_no_answer_another_item_may_have_overwritten() -> None:
    """Review of issue 218: the panel reads the case's latest values, and every item writes the
    block's fields there, so item A's approver would see item B's amount. It keeps what was
    filled before the block; outside a for-each the approved task's answers stay."""
    data = per_store()
    data["fields"]["amount"] = {"type": "number", "label": "Amount"}
    data["forms"]["quote"] = {
        "sections": [{"key": "q", "title": "Q", "rows": [[{"field": "amount"}]]}]
    }
    review = data["flows"][0]["stages"][1]["tasks"][0]["steps"][0]
    review |= {
        "form": "quote",
        "show": ["site_name"],
        "approval": {
            "chain": [{"approver": {"department": "legal", "level": 2}}],
            "allow_self": True,
        },
    }
    forms = compile(doc(data), "t").forms
    assert forms["fit_out__appr_legal_L2"].schema["x-zm-show"] == ["site_name"]
    assert forms["fit_out"].schema["properties"].keys() >= {"amount"}  # still filled per item
    outside = copy.deepcopy(data)
    legal = outside["flows"][0]["stages"][1]
    legal["tasks"] = [review, *legal["tasks"][1:]]
    shown = compile(doc(outside), "t").forms["fit_out__appr_legal_L2"].schema["x-zm-show"]
    assert shown == ["site_name", "amount"]


def test_a_wait_inside_a_for_each_and_a_withdraw_beside_it_compile_together() -> None:
    """Issues 218 and 220 together: a wait step inside a for-each is a timer inside the
    sub-process; the withdraw event subprocess stays at the main process's top level."""
    data = per_store()
    data["flows"][0]["controls"] = {"withdraw": {"who": [{"initiator": True}]}}
    block = data["flows"][0]["stages"][1]["tasks"][0]
    block["steps"].insert(0, {"id": "settle", "name": "Settle in", "wait": {"after": "P1D"}})
    assert validate(data) == []
    release = compile(doc(data), "t")
    root = ET.fromstring(release.bpmn[LEGAL])
    sub = root.find(".//bpmn:subProcess[@id='each_store']", NS)
    assert sub is not None
    assert sub.find("bpmn:intermediateCatchEvent[@id='settle']", NS) is not None
    xml = release.bpmn[LEGAL].decode()
    assert 'sourceRef="each_store__fe_start" targetRef="settle"' in xml
    assert 'sourceRef="settle" targetRef="fit_out"' in xml
    main = ET.fromstring(release.bpmn["zm_t__store_launch.bpmn"])
    assert main.find("bpmn:process/bpmn:subProcess[@id='withdraw']", NS) is not None


def test_a_rule_on_a_lists_total_gets_it_from_the_form_that_fills_it() -> None:
    """#214: `{sum}` and `{count}` read `<field>_sum` and `<field>_count`, sent with the form."""
    data = per_store("line_items")
    legal = data["flows"][0]["stages"][1]
    legal["tasks"] = legal["tasks"][1:]  # no for-each: only the rules need the variables
    plain = compile(doc(copy.deepcopy(data)), "t")
    assert not [n for n in plain.routing_vars["start:store_launch"] if n.startswith("stores")]
    legal["tasks"][0]["skip_if"] = {
        "any": [
            {"sum": "stores", "op": "lt", "value": 1000},
            {"count": "stores", "op": "eq", "value": 0},
        ]
    }
    release = compile(doc(data), "t")
    assert release.routing_vars["start:store_launch"][-2:] == ["stores_count", "stores_sum"]
    xml = release.bpmn[LEGAL].decode()
    assert "(stores_sum != null &amp;&amp; stores_sum &lt; 1000)" in xml
    assert "((stores_count == null ? 0 : stores_count) == 0)" in xml
