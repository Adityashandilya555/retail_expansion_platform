"""Issue 248: escalate a step by hand (a `zm_escalate` message event subprocess in every stage of a
flow with `escalate_to`) and broadcast a step (a message event subprocess per listed stage); a flow
that declares neither compiles byte-identically to main."""

import copy
import hashlib
import json
import xml.etree.ElementTree as ET
from typing import Any

import pytest

from zm_compiler import ESCALATE_MESSAGE, ESCALATION_TASK, broadcast_message, compile
from zm_schema import validate

from .conftest import GOLDEN, TEMPLATES, TWO_STAGE, doc, template, unmarked

BD = "zm_t__store_launch__bd.bpmn"
LEGAL = "zm_t__store_launch__legal.bpmn"
MAIN = "zm_t__store_launch.bpmn"
NS = {"bpmn": "http://www.omg.org/spec/BPMN/20100524/MODEL"}
RECHECK = {
    "key": "fssai",
    "label": "Re-check FSSAI",
    "stages": ["legal"],
    "step": {
        "id": "fssai_recheck",
        "name": "Re-check FSSAI",
        "performer": {"department": "legal", "level": 1, "or_above": True},
    },
}


def opted(**flow: Any) -> dict[str, Any]:
    data = copy.deepcopy(TWO_STAGE)
    data["schema_version"] = 7
    data["flows"][0].update(flow)
    return data


def event_subprocess(xml: bytes, sid: str) -> ET.Element:
    sub = ET.fromstring(xml).find(f".//bpmn:subProcess[@id='{sid}']", NS)
    assert sub is not None and sub.get("triggeredByEvent") == "true"
    return sub


def message_of(xml: bytes, start: ET.Element) -> str:
    ref = start.find("bpmn:messageEventDefinition", NS).get("messageRef")  # type: ignore[union-attr]
    message = ET.fromstring(xml).find(f"bpmn:message[@id='{ref}']", NS)
    assert message is not None
    return str(message.get("name"))


def test_escalate_to_adds_a_non_interrupting_zm_escalate_subprocess_to_every_stage() -> None:
    release = compile(
        doc(opted(escalate_to=["next_level", {"department": "legal", "level": 2}])), "t"
    )
    for name in (BD, LEGAL):
        xml = release.bpmn[name]
        sub = event_subprocess(xml, "zm_escalate")
        start = sub.find("bpmn:startEvent", NS)
        assert start is not None and start.get("isInterrupting") == "false"  # written explicitly
        assert message_of(xml, start) == ESCALATE_MESSAGE
        task = sub.find(f"bpmn:userTask[@id='{ESCALATION_TASK}']", NS)
        assert task is not None
        groups = task.get("{http://operaton.org/schema/1.0/bpmn}candidateGroups")
        assert groups == "${zm_esc_groups}"
        text = xml.decode()
        assert "task.setName(zm_esc_name)" in text
        assert "zm_esc_id" in text
    assert b"zm_escalate" not in release.bpmn[MAIN]  # steps live in the stage processes only
    assert release.forms[ESCALATION_TASK].schema is not None
    assert release.routing_vars[ESCALATION_TASK] == []


def test_a_broadcast_opens_its_step_in_each_listed_stage_only() -> None:
    release = compile(doc(opted(broadcasts=[RECHECK])), "t")
    xml = release.bpmn[LEGAL]
    sub = event_subprocess(xml, "zm_bc__fssai")
    start = sub.find("bpmn:startEvent", NS)
    assert start is not None and start.get("isInterrupting") == "false"
    assert message_of(xml, start) == broadcast_message("store_launch", "fssai", "legal")
    assert sub.find("bpmn:userTask[@id='fssai_recheck']", NS) is not None
    assert b"zm_bc__" not in release.bpmn[BD]
    assert b"zm_escalate" not in xml  # no escalate_to: no escalation
    assert "fssai_recheck" in release.forms


def test_a_flow_without_broadcasts_or_escalation_compiles_byte_identically_to_main() -> None:
    """The hard requirement: every template under packages/templates (and the every-construct
    fixture) gives the BPMN main gave, by the golden hashes recorded before issue 248."""
    golden = json.loads((GOLDEN / "bpmn_hashes.json").read_text())
    keys = sorted(p.parent.name for p in TEMPLATES.glob("*/workflow.json"))
    assert keys
    for k in keys:
        for name, xml in compile(template(k), "golden").bpmn.items():
            assert hashlib.sha256(unmarked(xml)).hexdigest() == golden[f"{k}/{name}"], name
            assert b"zm_escalate" not in xml and b"zm_bc__" not in xml


def test_an_empty_escalate_to_and_bad_targets_are_refused() -> None:
    assert validate(opted(escalate_to=[]))
    errors = validate(opted(escalate_to=[{"department": "legal", "level": 9}, {"role": "nobody"}]))
    paths = {e.path for e in errors}
    assert "flows[0].escalate_to[0].level" in paths
    assert "flows[0].escalate_to[1]" in paths
    assert validate(opted(escalate_to=["next_level", "next_level"]))
    assert not validate(opted(escalate_to=["next_level"]))


@pytest.mark.parametrize(
    ("change", "path"),
    [
        ({"stages": ["nowhere"]}, "stages[0]"),
        ({"step": {**RECHECK["step"], "performer": {"initiator": True}}}, "step.performer"),
        (
            {
                "step": {
                    **RECHECK["step"],
                    "route": [
                        {
                            "when": {"field": "site_name", "op": "eq", "value": "x"},
                            "to": "x",
                            "label": "x",
                        }
                    ],
                }
            },
            "step.route",
        ),
        ({"step": {**RECHECK["step"], "id": "legal_review"}}, "step.id"),
        ({"step": {**RECHECK["step"], "show": ["nope"]}}, "step.show[0]"),
    ],
)
def test_a_bad_broadcast_is_refused(change: dict[str, Any], path: str) -> None:
    errors = validate(opted(broadcasts=[{**RECHECK, **change}]))
    assert any(
        e.path.startswith(f"flows[0].broadcasts[0].{path}") or e.path.endswith(path) for e in errors
    ), errors


def test_two_broadcasts_with_one_key_are_refused() -> None:
    errors = validate(
        opted(broadcasts=[RECHECK, {**RECHECK, "step": {**RECHECK["step"], "id": "other"}}])
    )
    assert any(e.path == "flows[0].broadcasts[1].key" for e in errors)


def test_the_escalate_event_key_is_reserved_only_while_a_flow_escalates() -> None:
    data = opted(escalate_to=["next_level"])
    data["events"] = [{"key": "escalate", "label": "Escalate", "case_code_from": "code"}]
    assert any(e.path == "events[0].key" for e in validate(data))
    del data["flows"][0]["escalate_to"]
    assert not validate(data)
