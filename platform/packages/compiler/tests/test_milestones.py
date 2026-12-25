"""#409: a stage waits for one step of another (a milestone): a marker on the step's way on
sets a flag on the case's main instance, and the stage's own gate waits for it."""

import re
from html import unescape
from typing import Any

import pytest

from zm_compiler import compile
from zm_compiler.compile import trigger_marks, trigger_state

from .conftest import TWO_STAGE, doc, handed_over, milestones, some_of, triggers

MAIN = "zm_t__store_launch.bpmn"
TITLE = {"reason": "No title"}
LEGAL = "zm_t__store_launch__legal.bpmn"
MARK = (
    "execution.getProcessEngineServices().getRuntimeService().setVariable("
    "execution.getRootProcessInstanceId(), 'zm_ms_sign_loi', 'true')"
)


def test_the_dependent_stage_waits_at_a_gate_of_its_own_from_the_start() -> None:
    xml = compile(doc(milestones()), "t").bpmn[MAIN].decode()
    assert '<bpmn:intermediateCatchEvent id="after_fitout" name="Steps before done">' in xml
    gate = (
        "${(m_design == 'done' || m_design == 'skipped') && "
        "(execution.getVariable('zm_ms_sign_loi') == 'true' || "
        "m_legal == 'done' || m_legal == 'skipped')}"
    )
    assert gate in unescape(xml)
    assert 'sourceRef="split_start" targetRef="after_fitout"' in xml
    assert 'sourceRef="after_fitout" targetRef="call_fitout"' in xml
    # neither Legal nor Design leads to Fit-out any more: they join the end
    assert 'targetRef="call_fitout"' in xml and 'sourceRef="call_legal" targetRef="join_end"' in xml
    assert 'sourceRef="call_design" targetRef="join_end"' in xml


def test_the_marker_sits_after_the_approval_and_a_skip_goes_round_it() -> None:
    xml = compile(doc(milestones()), "t").bpmn[LEGAL].decode()
    assert '<bpmn:intermediateThrowEvent id="sign_loi__ms" name="Sign LOI done">' in xml
    assert MARK in unescape(xml)
    assert 'sourceRef="sign_loi__ms" targetRef="register"' in xml
    assert 'sourceRef="sign_loi" targetRef="sign_loi__ms"' not in xml  # the approval first
    assert 'targetRef="sign_loi__ms"' in xml
    assert 'sourceRef="sign_loi_skip" targetRef="register"' in xml


def test_an_outcome_milestone_marks_only_that_outcome() -> None:
    r = compile(doc(milestones("signed")), "t")
    legal = unescape(r.bpmn[LEGAL].decode())
    assert "sign_loi_outcome == 'signed' ? " in legal
    assert "'zm_ms_sign_loi__signed', 'true')" in legal
    main = unescape(r.bpmn[MAIN].decode())
    assert "execution.getVariable('zm_ms_sign_loi__signed') == 'true'" in main


def test_a_draft_without_milestones_has_no_marker_or_gate() -> None:
    r = compile(doc(TWO_STAGE), "t")
    assert all(b"__ms" not in x and b"after_" not in x for x in r.bpmn.values())


@pytest.mark.parametrize("outcome", [None, "signed"])
def test_the_stages_beside_the_milestone_drop_its_stale_marks(outcome: str | None) -> None:
    # Fit-out runs beside Legal: it drops Legal's marks as it ends (#394's stale copies)
    xml = compile(doc(milestones(outcome)), "t").bpmn["zm_t__store_launch__fitout.bpmn"].decode()
    assert "removeVariable('m_legal')" in unescape(xml)


# --- #546: a stage starts when its triggers succeed ----------------------------------------------


def _is(name: str, value: str) -> str:
    return f"execution.getVariable('{name}') == '{value}'"


A1, A2 = (f"({_is(f'zm_ok_{x}', 'true')})" for x in ("a1", "a2"))
OVER = "m_a == 'done' || m_a == 'skipped'"


def main_of(data: dict[str, Any]) -> str:
    return unescape(compile(doc(data), "t").bpmn[MAIN].decode())


def test_a_trigger_needs_its_steps_own_mark() -> None:
    """The step's stage ending opens nothing: only the marks do, or someone by hand."""
    xml = main_of(triggers("wait"))
    assert f"${{{_is('zm_go_b', 'true')} || ({A1} && {A2})}}" in xml
    assert 'sourceRef="after_b" targetRef="call_b"' in xml


@pytest.mark.parametrize("how", ["skip", "start"])
def test_a_skip_or_a_start_is_decided_once_every_trigger_is_settled(how: str) -> None:
    xml = main_of(triggers(how))
    settled = " && ".join(f"({_is(f'zm_ok_{x}', 'true')} || {OVER})" for x in ("a1", "a2"))
    assert f"${{{settled}}}" in xml
    assert ('sourceRef="met_b" targetRef="call_b"><bpmn:conditionExpression' in xml) is (
        how == "skip"
    )
    assert (f"${{{A1} && {A2}}}" in xml) is (how == "skip")
    assert ('sourceRef="met_b" targetRef="skip_b"' in xml) is (how == "skip")
    assert ("setVariable('m_b', 'skipped')" in xml) is (how == "skip")


def test_a_reject_is_decided_by_the_first_trigger_that_fails() -> None:
    xml = main_of(triggers({"reason": "No title"}))
    over = f"({_is('m_a', 'done')} || {_is('m_a', 'skipped')})"
    assert f"${{({A1} && {A2}) || ({over} && !{A1}) || ({over} && !{A2})}}" in xml
    assert 'id="unmet_b"' in xml and 'sourceRef="met_b" targetRef="unmet_b"' in xml
    assert "setVariable('case_status', 'rejected:b')" in xml


def test_a_whole_stage_must_complete_not_be_rejected() -> None:
    data = triggers("skip")
    data["flows"][0]["stages"][2] |= {"after": ["b"], "if_not_met": "start"}
    xml = main_of(data)
    assert "(m_b == 'done' || m_b == 'skipped')" in xml  # started anyway once B is settled
    data["flows"][0]["stages"][2]["if_not_met"] = "skip"
    met = f"({_is('m_b', 'done')} && !({_is('b_result', 'rejected')}))"
    assert f"${{{met}}}" in main_of(data)


def test_a_draft_that_answers_nothing_has_no_gate_or_counter() -> None:
    for xml in compile(doc(TWO_STAGE), "t").bpmn.values():
        assert b"zm_gate" not in xml and b"met_" not in xml


def test_a_v8_draft_compiles_as_it_did() -> None:
    """Its triggers are still met by their stage's end, and nothing asks what a failure does."""
    old = milestones()
    old["schema_version"] = 8
    fitout = old["flows"][0]["stages"][3]
    fitout["after"] = ["design", {"stage": "legal", "step": "sign_loi"}]
    xml = main_of(old)
    ms = _is("zm_ms_sign_loi", "true")
    assert f"({ms} || m_legal == 'done' || m_legal == 'skipped')" in xml
    assert "met_fitout" not in xml and 'sourceRef="after_fitout" targetRef="call_fitout"' in xml


def test_a_step_in_a_for_each_is_marked_by_its_last_item() -> None:
    xml = unescape(compile(doc(triggers("skip", each=True)), "t").bpmn[
        "zm_t__store_launch__a.bpmn"].decode())  # fmt: skip
    assert "loopCounter == 0 ? execution.setVariable('zm_ok_a1__items', 0) : null" in xml
    assert "execution.getVariable('zm_ok_a1__items') == nrOfInstances ? " in xml


def test_an_older_trigger_in_a_for_each_is_marked_by_its_first_item() -> None:
    """As before v9: only a trigger that needs success counts the items, and each has its mark."""
    old = triggers(each=True)
    old["schema_version"] = 8
    legal = "zm_t__store_launch__a.bpmn"
    old["flows"][0]["stages"][2]["after"] = ["b"]
    xml = unescape(compile(doc(old), "t").bpmn[legal].decode())
    assert "'zm_ms_a1', 'true')}" in xml and "__items" not in xml and "zm_ok_" not in xml
    both = triggers("wait", each=True)
    both["flows"][0]["stages"][2]["after"] = [{"stage": "a", "step": "a1", "needs": "ended"}]
    xml = unescape(compile(doc(both), "t").bpmn[legal].decode())
    assert "'zm_ms_a1', 'true')}" in xml and "zm_ms_a1__items" not in xml
    assert "getVariable('zm_ok_a1__items') == nrOfInstances ? " in xml


def _gate(data: dict[str, Any], key: str = "b") -> str:
    """The condition a stage's own gate waits for."""
    found = re.search(
        f'id="after_{key}".*?<bpmn:condition[^>]*>(.*?)</bpmn:condition>', main_of(data), re.S
    )
    assert found is not None
    return found[1]


def test_enough_of_several_triggers_open_the_stage() -> None:
    """Issue 547: a count of the met ones; the failed ones count for `if_not_met`."""
    met = [f"({_is(f'zm_ok_a{i}', 'true')})" for i in (1, 2, 3, 4)]
    two = f"({' + '.join(f'({m} ? 1 : 0)' for m in met)} >= 2)"
    assert two in _gate(some_of(2, "wait"))
    over = f"({_is('m_a', 'done')} || {_is('m_a', 'skipped')})"
    three = f"({' + '.join(f'(({over} && !{m}) ? 1 : 0)' for m in met)} >= 3)"
    for how in ("skip", "start", TITLE):
        gate = _gate(some_of(2, how))
        assert two in gate and three in gate, how
    assert f"({' || '.join(met)})" in _gate(some_of(1, "wait"))
    assert f"({' && '.join(met)})" in _gate(some_of(4, "wait"))


def test_a_nested_any_is_one_of_the_things_all_needed() -> None:
    data = triggers("wait")
    b = data["flows"][0]["stages"][1]
    b["after"] = [
        b["after"][0],
        {"any": [{"stage": "a", "step": "a2"}, {"stage": "a", "step": "a3"}]},
    ]
    a3 = f"({_is('zm_ok_a3', 'true')})"
    assert f"({A1} && ({A2} || {a3}))" in _gate(data)


def test_a_stored_trigger_of_several_is_read_from_the_case() -> None:
    entry = {
        "any": ["a", {"stage": "c", "step": "s"}, {"stage": "d", "needs": "ended"}],
        "at_least": 2,
    }
    marks = trigger_marks(entry, 9)
    assert {"m_a", "a_result", "m_c", "zm_ok_s", "m_d"} <= set(marks)
    assert trigger_state(entry, {}, 9) == "open"
    assert trigger_state(entry, {"m_a": "done"}, 9) == "open"
    assert trigger_state(entry, {"m_a": "done", "zm_ok_s": "true"}, 9) == "met"
    assert trigger_state(entry, {"m_a": "skipped", "m_c": "done"}, 9) == "failed"
    assert trigger_state(entry, {"m_a": "skipped", "zm_ok_s": "true"}, 9) == "open"


# --- issue 483: what a trigger's step filled ------------------------------------------------------

A = "zm_t__store_launch__a.bpmn"


def test_a_trigger_hands_over_its_values_before_its_mark() -> None:
    xml = unescape(compile(doc(handed_over()), "t").bpmn[A].decode())
    ms = xml[xml.index('id="a1__ms"') :].split("</bpmn:intermediateThrowEvent>")[0]
    given = [n for n in ("score", "owner", "a1_outcome") if f"'{n}', execution.getVariable" in ms]
    assert given == ["score", "owner", "a1_outcome"]
    assert max(ms.index(f"'{n}', exec") for n in given) < ms.index("'zm_ok_a1', 'true'")


def test_a_trigger_doesnt_hand_over_what_a_step_beside_or_a_for_each_fills() -> None:
    data = handed_over()
    lanes = data["flows"][0]["stages"][0]["tasks"][0]["lanes"]
    lanes[0][0] |= {"form": None}
    lanes[2][0] |= {"form": "a1"}  # A3 fills them, beside A1
    b = data["flows"][0]["stages"][1]
    del b["run_if"]
    b["tasks"] = b["tasks"][1:]
    data["flows"][0]["stages"][2] |= {
        "after": ["a"],
        "run_if": {"field": "score", "op": "gt", "value": 50},
        "if_not_met": "skip",
    }
    xml = unescape(compile(doc(data), "t").bpmn[A].decode())
    assert "'a1_outcome', execution.getVariable" in xml
    assert "'score', execution.getVariable" not in xml


def test_a_step_says_which_of_its_shown_fields_may_not_be_filled_yet() -> None:
    data = handed_over()
    data["fields"]["note"] = {"type": "text", "label": "Note"}
    rows = [[{"field": "note"}]]
    data["forms"]["a3"] = {"sections": [{"key": "s", "title": "A3", "rows": rows}]}
    data["flows"][0]["stages"][0]["tasks"][0]["lanes"][2][0] |= {"form": "a3"}
    b1 = data["flows"][0]["stages"][1]["tasks"][0]
    b1 |= {"show": ["score", "note"], "show_unfilled": ["note"]}
    schema = compile(doc(data), "t").forms["b1"].schema
    assert schema["x-zm-show"] == ["score", "note"]
    assert schema["x-zm-show-unfilled"] == ["note"]


def test_an_approval_that_stands_is_passed_only_when_a_repair_says_so() -> None:
    """Issue 550: `if_reopened: keep` puts a way round the approval after the step, taken on the
    flag a repair sets; without it the process is as it was."""
    data = triggers("skip")
    plain = compile(doc(data), "t").bpmn["zm_t__store_launch__a.bpmn"].decode()
    assert "__kept" not in plain and "zm_keep_" not in plain
    a2 = data["flows"][0]["stages"][0]["tasks"][0]["lanes"][1][0]
    a2["approval"] = a2["approval"] | {"if_reopened": "keep"}
    xml = unescape(compile(doc(data), "t").bpmn["zm_t__store_launch__a.bpmn"].decode())
    assert 'id="a2__kept"' in xml and "zm_keep_a2" in xml and "a1__kept" not in xml


def test_a_plain_trigger_with_if_reopened_waits_at_its_own_gate() -> None:
    data = triggers("skip")
    again = {"stage": "b", "needs": "ended", "if_reopened": "restart"}
    data["flows"][0]["stages"][2]["after"] = [again]
    assert 'id="after_c"' in main_of(data)
