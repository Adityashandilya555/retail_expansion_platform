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


def test_remind_keeps_the_event_armed_beside_each_follow_up() -> None:
    data = waiting(timeout="P14D", on_timeout="remind")
    release = compile(doc(data), "t")
    root = ET.fromstring(release.bpmn[LEGAL])
    task = root.find(".//bpmn:userTask[@id='signed__remind']", NS)
    assert task is not None
    groups = task.get("{http://operaton.org/schema/1.0/bpmn}candidateGroups")
    assert groups == "legal__L1,legal__L2"
    xml = release.bpmn[LEGAL].decode()
    sub = root.find(".//bpmn:subProcess[@id='signed']", NS)
    assert sub is not None  # the catch and the follow-up lane run side by side inside it
    assert sub.find("bpmn:intermediateCatchEvent[@id='signed__event']", NS) is not None
    assert sub.find("bpmn:userTask[@id='signed__remind']", NS) is not None
    assert sub.find("bpmn:endEvent/bpmn:terminateEventDefinition", NS) is not None
    assert 'sourceRef="signed__split" targetRef="signed__event"' in xml
    assert 'sourceRef="signed__split" targetRef="signed__timeout"' in xml
    assert 'sourceRef="signed__timeout" targetRef="signed__remind"' in xml
    assert 'sourceRef="signed__remind" targetRef="signed__timeout"' in xml
    assert 'sourceRef="signed__event" targetRef="signed__event_end"' in xml
    assert 'sourceRef="signed" targetRef="legal_review"' in xml
    assert "signed__remind" in release.forms and release.routing_vars["signed__remind"] == []


def test_an_event_sends_the_fields_a_rule_reads() -> None:
    data = waiting()
    review = data["flows"][0]["stages"][1]["tasks"][1]
    review["skip_if"] = {"field": "vendor_signed_on", "op": "is_set"}
    assert compile(doc(data), "t").routing_vars["event:vendor_signed"] == ["vendor_signed_on"]
    assert compile(doc(waiting()), "t").routing_vars["event:vendor_signed"] == []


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


def test_a_wait_inside_a_for_each_waits_in_every_item() -> None:
    """One delivery moves every item's wait at once (`correlate_all`, see zm_api.hooks)."""
    from .test_multi import per_store

    data = per_store()
    data["fields"]["vendor_signed_on"] = {"type": "date", "label": "Signed on"}
    data["events"] = [copy.deepcopy(SIGNED)]
    each = data["flows"][0]["stages"][1]["tasks"][0]
    wait = {"event": "vendor_signed", "timeout": "P14D", "on_timeout": "remind"}
    each["steps"].insert(0, {"id": "signed", "name": "Vendor signs", "wait": wait})
    root, _ = legal(data)
    item = root.find(".//bpmn:subProcess[@id='each_store']", NS)
    assert item is not None
    assert (
        item.find("bpmn:subProcess[@id='signed']/bpmn:userTask[@id='signed__remind']", NS)
        is not None
    )
