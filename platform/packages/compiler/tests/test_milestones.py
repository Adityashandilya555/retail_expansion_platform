"""#409: a stage waits for one step of another (a milestone): a marker on the step's way on
sets a flag on the case's main instance, and the stage's own gate waits for it."""

from html import unescape

import pytest

from zm_compiler import compile

from .conftest import TWO_STAGE, doc, milestones

MAIN = "zm_t__store_launch.bpmn"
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
