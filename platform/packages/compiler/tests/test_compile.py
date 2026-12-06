import copy
import json
import re
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

import pytest

from zm_compiler import CompileError, compile, process_key
from zm_compiler.bpmn import Proc, set_var

from .conftest import doc, template

NS = {"bpmn": "http://www.omg.org/spec/BPMN/20100524/MODEL"}
OP = "{http://operaton.org/schema/1.0/bpmn}"


def tasks(xml: bytes) -> dict[str, ET.Element]:
    root = ET.fromstring(xml)
    return {t.get("id"): t for t in root.iter(f"{{{NS['bpmn']}}}userTask")}


def test_process_keys_and_resources(two_stage: dict[str, Any]) -> None:
    r = compile(doc(two_stage), "matrix-retail")
    assert r.process_keys == {"store_launch": "zm_matrix_retail__store_launch"}
    assert list(r.bpmn) == [
        "zm_matrix_retail__store_launch.bpmn",
        "zm_matrix_retail__store_launch__bd.bpmn",
        "zm_matrix_retail__store_launch__legal.bpmn",
    ]
    assert process_key("qsr", "x") == "zm_qsr__x"


def test_two_flows_in_one_release(two_stage: dict[str, Any]) -> None:
    second = copy.deepcopy(two_stage["flows"][0])
    second["key"] = "closure"
    for stage in second["stages"]:
        for t in stage["tasks"]:
            t["id"] = "cl_" + t["id"]
    two_stage["flows"].append(second)
    r = compile(doc(two_stage), "qsr")
    assert r.process_keys == {"store_launch": "zm_qsr__store_launch", "closure": "zm_qsr__closure"}
    mains = [k for k in r.bpmn if k.count("__") == 1]
    assert mains == ["zm_qsr__store_launch.bpmn", "zm_qsr__closure.bpmn"]
    assert len(r.bpmn) == 6
    assert {"start:store_launch", "start:closure"} <= set(r.forms)


def test_or_above_lists_every_higher_level(two_stage: dict[str, Any]) -> None:
    r = compile(doc(two_stage), "t")
    legal = tasks(r.bpmn["zm_t__store_launch__legal.bpmn"])["legal_review"]
    assert legal.get(OP + "candidateGroups") == "legal__L1,legal__L2"
    qsr = compile(template("qsr"), "qsr")
    lic = tasks(qsr.bpmn["zm_qsr__store_launch__statutory.bpmn"])["qsr_licences"]
    assert lic.get(OP + "candidateGroups") == "legal__L1,legal__L2,legal__L3"


def test_assignees_for_initiator_and_user_field() -> None:
    r = compile(template("matrix-retail"), "matrix-retail")
    bd = tasks(r.bpmn["zm_matrix_retail__store_launch__bd_qualification.bpmn"])
    assert bd["bd_site_details"].get(OP + "assignee") == "${initiator}"
    design = tasks(r.bpmn["zm_matrix_retail__store_launch__design.bpmn"])
    assert design["design_recce"].get(OP + "assignee") == "${design_exec}"
    assert "design_exec" in r.routing_vars["design_allocate"]


def test_every_form_key_is_a_plain_zm_key() -> None:
    for key in ("matrix-retail", "qsr"):
        r = compile(template(key), key)
        for xml in r.bpmn.values():
            text = xml.decode()
            keys = re.findall(r'operaton:formKey="([^"]*)"', text)
            assert keys and all(k.startswith("zm:") and "${" not in k for k in keys)
            assert "historyTimeToLive" not in text
        for t_id in r.forms:
            if not t_id.startswith("start:"):
                assert f'operaton:formKey="zm:{t_id}"' in "".join(
                    x.decode() for x in r.bpmn.values()
                )


def test_initiator_at_least_and_skip_gateway() -> None:
    r = compile(template("matrix-retail"), "matrix-retail")
    xml = r.bpmn["zm_matrix_retail__store_launch__bd_qualification.bpmn"].decode()
    assert "${!((initiator_groups.contains(&#x27;,bd__L2,&#x27;)))}" in xml or (
        "initiator_groups.contains(',bd__L2,')" in xml
    )
    assert 'id="bd_review_draft_skip"' in xml
    assert "${(initiator_groups.contains(',bd__L2,'))}" in xml


def test_route_has_an_otherwise_flow() -> None:
    r = compile(template("matrix-retail"), "matrix-retail")
    xml = r.bpmn["zm_matrix_retail__store_launch__legal.bpmn"].decode()
    assert 'name="Some pending"' in xml and 'name="Otherwise"' in xml
    pending = "!(((lic_fssai == true) &amp;&amp; (lic_health_trade == true)"
    assert f"${{{pending}" in xml and f"${{!({pending}" in xml  # the route, then Otherwise
    assert {"lic_fssai", "lic_fire_noc"} <= set(r.routing_vars["legal_licensing"])


def test_parallel_group_splits_and_joins() -> None:
    r = compile(template("matrix-retail"), "matrix-retail")
    xml = r.bpmn["zm_matrix_retail__store_launch__nso.bpmn"].decode()
    assert xml.count("<bpmn:parallelGateway") == 2


def test_main_process_joins_parallel_stages() -> None:
    r = compile(template("matrix-retail"), "matrix-retail")
    xml = r.bpmn["zm_matrix_retail__store_launch.bpmn"].decode()
    assert 'id="split_bd_loi"' in xml and 'id="join_design"' in xml
    assert 'calledElement="zm_matrix_retail__store_launch__legal"' in xml
    assert 'operaton:calledElementBinding="deployment"' in xml
    assert 'operaton:candidateStarterGroups="bd__L1,bd__L2"' in xml


def test_groups_follow_the_org() -> None:
    r = compile(template("qsr"), "qsr")
    assert [g.id for g in r.groups][:5] == [
        "bd__L1",
        "bd__L2",
        "legal__L1",
        "legal__L2",
        "legal__L3",
    ]
    assert r.groups[2].name == "Legal & Statutory L1 · Legal Executive"


def test_ui_is_the_apps_section_unchanged() -> None:
    wf = template("matrix-retail")
    r = compile(wf, "matrix-retail")
    assert r.ui == wf.apps.model_dump(mode="json", by_alias=True)
    assert all("apps" not in x.decode() and "task_inbox" not in x.decode() for x in r.bpmn.values())


def test_bad_slug_is_refused(two_stage: dict[str, Any]) -> None:
    with pytest.raises(CompileError, match="client slug"):
        compile(doc(two_stage), "Bad Slug")


def test_invalid_document_is_refused(two_stage: dict[str, Any]) -> None:
    wf = doc(two_stage)
    broken = wf.model_copy(deep=True)
    broken.flows[0].stages[1].tasks[0].outcomes[0].to = "nowhere"  # type: ignore[union-attr]
    with pytest.raises(CompileError, match="invalid workflow"):
        compile(broken, "t")


EVERY = Path(__file__).parent / "fixtures" / "every_construct.json"


def every_construct() -> Any:
    return doc(json.loads(EVERY.read_text()))


def test_a_one_button_task_has_no_gateway() -> None:
    # Operaton refuses an exclusive gateway with one conditional flow (ENGINE-09005, #213)
    r = compile(every_construct(), "ec")
    xml = r.bpmn["zm_ec__every__bd.bpmn"]
    root = ET.fromstring(xml)
    gateways = {g.get("id") for g in root.iter(f"{{{NS['bpmn']}}}exclusiveGateway")}
    assert "bd_submit_gw" not in gateways
    (out,) = [
        f for f in root.iter(f"{{{NS['bpmn']}}}sequenceFlow") if f.get("sourceRef") == "bd_submit"
    ]
    assert out.get("targetRef") == "bd_route" and out.get("name") == "Submit for review"
    assert out.find("bpmn:conditionExpression", NS) is None
    # the form still offers the button and sets the outcome
    assert "Submit for review" in json.dumps(r.forms["bd_submit"].schema)
    assert "bd_submit_outcome" in r.routing_vars["bd_submit"]


def test_a_gateway_with_one_conditional_flow_is_refused() -> None:
    p = Proc("p", "P")
    p.node("start", "start")
    p.node("t", "task", "T", form="zm:t", groups="g")
    p.node("t_gw", "xor")
    p.node("done", "end")
    p.flow("start", "t")
    p.flow("t", "t_gw")
    p.flow("t_gw", "done", "${x == 'a'}")
    with pytest.raises(CompileError, match="t_gw after t"):
        p.xml()


def test_a_task_name_cannot_be_an_expression() -> None:
    with pytest.raises(ValueError, match="expression"):
        Proc("p", "P").node("t", "task", "Hi #{execution}", form="zm:t", groups="g")


def test_stage_names_stay_inside_their_string_literal() -> None:
    assert set_var("stage", "Legal \\") == "${execution.setVariable('stage', 'Legal \\\\')}"
    assert set_var("stage", "it's") == "${execution.setVariable('stage', 'it\\'s')}"


def test_a_route_to_a_task_with_a_skip_rule_goes_through_its_skip_gateway() -> None:
    # without it, a task reached by a route ignored its skip_if (found in #213's review)
    root = ET.fromstring(compile(every_construct(), "ec").bpmn["zm_ec__every__bd.bpmn"])
    targets = {
        f.get("name"): f.get("targetRef")
        for f in root.iter(f"{{{NS['bpmn']}}}sequenceFlow")
        if f.get("sourceRef") == "bd_route_gw"
    }
    assert targets == {"Large": "bd_large_skip", "Otherwise": "bd_small"}


def test_a_parallel_split_has_one_incoming_flow() -> None:
    # bd_large and its skip both lead to the lanes: straight into the parallel gateway, the
    # engine waited for both and never started the lanes (#213's engine test)
    root = ET.fromstring(compile(every_construct(), "ec").bpmn["zm_ec__every__bd.bpmn"])
    flows = list(root.iter(f"{{{NS['bpmn']}}}sequenceFlow"))
    assert [f.get("sourceRef") for f in flows if f.get("targetRef") == "split4"] == ["enter4"]
    assert sorted(f.get("sourceRef") for f in flows if f.get("targetRef") == "enter4") == [
        "bd_large",
        "bd_large_skip",
    ]


def test_a_lane_task_with_a_skip_rule_enters_and_leaves_through_gateways() -> None:
    # the split went straight to the task (skip ignored), and a skip flow into the join would
    # make it wait for a third token
    root = ET.fromstring(compile(every_construct(), "ec").bpmn["zm_ec__every__bd.bpmn"])
    flows = [
        (f.get("sourceRef"), f.get("targetRef")) for f in root.iter(f"{{{NS['bpmn']}}}sequenceFlow")
    ]
    assert ("split4", "bd_lane_a_skip") in flows and ("split4", "bd_lane_a") not in flows
    assert sorted(src for src, tgt in flows if tgt == "join4") == ["bd_lane_a_out", "bd_lane_b"]
    assert sorted(src for src, tgt in flows if tgt == "bd_lane_a_out") == [
        "bd_lane_a",
        "bd_lane_a_skip",
    ]


def test_only_a_stage_start_is_asynchronous() -> None:
    """#261: finishing a stage commits the user's step before the next stage starts. The job runs
    the stage up to its first task, so the first step's `skip_if` and assignee fail as an incident;
    every later step's branches still run in the user's request, so a bad condition fails there."""
    import re

    r = compile(template("matrix-retail"), "matrix-retail")
    for name, blob in r.bpmn.items():
        xml = blob.decode()
        asyncs = re.findall(r'<bpmn:(\w+) id="([^"]+)"[^>]*operaton:asyncBefore="true"', xml)
        calls = re.findall(r'<bpmn:callActivity id="([^"]+)"', xml)
        assert sorted(i for _, i in asyncs) == sorted(calls), name
        assert {k for k, _ in asyncs} <= {"callActivity"}
        assert xml.count("<operaton:failedJobRetryTimeCycle>R3/PT1M<") == len(calls)
    main = r.bpmn["zm_matrix_retail__store_launch.bpmn"].decode()
    assert 'id="call_legal"' in main and main.count('operaton:asyncBefore="true"') >= 2


def _with_cfo(two_stage: dict[str, Any]) -> dict[str, Any]:
    two_stage["org"]["roles"] = [{"key": "cfo", "name": "CFO"}]
    return two_stage


def test_a_role_performer_gets_its_role_group(two_stage: dict[str, Any]) -> None:
    _with_cfo(two_stage)
    task = two_stage["flows"][0]["stages"][0]["tasks"][0]
    task["performer"] = {"role": "cfo"}
    r = compile(doc(two_stage), "qsr")
    t = tasks(r.bpmn["zm_qsr__store_launch__bd.bpmn"])[task["id"]]
    assert t.get(f"{OP}candidateGroups") == "role__cfo"


def test_role_starters_are_candidate_starter_groups(two_stage: dict[str, Any]) -> None:
    _with_cfo(two_stage)
    two_stage["flows"][0]["start"]["performers"].append({"role": "cfo"})
    xml = compile(doc(two_stage), "qsr").bpmn["zm_qsr__store_launch.bpmn"].decode()
    assert re.search(r'candidateStarterGroups="[^"]*role__cfo"', xml)


def test_every_role_is_a_release_group(two_stage: dict[str, Any]) -> None:
    _with_cfo(two_stage)
    r = compile(doc(two_stage), "qsr")
    assert [(g.id, g.name) for g in r.groups][-1] == ("role__cfo", "CFO")


def _node(root: ET.Element, tag: str, id_: str) -> ET.Element:
    return next(n for n in root.iter(f"{{{NS['bpmn']}}}{tag}") if n.get("id") == id_)


def test_a_subflow_is_one_process_called_by_each_user() -> None:
    r = compile(every_construct(), "ec")
    assert r.subflow_keys == {"kyc": "zm_ec__sub__kyc"}
    assert "zm_ec__sub__kyc.bpmn" in r.bpmn
    assert "zm_ec__sub__kyc__id_check.bpmn" in r.bpmn
    assert "zm_ec__sub__kyc__aml.bpmn" in r.bpmn
    main = ET.fromstring(r.bpmn["zm_ec__every.bpmn"])
    call = _node(main, "callActivity", "call_kyc_step")
    assert call.get("calledElement") == "zm_ec__sub__kyc"
    assert call.get(f"{OP}calledElementBinding") == "deployment"
    ext = [(e.tag.split("}")[1], e.get("variables")) for e in call.iter() if e.get("variables")]
    assert ext == [("in", "all"), ("out", "all")]
    sub = ET.fromstring(r.bpmn["zm_ec__sub__kyc.bpmn"])
    inner = _node(sub, "callActivity", "call_aml")
    assert inner.get("calledElement") == "zm_ec__sub__kyc__aml"
    start = _node(sub, "startEvent", "start")
    assert start.get(f"{OP}formKey") is None
    assert "case_status" not in r.bpmn["zm_ec__sub__kyc.bpmn"].decode()
    assert not any(k.startswith("start:kyc") for k in r.forms)


def test_a_subflow_no_flow_uses_is_not_deployed() -> None:
    wf = every_construct()
    wf.flows[0].stages.pop()
    r = compile(wf, "ec")
    assert r.subflow_keys == {}
    assert not any("__sub__" in k for k in r.bpmn)


def test_a_close_inside_a_subflow_reaches_the_case() -> None:
    r = compile(every_construct(), "ec")
    text = r.bpmn["zm_ec__every.bpmn"].decode()
    sub = ET.fromstring(r.bpmn["zm_ec__sub__kyc.bpmn"])
    # the subflow re-throws each inner close under its own code
    boundary = _node(sub, "boundaryEvent", "closed_aml")
    assert boundary.get("attachedToRef") == "call_aml"
    assert 'errorRef="Error_CLOSED_aml"' in r.bpmn["zm_ec__sub__kyc.bpmn"].decode()
    assert "terminateEventDefinition" not in r.bpmn["zm_ec__sub__kyc.bpmn"].decode()
    # the using flow catches both codes on the call and closes the case as main does
    main = ET.fromstring(r.bpmn["zm_ec__every.bpmn"])
    for k in ("id_check", "aml"):
        b = _node(main, "boundaryEvent", f"closed_{k}")
        assert b.get("attachedToRef") == "call_kyc_step"
        assert f'errorRef="Error_CLOSED_{k}"' in text
        assert f"closed:{k}" in text


def test_two_processes_with_one_key_are_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    """Belt and braces behind validation: a flow `sub__kyc` and sub-flow `kyc` share a key."""
    import sys

    compiled = sys.modules["zm_compiler.compile"]

    wf = every_construct()
    wf.flows[0].key = "sub__kyc"
    monkeypatch.setattr(compiled, "validate", lambda *_, **__: [])
    with pytest.raises(CompileError, match="two processes would have the key"):
        compile(wf, "ec")


def _every_bd() -> ET.Element:
    return ET.fromstring(compile(every_construct(), "ec").bpmn["zm_ec__every__bd.bpmn"])


def test_start_case_is_an_external_task_on_zm_start_case() -> None:
    root = _every_bd()
    (svc,) = [
        s for s in root.iter(f"{{{NS['bpmn']}}}serviceTask") if s.get("id") == "bd_open_follow_up"
    ]
    assert svc.get(OP + "type") == "external" and svc.get(OP + "topic") == "zm-start-case"
    assert svc.get("name") == "Open a follow-up"
    r = compile(every_construct(), "ec")
    assert {"bd_open_follow_up_child", "bd_open_follow_up_result"} <= set(
        r.routing_vars["bd_open_follow_up"]
    )
    assert "bd_open_follow_up" not in r.forms  # no performer, no form


def test_wait_adds_a_message_catch_named_for_the_step() -> None:
    root = _every_bd()
    (catch,) = list(root.iter(f"{{{NS['bpmn']}}}intermediateCatchEvent"))
    assert catch.get("id") == "bd_open_follow_up_wait"
    ref = catch.find("bpmn:messageEventDefinition", NS).get("messageRef")
    assert ref == "Msg_bd_open_follow_up"
    (msg,) = list(root.iter(f"{{{NS['bpmn']}}}message"))
    assert msg.get("id") == ref and msg.get("name") == "zm_child_done__bd_open_follow_up"
    flows = {
        (f.get("sourceRef"), f.get("targetRef")) for f in root.iter(f"{{{NS['bpmn']}}}sequenceFlow")
    }
    assert ("bd_open_follow_up", "bd_open_follow_up_wait") in flows
    assert ("bd_open_follow_up_wait", "bd_after_follow_up_skip") in flows
    # without `wait` there is no catch and no message
    wf = json.loads(EVERY.read_text())
    step = next(
        t for t in wf["flows"][0]["stages"][0]["tasks"] if t.get("id") == "bd_open_follow_up"
    )
    step["start_case"]["wait"] = False
    wf["flows"][0]["stages"][0][
        "tasks"
    ].pop()  # its rule reads the result: a step that doesn't wait has none
    xml = compile(doc(wf), "ec").bpmn["zm_ec__every__bd.bpmn"]
    assert b"intermediateCatchEvent" not in xml and b"<bpmn:message " not in xml


def test_a_rule_on_a_steps_result_reads_the_result_variable() -> None:
    root = _every_bd()
    flows = list(root.iter(f"{{{NS['bpmn']}}}sequenceFlow"))
    skips = [
        f.find("bpmn:conditionExpression", NS).text
        for f in flows
        if f.get("sourceRef") == "bd_after_follow_up_skip"
        and f.find("bpmn:conditionExpression", NS) is not None
    ]
    assert "${(bd_open_follow_up_result == 'rejected')}" in skips
    # a task's outcome still reads `<task>_outcome`
    from zm_compiler.conditions import juel
    from zm_schema.models import OutcomeRule

    rule = OutcomeRule.model_validate({"outcome": {"task": "t", "is": "ok"}})
    assert juel(rule, {}, {}) == "(t_outcome == 'ok')"
    assert juel(rule, {}, {}, {"t"}) == "(t_result == 'ok')"
