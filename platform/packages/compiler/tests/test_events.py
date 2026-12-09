"""Events from outside (issue 244): a wait for an event is a message catch, or with a timeout an
event-based gateway with a message catch and a timer catch, whichever comes first."""

import copy
import xml.etree.ElementTree as ET
from typing import Any

import pytest

from zm_compiler import compile, event_message
from zm_schema import validate

from .conftest import TWO_STAGE, doc

LEGAL = "zm_t__store_launch__legal.bpmn"
NS = {"bpmn": "http://www.omg.org/spec/BPMN/20100524/MODEL"}
SIGNED = {
    "key": "vendor_signed",
    "label": "Vendor signed",
    "case_code_from": "data.case",
    "sets": [{"from": "data.signed_on", "field": "vendor_signed_on"}],
}


def waiting(**wait: Any) -> dict[str, Any]:
    """Legal waits for the vendor's signature before its review."""
    data = copy.deepcopy(TWO_STAGE)
    data["fields"]["vendor_signed_on"] = {"type": "date", "label": "Signed on"}
    data["events"] = [copy.deepcopy(SIGNED)]
    legal = data["flows"][0]["stages"][1]
    step = {"id": "signed", "name": "Vendor signs", "wait": {"event": "vendor_signed", **wait}}
    legal["tasks"] = [step, *legal["tasks"]]
    return data


def legal(data: dict[str, Any]) -> tuple[ET.Element, str]:
    xml = compile(doc(data), "t").bpmn[LEGAL].decode()
    return ET.fromstring(xml), xml


def test_without_a_timeout_it_is_a_plain_message_catch() -> None:
    root, xml = legal(waiting())
    catch = root.find(".//bpmn:intermediateCatchEvent[@id='signed']", NS)
    assert catch is not None
    ref = catch.find("bpmn:messageEventDefinition", NS).get("messageRef")  # type: ignore[union-attr]
    message = root.find(f"bpmn:message[@id='{ref}']", NS)
    assert message is not None and message.get("name") == event_message("vendor_signed")
    assert ref == "Msg_event__vendor_signed"
    assert "eventBasedGateway" not in xml
    assert 'sourceRef="signed" targetRef="legal_review"' in xml


@pytest.mark.parametrize(
    ("on_timeout", "target"),
    [("close_case", "signed__timeout_end"), ({"to": "legal_review"}, "legal_review")],
)
def test_with_a_timeout_whichever_comes_first(on_timeout: Any, target: str) -> None:
    root, xml = legal(waiting(timeout="P14D", on_timeout=on_timeout))
    gw = root.find(".//bpmn:eventBasedGateway[@id='signed']", NS)
    assert gw is not None
    timer = root.find(
        ".//bpmn:intermediateCatchEvent[@id='signed__timeout']//bpmn:timeDuration", NS
    )
    assert timer is not None and timer.text == "P14D"
    assert root.find(".//bpmn:intermediateCatchEvent[@id='signed__event']", NS) is not None
    assert 'sourceRef="signed" targetRef="signed__event"' in xml
    assert 'sourceRef="signed" targetRef="signed__timeout"' in xml
    assert 'sourceRef="signed__event" targetRef="legal_review"' in xml
    assert f'sourceRef="signed__timeout" targetRef="{target}"' in xml


def test_remind_opens_a_follow_up_for_the_department_then_waits_again() -> None:
    data = waiting(timeout="P14D", on_timeout="remind")
    release = compile(doc(data), "t")
    root = ET.fromstring(release.bpmn[LEGAL])
    task = root.find(".//bpmn:userTask[@id='signed__remind']", NS)
    assert task is not None
    groups = task.get("{http://operaton.org/schema/1.0/bpmn}candidateGroups")
    assert groups == "legal__L1,legal__L2"
    xml = release.bpmn[LEGAL].decode()
    assert 'sourceRef="signed__timeout" targetRef="signed__remind"' in xml
    assert 'sourceRef="signed__remind" targetRef="signed"' in xml
    assert "signed__remind" in release.forms and release.routing_vars["signed__remind"] == []


def test_a_draft_without_events_compiles_as_before() -> None:
    plain = compile(doc(TWO_STAGE), "t")
    data = copy.deepcopy(TWO_STAGE)
    data["events"] = [{**SIGNED, "sets": []}]  # an event no wait uses changes no process
    assert compile(doc(data), "t").bpmn == plain.bpmn


def test_the_event_fills_its_fields_for_later_rules() -> None:
    data = waiting()
    review = data["flows"][0]["stages"][1]["tasks"][1]
    review["skip_if"] = {"field": "vendor_signed_on", "op": "is_set"}
    assert validate(data) == []
    data["flows"][0]["stages"][1]["tasks"].reverse()  # read before the wait: not filled yet
    assert any("vendor_signed_on" in e.message for e in validate(data))


@pytest.mark.parametrize(
    ("change", "path"),
    [
        (lambda d: d["events"].clear(), "flows[0].stages[1].tasks[0].wait.event"),
        (
            lambda d: d["events"][0]["sets"].append({"from": "x", "field": "site_name"}),
            None,  # a text field: fine
        ),
        (
            lambda d: d["events"][0]["sets"].append({"from": "x", "field": "nope"}),
            "events[0].sets[1].field",
        ),
        (lambda d: d["events"].append(dict(SIGNED)), "events[1].key"),
        (lambda d: d["events"][0].update(key="a__b"), "events[0].key"),
        (
            lambda d: d["flows"][0]["stages"][1]["tasks"][0]["wait"].update(
                timeout="P1D", on_timeout={"to": "bd_task"}
            ),
            "flows[0].stages[1].tasks[0].wait.on_timeout.to",
        ),
    ],
)
def test_semantics(change: Any, path: str | None) -> None:
    data = waiting()
    change(data)
    found = [e.path for e in validate(data)]
    assert (path in found) if path else found == [], found


def test_timeout_and_on_timeout_go_with_an_event_and_together() -> None:
    data = waiting(timeout="P1D")
    assert any("go together" in e.message for e in validate(data))
    data = copy.deepcopy(TWO_STAGE)
    data["flows"][0]["stages"][1]["tasks"].insert(
        0, {"id": "w", "name": "W", "wait": {"after": "P1D", "timeout": "P1D"}}
    )
    assert any("event" in e.message for e in validate(data))
