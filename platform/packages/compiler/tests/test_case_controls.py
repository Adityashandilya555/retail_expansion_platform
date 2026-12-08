"""Case controls (issue 220): a withdraw event subprocess, and wait steps as timers."""

import copy
import xml.etree.ElementTree as ET
from typing import Any

from zm_compiler import compile, withdraw_message
from zm_schema import validate

from .conftest import TWO_STAGE, doc

MAIN = "zm_t__store_launch.bpmn"
LEGAL = "zm_t__store_launch__legal.bpmn"
NS = {"bpmn": "http://www.omg.org/spec/BPMN/20100524/MODEL"}


def controlled() -> dict[str, Any]:
    data = copy.deepcopy(TWO_STAGE)
    data["fields"]["contract_start"] = {"type": "date", "label": "Contract start"}
    data["forms"]["start"]["sections"][0]["rows"].append([{"field": "contract_start"}])
    flow = data["flows"][0]
    flow["controls"] = {
        "withdraw": {"who": [{"initiator": True}], "reason_required": True},
        "hold": {"who": [{"department": "bd", "level": 2}]},
    }
    legal = flow["stages"][1]
    legal["tasks"] = [
        {"id": "wait_start", "name": "Contract starts", "wait": {"until": "contract_start"}},
        {"id": "cool_off", "name": "Cooling off", "wait": {"after": "P2D"}},
        *legal["tasks"],
    ]
    return data


def test_withdraw_is_an_interrupting_event_subprocess_on_the_flows_message() -> None:
    release = compile(doc(controlled()), "t")
    root = ET.fromstring(release.bpmn[MAIN])
    sub = root.find(".//bpmn:subProcess[@id='withdraw']", NS)
    assert sub is not None and sub.get("triggeredByEvent") == "true"
    start = sub.find("bpmn:startEvent", NS)
    assert start is not None and start.get("isInterrupting") == "true"
    ref = start.find("bpmn:messageEventDefinition", NS).get("messageRef")  # type: ignore[union-attr]
    message = root.find(f"bpmn:message[@id='{ref}']", NS)
    assert message is not None and message.get("name") == withdraw_message("zm_t__store_launch")
    xml = release.bpmn[MAIN].decode()
    assert "setVariable(&#x27;case_status&#x27;, &#x27;withdrawn&#x27;)" in xml or (
        "setVariable('case_status', 'withdrawn')" in xml
    )


def test_waits_are_timer_catch_events_on_a_date_field_or_a_duration() -> None:
    release = compile(doc(controlled()), "t")
    root = ET.fromstring(release.bpmn[LEGAL])
    until = root.find(".//bpmn:intermediateCatchEvent[@id='wait_start']//bpmn:timeDate", NS)
    after = root.find(".//bpmn:intermediateCatchEvent[@id='cool_off']//bpmn:timeDuration", NS)
    # an empty date doesn't wait: a null timeDate fails the engine's transaction
    assert until is not None and until.text == "${empty contract_start ? 'PT0S' : contract_start}"
    assert after is not None and after.text == "P2D"
    xml = release.bpmn[LEGAL].decode()
    assert 'sourceRef="start" targetRef="wait_start"' in xml
    assert 'sourceRef="wait_start" targetRef="cool_off"' in xml
    assert 'sourceRef="cool_off" targetRef="legal_review"' in xml
    # the date reaches the engine with the start form
    assert "contract_start" in release.routing_vars["start:store_launch"]


def test_no_controls_and_no_waits_change_nothing() -> None:
    plain = compile(doc(TWO_STAGE), "t").bpmn[MAIN]
    assert b"subProcess" not in plain and b"zm_withdraw" not in plain


def test_a_wait_needs_a_date_field_filled_before_it_and_exactly_one_rule() -> None:
    data = controlled()
    waits = data["flows"][0]["stages"][1]["tasks"]
    waits[0]["wait"] = {"until": "site_name"}
    errors = [e.path for e in validate(data)]
    assert "flows[0].stages[1].tasks[0].wait.until" in errors
    data = controlled()
    data["flows"][0]["stages"][1]["tasks"][1]["wait"] = {"until": "contract_start", "after": "P1D"}
    assert any("exactly one" in e.message for e in validate(data))


def test_a_controls_role_must_exist() -> None:
    data = controlled()
    data["flows"][0]["controls"]["hold"]["who"] = [{"role": "nope"}]
    assert [e.path for e in validate(data)] == ["flows[0].controls.hold.who[0]"]
