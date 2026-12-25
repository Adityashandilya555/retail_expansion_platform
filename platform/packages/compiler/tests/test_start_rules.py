"""#394: a stage a start rule opens waits at a gate of its own from the case's start."""

import copy
import re

from zm_compiler import compile, start_message

from .conftest import TWO_STAGE, doc

MAIN = "zm_t__store_launch.bpmn"


def early() -> dict:
    data = copy.deepcopy(TWO_STAGE)
    data["schema_version"] = 9
    data["flows"][0]["start_rules"] = [
        {"key": "now", "label": "Now", "opens": {"stage": "legal"}, "who": [{"initiator": True}]}
    ]
    return data


def test_an_early_stage_waits_for_its_message_or_for_the_stages_before_it() -> None:
    r = compile(doc(early()), "t")
    xml = r.bpmn[MAIN].decode()
    name = start_message(r.process_keys["store_launch"], "legal")
    assert '<bpmn:eventBasedGateway id="early_legal"' in xml
    assert f'name="{name}"' in xml
    assert "${(m_bd == 'done' || m_bd == 'skipped')}" in xml
    assert 'sourceRef="split_start" targetRef="early_legal"' in xml
    assert 'targetRef="call_legal"' in xml and 'sourceRef="early_legal__go"' in xml
    # BD no longer leads to Legal: both end the case together
    assert 'sourceRef="call_bd" targetRef="call_legal"' not in xml
    assert 'targetRef="join_end"' in xml


def test_a_stage_after_both_waits_for_both_when_one_started_early() -> None:
    """Issue 551: Fit-out waits for BD and Legal, so Legal started early can't open it alone."""
    data = early()
    legal = data["flows"][0]["stages"][1]
    data["flows"][0]["stages"].append(
        {**copy.deepcopy(legal), "key": "fitout", "name": "Fit-out", "after": ["bd", "legal"]}
    )
    for t in data["flows"][0]["stages"][2]["tasks"]:
        t["id"] = f"fitout_{t['id']}"
    xml = compile(doc(data), "t").bpmn[MAIN].decode()
    assert '<bpmn:parallelGateway id="join_fitout"' in xml
    into = re.findall(r'sourceRef="(\w+)" targetRef="join_fitout"', xml)
    assert sorted(into) == ["call_bd", "call_legal"]
    assert re.findall(r'sourceRef="(\w+)" targetRef="call_fitout"', xml) == ["join_fitout"]
