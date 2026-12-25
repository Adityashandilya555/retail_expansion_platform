"""Stage conditions, stage results and what a reject does (#216)."""

import copy
import re
from typing import Any

import pytest

from zm_compiler import compile
from zm_schema import validate

from .conftest import TWO_STAGE, doc, scored, two_tracks

MAIN = "zm_t__store_launch.bpmn"
KYC = "zm_t__store_launch__kyc.bpmn"


def test_run_if_puts_a_gateway_before_the_stage_and_a_skip_beside_it() -> None:
    xml = compile(doc(two_tracks()), "t").bpmn[MAIN].decode()
    assert 'id="run_finance" name="Run Finance?"' in xml
    # true: the stage; the default flow: a skip that marks it, then the same merge
    assert 'sourceRef="run_finance" targetRef="call_finance"><bpmn:conditionExpression' in xml
    assert "(execution.getVariable('kyc_result') == 'completed')" in xml
    flow = re.search(r'id="(f\d+)" sourceRef="run_finance" targetRef="skip_finance"', xml)
    assert flow is not None
    assert f'id="run_finance" name="Run Finance?" default="{flow[1]}"' in xml
    assert "setVariable('m_finance', 'skipped')" in xml
    assert "setVariable('finance_result', 'skipped')" in xml
    assert 'sourceRef="call_finance" targetRef="ran_finance"' in xml
    assert 'sourceRef="skip_finance" targetRef="ran_finance"' in xml
    # both tracks end at the case's end: the merge after Finance, and Site
    assert 'sourceRef="ran_finance" targetRef="join_end"' in xml
    assert 'sourceRef="call_site" targetRef="join_end"' in xml


def test_a_guarded_stage_behind_a_join_and_before_a_split() -> None:
    data = two_tracks()
    stages = data["flows"][0]["stages"]
    stages[2]["after"] = [
        {"stage": "kyc", "needs": "ended"},
        "site",
    ]  # Finance waits for both tracks
    stages.append(
        {**copy.deepcopy(stages[3]), "key": "a", "after": [{"stage": "finance", "needs": "ended"}]}
    )
    stages[-1]["tasks"][0]["id"] = "a_task"
    stages.append(
        {**copy.deepcopy(stages[3]), "key": "b", "after": [{"stage": "finance", "needs": "ended"}]}
    )
    stages[-1]["tasks"][0]["id"] = "b_task"
    xml = compile(doc(data), "t").bpmn[MAIN].decode()
    assert 'sourceRef="join_finance" targetRef="run_finance"' in xml
    assert 'sourceRef="ran_finance" targetRef="split_finance"' in xml
    assert 'sourceRef="call_finance" targetRef="split_finance"' not in xml


def test_stages_set_their_result_once_any_stage_reads_or_sets_one() -> None:
    r = compile(doc(two_tracks()), "t")
    for stage in ("bd", "kyc", "finance", "site"):
        xml = r.bpmn[f"zm_t__store_launch__{stage}.bpmn"].decode()
        assert f"setVariable('{stage}_result', 'completed')" in xml
    plain = compile(doc(TWO_STAGE), "t")
    assert all(b"_result" not in xml for xml in plain.bpmn.values())


def test_end_stage_rejects_to_a_terminate_end_with_the_result() -> None:
    xml = compile(doc(two_tracks()), "t").bpmn[KYC].decode()
    end = '<bpmn:endEvent id="kyc_check__appr_legal_L2_reject_end" name="Rejected">'
    assert end in xml
    after = xml.split(end, 1)[1].split("</bpmn:endEvent>")[0]
    assert "setVariable('kyc_result', 'rejected')" in after
    assert "<bpmn:terminateEventDefinition />" in after
    assert "Error_CLOSED" not in xml  # the case isn't closed


def test_reject_case_is_the_default_reject() -> None:
    """Issue 552: a reject left out rejects the case; the case's process catches it beside a
    close, and only for the stage that can reject."""
    for on_reject in ("reject_case", None):
        data = two_tracks(on_reject)
        if on_reject is None:
            del data["flows"][0]["stages"][1]["tasks"][0]["approval"]["on_reject"]
        xml = compile(doc(data), "t").bpmn[KYC].decode()
        assert 'targetRef="kyc_check__appr_legal_L2_reject_end" name="Reject"' in xml
        assert 'errorRef="Error_REJECTED"' in xml and "Error_CLOSED" not in xml
        main = compile(doc(data), "t").bpmn["zm_t__store_launch.bpmn"].decode()
        assert "setVariable('case_status', 'rejected:kyc')" in main
        assert "'closed:kyc'" in main  # a breach may still close it
        assert "'rejected:bd'" not in main


def test_a_close_case_reject_and_an_older_drafts_still_close_the_case() -> None:
    old = two_tracks("close_case")
    old["schema_version"] = 7
    del old["flows"][0]["stages"][1]["tasks"][0]["approval"]["on_reject"]
    for data in (two_tracks("close_case"), old):
        r = compile(doc(data), "t")
        assert 'errorRef="Error_CLOSED"' in r.bpmn[KYC].decode()
        assert not any(b"REJECTED" in xml for xml in r.bpmn.values())


def test_a_button_that_rejects_the_case_asks_why() -> None:
    """Issue 552: `@reject` needs a comment always, and offers its reasons."""
    data = copy.deepcopy(TWO_STAGE)
    data["schema_version"] = 9
    reject = data["flows"][0]["stages"][1]["tasks"][0]["outcomes"][1]
    del reject["comment_required"]
    title = {"id": "title", "label": "Title not clear"}
    reject.update(to="@reject", reject_reasons=[title])
    r = compile(doc(data), "t")
    schema = r.forms["legal_review"].schema
    options = schema["properties"]["legal_review_outcome"]["x-zm-options"]
    assert options[1] == {"id": "reject", "label": "Reject", "reasons": [title]}
    assert "reasons" not in options[0]
    assert schema["then"]["required"] == ["legal_review_comment"]
    assert 'errorRef="Error_REJECTED"' in r.bpmn["zm_t__store_launch__legal.bpmn"].decode()


def test_a_route_that_ends_the_case_passes_an_event_of_its_own() -> None:
    """Issue 495: it leads where a button's does; the event is how the history tells it."""
    low = {"when": {"field": "score", "op": "lt", "value": 30}, "label": "Score too low"}
    for to, error in (("@reject", "REJECTED"), ("@close", "CLOSED"), ("@end", None)):
        r = compile(doc(scored([low | {"to": to}])), "t")
        xml = r.bpmn["zm_t__store_launch__legal.bpmn"].decode()
        assert ('id="legal_review__ends_0" name="Score too low"' in xml) == (error is not None)
        assert re.findall(r'errorRef="Error_(\w+)"', xml) == ([error] if error else [])
        main = r.bpmn["zm_t__store_launch.bpmn"].decode()
        assert ("rejected_legal" in main) == (to == "@reject")


def test_reject_to_a_task_is_a_rework_loop() -> None:
    xml = compile(doc(two_tracks({"to": "kyc_check"})), "t").bpmn[KYC].decode()
    assert 'targetRef="kyc_check" name="Reject"' in xml
    assert "Error_CLOSED" not in xml


def _errors(data: dict[str, Any]) -> list[str]:
    return [f"{e.path}: {e.message}" for e in validate(data)]


@pytest.mark.parametrize(
    ("change", "error"),
    [
        (
            lambda s: s[2].update(run_if={"stage": "site", "is": "completed"}),
            "stages[2].run_if.stage: 'site' is not a stage this one runs after",
        ),
        (
            lambda s: s[3]["tasks"][0].update(skip_if={"stage": "bd", "is": "completed"}),
            "skip_if: a stage's result is read only by a later stage's run_if",
        ),
        (
            lambda s: s[1]["tasks"][0]["approval"].update(on_reject={"to": "nope"}),
            "approval.on_reject.to: 'nope' is not a task in stage 'kyc'",
        ),
        (
            lambda s: s[1]["tasks"][0]["approval"].update(allow_reject=False),
            "approval.on_reject: on_reject needs allow_reject",
        ),
    ],
)
def test_semantics_refuse(change: Any, error: str) -> None:
    data = two_tracks()
    change(data["flows"][0]["stages"])
    assert any(error in e for e in _errors(data)), _errors(data)
    with pytest.raises(ValueError):  # the model's validation, before the compiler
        compile(doc(data), "t")


def test_a_field_cant_take_a_stage_results_name() -> None:
    data = two_tracks()
    data["fields"]["kyc_result"] = {"type": "text", "label": "KYC"}
    data["forms"]["start"]["sections"][0]["rows"].append([{"field": "kyc_result"}])
    data["flows"][0]["stages"][2]["run_if"] = {"field": "kyc_result", "op": "is_set"}
    assert any("kyc_result" in e and "rename" in e for e in _errors(data)), _errors(data)
