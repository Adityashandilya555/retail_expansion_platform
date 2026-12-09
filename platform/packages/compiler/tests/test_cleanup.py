"""Cleanup when a case closes after work was done (issue 247): compensation in the main process."""

import copy
import xml.etree.ElementTree as ET
from pathlib import Path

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


def test_a_subflow_stage_cant_have_cleanup() -> None:
    data = cleaned()
    flow = data["flows"][0]
    legal = flow["stages"].pop(1)
    data["subflows"] = {"legal_sub": {"name": "Legal", "stages": [legal | {"after": []}]}}
    flow["stages"].insert(1, {"use": "legal_sub", "key": "legal_use", "after": ["bd"]})
    flow["stages"][2]["after"] = ["legal_use"]
    errors = [e for e in validate(data) if e.path.endswith(".cleanup")]
    assert errors and "sub-flow" in errors[0].message
