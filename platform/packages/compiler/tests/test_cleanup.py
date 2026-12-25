"""Cleanup when a case closes after work was done (issue 247): compensation in the main process."""

import copy
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

from lxml import etree

from zm_compiler import compile
from zm_schema import validate

from .conftest import TWO_STAGE, cleaned, doc

MAIN = "zm_t__store_launch.bpmn"
NS = {"bpmn": "http://www.omg.org/spec/BPMN/20100524/MODEL"}
OP = "{http://operaton.org/schema/1.0/bpmn}"
XSD = (
    Path(__file__).parents[4]
    / "engine/src/main/resources/org/operaton/bpm/engine/impl/bpmn/parser/BPMN20.xsd"
)


def main() -> ET.Element:
    return ET.fromstring(compile(doc(cleaned()), "t").bpmn[MAIN])


def test_each_stage_with_cleanup_gets_a_compensation_boundary_and_handler() -> None:
    root = main()
    for k in ("bd", "legal"):
        boundary = root.find(f".//bpmn:boundaryEvent[@id='undo-{k}']", NS)
        assert boundary is not None and boundary.get("attachedToRef") == f"call_{k}"
        assert boundary.find("bpmn:compensateEventDefinition", NS) is not None
        link = root.find(f".//bpmn:association[@sourceRef='undo-{k}']", NS)
        assert link is not None and link.get("targetRef") == f"cleanup-{k}"
        handler = root.find(f".//bpmn:callActivity[@id='cleanup-{k}']", NS)
        assert handler is not None and handler.get("isForCompensation") == "true"
        assert handler.get("calledElement") == f"zm_t__store_launch__{k}__cleanup"
        # the engine ignores asyncBefore on a compensation handler: the cleanup's start is async
        assert handler.get(f"{OP}asyncBefore") is None
        # a handler is started by the throw only: no sequence flow touches it
        flows = root.findall(".//bpmn:sequenceFlow", NS)
        assert all(f"cleanup-{k}" not in (f.get("sourceRef"), f.get("targetRef")) for f in flows)
    assert root.find(".//bpmn:boundaryEvent[@id='undo-design']", NS) is None


def test_a_close_is_thrown_on_to_an_event_subprocess_that_cleans_up_then_ends() -> None:
    root = main()
    xml = ET.tostring(root).decode()
    for k in ("bd", "legal", "design"):
        # the boundary marks the case closing and throws CLOSING_<k> in the process scope
        end = root.find(f"bpmn:process/bpmn:endEvent[@id='closed_{k}_end']", NS)
        assert end is not None
        thrown = end.find("bpmn:errorEventDefinition", NS)
        assert thrown is not None and thrown.get("errorRef") == f"Error_CLOSING_{k}"
        assert f"case_status', 'closing:{k}'" in ET.tostring(end).decode()
        assert f'sourceRef="closed_{k}" targetRef="closed_{k}_end"' in xml
        # an interrupting event subprocess catches it: it cancels every running stage first
        sub = root.find(f"bpmn:process/bpmn:subProcess[@id='close-{k}']", NS)
        assert sub is not None and sub.get("triggeredByEvent") == "true"
        start = sub.find("bpmn:startEvent", NS)
        assert start is not None and start.get("isInterrupting") == "true"
        caught = start.find("bpmn:errorEventDefinition", NS)
        assert caught is not None and caught.get("errorRef") == f"Error_CLOSING_{k}"
        throw = sub.find(f"bpmn:intermediateThrowEvent[@id='close-{k}-cleanup']", NS)
        assert throw is not None
        definition = throw.find("bpmn:compensateEventDefinition", NS)
        assert definition is not None and definition.get("waitForCompletion") == "true"
        done = sub.find(f"bpmn:endEvent[@id='close-{k}_end']", NS)
        assert done is not None and f"case_status', 'closed:{k}'" in ET.tostring(done).decode()


def test_the_compiled_flow_is_valid_bpmn() -> None:
    """Operaton validates a deployment against BPMN20.xsd (ENGINE-09005): an association (an
    artifact) must come after every flow element of its process."""
    schema = etree.XMLSchema(etree.parse(str(XSD)))
    for name, bpmn in compile(doc(cleaned()), "t").bpmn.items():
        tree = etree.fromstring(bpmn)
        assert schema.validate(tree), f"{name}: {schema.error_log.last_error}"


def test_the_cleanup_process_starts_in_a_job_of_its_own() -> None:
    root = ET.fromstring(compile(doc(cleaned()), "t").bpmn["zm_t__store_launch__bd__cleanup.bpmn"])
    start = root.find(".//bpmn:startEvent[@id='start']", NS)
    assert start is not None and start.get(f"{OP}asyncBefore") == "true"


def test_the_cleanup_process_holds_the_steps_with_their_forms() -> None:
    release = compile(doc(cleaned()), "t")
    root = ET.fromstring(release.bpmn["zm_t__store_launch__bd__cleanup.bpmn"])
    task = root.find(".//bpmn:userTask[@id='refund_deposit']", NS)
    assert task is not None and task.get(f"{OP}candidateGroups") == "legal__L1"
    assert "refund_deposit" in release.forms
    assert "zm_t__store_launch__design__cleanup.bpmn" not in release.bpmn


def test_withdraw_cleans_up_then_ends_withdrawn() -> None:
    root = main()
    sub = root.find(".//bpmn:subProcess[@id='withdraw']", NS)
    assert sub is not None
    throw = sub.find("bpmn:intermediateThrowEvent[@id='withdraw_cleanup']", NS)
    assert throw is not None and throw.find("bpmn:compensateEventDefinition", NS) is not None
    start, end = sub.find("bpmn:startEvent", NS), sub.find("bpmn:endEvent", NS)
    assert start is not None and end is not None
    assert "'closing'" in ET.tostring(start).decode()
    assert "'withdrawn'" in ET.tostring(end).decode()


def test_a_draft_without_cleanup_compiles_as_before() -> None:
    data = copy.deepcopy(TWO_STAGE)
    data["flows"][0]["stages"][0]["cleanup"] = []
    assert compile(doc(data), "t").bpmn == compile(doc(TWO_STAGE), "t").bpmn


def test_cleanup_steps_are_checked_like_steps_and_cant_close() -> None:
    data = cleaned()
    bd = data["flows"][0]["stages"][0]
    bd["cleanup"][0]["outcomes"] = [{"id": "x", "label": "X", "to": "@close"}]
    assert any(e.path == "flows[0].stages[0].cleanup[0]" for e in validate(data))
    data = cleaned()
    data["flows"][0]["stages"][1]["cleanup"][0]["id"] = "refund_deposit"
    assert any("already used" in e.message for e in validate(data))
    data = cleaned()
    data["flows"][0]["stages"][0]["cleanup"][0]["performer"] = {"department": "nope", "level": 1}
    assert validate(data)
    assert validate(cleaned()) == []


def undoing(**step: object) -> dict[str, Any]:
    """`cleaned()` with a refund that undoes BD's own step (issue 525)."""
    data = cleaned()
    bd = data["flows"][0]["stages"][0]
    bd["cleanup"][0] |= {"undoes": "bd_task"}
    bd["tasks"][0] |= step
    return data


def test_a_cleanup_step_that_names_what_it_undoes_doesnt_wait_for_its_stage() -> None:
    """Issue 525: the engine registers it as the case starts, and the step's mark opens it."""
    data = undoing()
    assert validate(data) == []
    bpmn = compile(doc(data), "t").bpmn
    schema = etree.XMLSchema(etree.parse(str(XSD)))
    for name, found in bpmn.items():
        assert schema.validate(etree.fromstring(found)), (name, schema.error_log)
    root = ET.fromstring(bpmn[MAIN])
    hosts = {k: root.find(f".//bpmn:boundaryEvent[@id='undo-{k}']", NS) for k in ("bd", "legal")}
    assert {k: b.get("attachedToRef") for k, b in hosts.items() if b is not None} == {
        "bd": "undoable-bd",
        "legal": "call_legal",
    }
    flows = {
        (f.get("sourceRef"), f.get("targetRef")) for f in root.iter(f"{{{NS['bpmn']}}}sequenceFlow")
    }
    assert {("split_start", "undoable-bd"), ("split_start", "call_bd")} <= flows
    assert not any(src == "undoable-bd" for src, _ in flows)

    # its normal way on marks the case; its reject doesn't pass there
    stage = ET.fromstring(bpmn["zm_t__store_launch__bd.bpmn"])
    mark = stage.find(".//bpmn:intermediateThrowEvent[@id='bd_task__ms']", NS)
    assert mark is not None and "'zm_did_bd_task', 'true'" in ET.tostring(mark).decode()
    ways = {
        (f.get("sourceRef"), f.get("targetRef"))
        for f in stage.iter(f"{{{NS['bpmn']}}}sequenceFlow")
    }
    assert {("bd_task_gw", "bd_task__ms"), ("bd_task_gw", "bd_task_reject_end")} <= ways

    # the cleanup takes the mark from the case, opens the step on it and gives none back
    text = bpmn["zm_t__store_launch__bd__cleanup.bpmn"]
    text = text.decode() if isinstance(text, bytes) else text
    assert "removeVariable(execution.getRootProcessInstanceId(), 'zm_did_bd_task')" in text
    assert "!(execution.getVariable('zm_did_bd_task') == 'true')" in text
    # another stage's was handed a copy of it: it gives none back, and reads none
    legal = ET.tostring(ET.fromstring(bpmn["zm_t__store_launch__legal__cleanup.bpmn"])).decode()
    assert "${execution.removeVariable('zm_did_bd_task')}" in legal
    assert legal.count("zm_did") == 1


def test_a_step_a_cleanup_undoes_gives_the_case_what_its_stage_filled_by_then() -> None:
    """Greptile on #637: the case may close with the stage open, whose values die with it."""
    data = undoing()
    data["fields"]["paid"] = {"type": "number", "label": "Paid"}
    data["forms"]["pay"] = {
        "sections": [{"key": "p", "title": "Pay", "rows": [[{"field": "paid"}]]}]
    }
    bd = data["flows"][0]["stages"][0]
    bd["tasks"][0]["form"] = "pay"
    bd["cleanup"][0]["skip_if"] = {"field": "paid", "op": "eq", "value": 0}
    assert validate(data) == []
    stage = ET.fromstring(compile(doc(data), "t").bpmn["zm_t__store_launch__bd.bpmn"])
    mark = stage.find(".//bpmn:intermediateThrowEvent[@id='bd_task__ms']", NS)
    assert mark is not None
    said = [e.get("expression") or "" for e in mark.iter(f"{OP}executionListener")]
    [gives] = [i for i, x in enumerate(said) if "'paid'" in x]
    assert gives < next(i for i, x in enumerate(said) if "zm_did_bd_task" in x)


def test_a_cleanup_step_with_nothing_to_undo_asks_nobody() -> None:
    """Greptile on #624: its rule asks for an empty field only when the step is needed."""
    data = undoing()
    ask = {"ask": {"department": "legal", "level": 1}}
    data["fields"]["paid"] = {"type": "number", "label": "Paid"}
    pay = {"key": "p", "title": "Pay", "rows": [[{"field": "paid"}]]}
    data["forms"]["pay"] = {"sections": [pay]}
    bd = data["flows"][0]["stages"][0]
    bd["tasks"][0]["form"] = "pay"
    rule = {"field": "paid", "op": "eq", "value": 0, "if_empty": ask}
    bd["cleanup"][0]["skip_if"] = rule
    assert validate(data) == []
    root = ET.fromstring(compile(doc(data), "t").bpmn["zm_t__store_launch__bd__cleanup.bpmn"])
    [way] = [
        f.findtext("bpmn:conditionExpression", "", NS)
        for f in root.iter(f"{{{NS['bpmn']}}}sequenceFlow")
        if "__ask" in (f.get("targetRef") or "")
    ]
    assert way.startswith("${(execution.getVariable('zm_did_bd_task') == 'true') && ")


def test_an_approved_step_is_done_once_its_approval_passed() -> None:
    chain = [{"approver": {"department": "legal", "level": 1}}]
    data = undoing(approval={"chain": chain, "on_reject": "close_case"}, outcomes=[])
    stage = ET.fromstring(compile(doc(data), "t").bpmn["zm_t__store_launch__bd.bpmn"])
    flows = stage.iter(f"{{{NS['bpmn']}}}sequenceFlow")
    [before] = [f.get("sourceRef") for f in flows if f.get("targetRef") == "bd_task__ms"]
    assert before is not None and before.startswith("bd_task__appr_")


def test_a_step_that_names_none_still_waits_for_the_stage_beside_one_that_does() -> None:
    data = undoing()
    bd = data["flows"][0]["stages"][0]
    bd["cleanup"].append({"id": "ledger", "name": "Ledger", "performer": {"initiator": True}})
    bpmn = {
        k: ET.tostring(ET.fromstring(v)).decode() for k, v in compile(doc(data), "t").bpmn.items()
    }
    done = ET.fromstring(bpmn["zm_t__store_launch__bd.bpmn"]).find(
        ".//bpmn:endEvent[@id='done']", NS
    )
    assert done is not None and "'zm_did__bd', 'true'" in ET.tostring(done).decode()
    assert "!(execution.getVariable('zm_did__bd') == 'true')" in bpmn[
        "zm_t__store_launch__bd__cleanup.bpmn"
    ].replace("&#39;", "'")


def test_a_cleanup_step_undoes_a_step_of_its_own_stage_that_can_be_done() -> None:
    for step in ("nope", "design_review"):
        data = undoing()
        data["flows"][0]["stages"][0]["cleanup"][0]["undoes"] = step
        [e] = validate(data)
        assert (e.path, e.message) == (
            "flows[0].stages[0].cleanup[0].undoes",
            f"stage 'bd' has no step '{step}'",
        )
    away = [{"id": "no", "label": "No", "to": "@close"}]
    [e] = [e for e in validate(undoing(outcomes=away)) if e.path.endswith("undoes")]
    assert "every button of 'bd_task' leads elsewhere ('@close')" in e.message


def test_a_subflow_stage_cant_have_cleanup() -> None:
    data = cleaned()
    flow = data["flows"][0]
    legal = flow["stages"].pop(1)
    data["subflows"] = {"legal_sub": {"name": "Legal", "stages": [legal | {"after": []}]}}
    flow["stages"].insert(1, {"use": "legal_sub", "key": "legal_use", "after": ["bd"]})
    flow["stages"][2]["after"] = ["legal_use"]
    errors = [e for e in validate(data) if e.path.endswith(".cleanup")]
    assert errors and "sub-flow" in errors[0].message
