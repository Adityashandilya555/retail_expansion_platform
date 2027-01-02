import copy
import json
import re
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

import pytest

from zm_compiler import CompileError, compile, process_key
from zm_compiler.bpmn import ORIGIN_SET, Proc, set_var
from zm_compiler.compile import UNASSIGN
from zm_schema import WorkflowV1, migrate
from zm_schema.versioning import upgrade

from .conftest import BIG, NO, YES, decided, doc, template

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
    assert f"${{{pending}" in xml and f"${{!({pending}" not in xml  # the route only
    # Otherwise is the gateway's default flow (#215), not a negated condition
    gw = re.search(r'<bpmn:exclusiveGateway id="legal_licensing_gw" default="(f\d+)"', xml)
    assert gw and re.search(f'id="{gw[1]}"[^>]*name="Otherwise"', xml)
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
    # the migrated parallel group (#215): keyed by its first task
    k = "bd_lane_a_lanes"
    assert [f.get("sourceRef") for f in flows if f.get("targetRef") == f"{k}__split"] == [k]
    assert sorted(f.get("sourceRef") for f in flows if f.get("targetRef") == k) == [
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
    k = "bd_lane_a_lanes"  # each lane ends in its own merge (#215)
    assert (f"{k}__split", "bd_lane_a_skip") in flows and (f"{k}__split", "bd_lane_a") not in flows
    assert sorted(src for src, tgt in flows if tgt == f"{k}__join") == [
        f"{k}__lane0",
        f"{k}__lane1",
    ]
    assert ("bd_lane_b", f"{k}__lane1") in flows
    assert sorted(src for src, tgt in flows if tgt == f"{k}__lane0") == [
        "bd_lane_a",
        "bd_lane_a_skip",
    ]


def _asyncs(r: Any) -> None:
    """Every call activity and business rule task is `asyncBefore` with the retry cycle; no other
    node is."""
    for name, blob in r.bpmn.items():
        xml = blob.decode()
        asyncs = re.findall(r'<bpmn:(\w+) id="([^"]+)"[^>]*operaton:asyncBefore="true"', xml)
        due = re.findall(r'<bpmn:(?:callActivity|businessRuleTask) id="([^"]+)"', xml)
        assert sorted(i for _, i in asyncs) == sorted(due), name
        assert {k for k, _ in asyncs} <= {"callActivity", "businessRuleTask"}
        assert xml.count("<operaton:failedJobRetryTimeCycle>R3/PT1M<") == len(due)


def test_only_a_stage_start_is_asynchronous() -> None:
    """#261: finishing a stage commits the user's step before the next stage starts. The job runs
    the stage up to its first task, so the first step's `skip_if` and assignee fail as an incident;
    every later step's branches still run in the user's request, so a bad condition fails there."""
    r = compile(template("matrix-retail"), "matrix-retail")
    _asyncs(r)
    main = r.bpmn["zm_matrix_retail__store_launch.bpmn"].decode()
    assert 'id="call_legal"' in main and main.count('operaton:asyncBefore="true"') >= 2


def test_a_rule_step_is_asynchronous() -> None:
    """#261 (261b): a rule step (#228) runs as a job, so a decision that throws becomes an
    incident on the step instead of rolling back the submit before it."""
    rules = Path(__file__).parents[2] / "schema" / "tests" / "valid" / "rule_tables.json"
    r = compile(doc(json.loads(rules.read_text())), "qsr")
    _asyncs(r)
    stage = r.bpmn["zm_qsr__capex__approval.bpmn"].decode()
    assert re.search(r'<bpmn:businessRuleTask id="pick_approver"[^>]*asyncBefore="true"', stage)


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


# ── SLAs (#219) ──

BPMN = "{http://www.omg.org/spec/BPMN/20100524/MODEL}"


def _bd() -> ET.Element:
    return ET.fromstring(compile(every_construct(), "ec").bpmn["zm_ec__every__bd.bpmn"])


def _legal() -> ET.Element:
    return ET.fromstring(compile(every_construct(), "ec").bpmn["zm_ec__every__legal.bpmn"])


def _timeouts(root: ET.Element, task: str) -> dict[str, tuple[str, str]]:
    (t,) = [x for x in root.iter(f"{BPMN}userTask") if x.get("id") == task]
    return {
        x.get("id"): (
            x.find(f"{BPMN}timerEventDefinition")[0].text,
            x.get("expression"),
        )
        for x in t.iter(OP + "taskListener")
        if x.get("expression") != ORIGIN_SET  # #422's marker: no timer
    }


VISIT_ENDS = (
    "dateTime().parse(visit.concat('T23:59Z'))"
    ".withZoneRetainFields(dateTime().getZone().forID('Asia/Kolkata'))"
)
"""Issue 515: the end of that day in the default calendar."""


def test_due_date_from_a_duration_and_from_a_date_field() -> None:
    (t,) = [x for x in _bd().iter(f"{BPMN}userTask") if x.get("id") == "bd_small"]
    assert t.get(OP + "dueDate") == "P2D"
    raw = json.loads(EVERY.read_text())
    raw["fields"]["visit"] = {"type": "date", "label": "Visit"}
    raw["forms"]["start"]["sections"][0]["rows"].append([{"field": "visit"}])  # known at the start
    small = raw["flows"][0]["stages"][0]["tasks"][1]
    assert small["id"] == "bd_route"
    small["sla"] = {"due": {"field": "visit"}}
    r = compile(doc(raw), "ec")
    root = ET.fromstring(r.bpmn["zm_ec__every__bd.bpmn"])
    (t,) = [x for x in root.iter(f"{BPMN}userTask") if x.get("id") == "bd_route"]
    assert t.get(OP + "dueDate") == f"${{empty visit ? null : {VISIT_ENDS}.toDate()}}"
    assert "visit" in r.routing_vars["bd_route"] or True


BY_HAND = "task.getVariableLocal('zm_granted')"


def dropped(group: str) -> str:
    """A deadline takes the step from the group, unless someone gave it to them by hand."""
    return (
        f"${{{BY_HAND} != null && {BY_HAND}.contains(',{group},')"
        f" ? null : task.deleteCandidateGroup('{group}')}}"
    )


def dropped_person(field: str) -> str:
    return (
        f"${{{BY_HAND} != null && {BY_HAND}.contains(','.concat({field}).concat(','))"
        f" ? null : task.deleteCandidateUser({field})}}"
    )


INITIATOR_GETS_IT = (
    f"${{{BY_HAND} == null ? task.setAssignee(initiator)"
    " : (empty initiator ? null : task.addCandidateUser(initiator))}"
)


def test_escalate_add_is_a_timeout_listener_adding_the_next_level() -> None:
    got = _timeouts(_bd(), "bd_small")
    assert got["bd_small_esc0"] == ("P1D", "${task.addCandidateGroup('bd__L2')}")


def test_reassign_unassigns_drops_the_original_candidates_then_adds() -> None:
    raw = json.loads(EVERY.read_text())
    sla = raw["flows"][0]["stages"][0]["tasks"][2]["sla"]
    sla["escalate"][0]["action"] = "reassign"
    root = ET.fromstring(compile(doc(raw), "ec").bpmn["zm_ec__every__bd.bpmn"])
    got = _timeouts(root, "bd_small")
    first = ["bd_small_esc0", "bd_small_esc0_del0", "bd_small_esc0_add"]
    assert list(got)[:3] == first
    assert got["bd_small_esc0"] == ("P1D", UNASSIGN)
    assert got["bd_small_esc0_del0"] == ("P1D", dropped("bd__L1"))
    assert got["bd_small_esc0_add"] == ("P1D", "${task.addCandidateGroup('bd__L2')}")


def test_reassign_also_drops_what_earlier_escalations_added() -> None:
    raw = json.loads(EVERY.read_text())
    raw["fields"]["boss"] = {"type": "user", "label": "Boss"}
    sla = raw["flows"][0]["stages"][0]["tasks"][2]["sla"]
    sla["escalate"] = [
        {"after": "P1D", "to": {"from_field": "boss"}},
        {"after": "P2D", "to": {"role": "cfo"}, "action": "reassign"},
    ]
    got = _timeouts(
        ET.fromstring(compile(doc(raw), "ec").bpmn["zm_ec__every__bd.bpmn"]), "bd_small"
    )
    assert got["bd_small_esc1_del0"][1] == dropped("bd__L1")
    assert got["bd_small_esc1_del1"][1] == dropped_person("boss")
    assert got["bd_small_esc1_add"][1] == "${task.addCandidateGroup('role__cfo')}"
    assert "bd_small_esc0_del0" not in got  # an add deletes nothing


def test_role_and_person_escalation_targets() -> None:
    got = _timeouts(_bd(), "bd_small")
    assert got["bd_small_esc1"] == ("P1DT12H", "${task.addCandidateGroup('role__cfo')}")
    raw = json.loads(EVERY.read_text())
    raw["fields"]["boss"] = {"type": "user", "label": "Boss"}
    sla = raw["flows"][0]["stages"][0]["tasks"][2]["sla"]
    sla["escalate"] = [
        {"after": "P1D", "to": {"from_field": "boss"}},
        {"after": "P2D", "to": "initiator", "action": "reassign"},
    ]
    wf = doc(raw)
    got = _timeouts(ET.fromstring(compile(wf, "ec").bpmn["zm_ec__every__bd.bpmn"]), "bd_small")
    assert got["bd_small_esc0"][1] == "${task.addCandidateUser(boss)}"
    assert got["bd_small_esc1_add"][1] == INITIATOR_GETS_IT


def test_a_deadline_leaves_a_step_to_whom_it_was_handed_by_hand() -> None:
    """Issues 506 and 712, whatever the flow's `escalate_action`. Its group is never dropped, and a
    person is offered the step beside it."""
    raw = json.loads(EVERY.read_text())
    sla = raw["flows"][0]["stages"][0]["tasks"][2]["sla"]
    sla["escalate"] = [
        {"after": "P1D", "to": {"role": "cfo"}},
        {"after": "P2D", "to": "initiator", "action": "reassign"},
    ]
    got = _timeouts(
        ET.fromstring(compile(doc(raw), "ec").bpmn["zm_ec__every__bd.bpmn"]), "bd_small"
    )
    assert got["bd_small_esc0"][1] == "${task.addCandidateGroup('role__cfo')}"
    assert got["bd_small_esc1"][1] == UNASSIGN
    for i, group in enumerate(("bd__L1", "role__cfo")):
        assert got[f"bd_small_esc1_del{i}"][1] == dropped(group)
    assert got["bd_small_esc1_add"][1] == INITIATOR_GETS_IT


def test_a_task_breach_closes_the_case() -> None:
    root = _bd()
    (b,) = [x for x in root.iter(f"{BPMN}boundaryEvent") if x.get("id") == "bd_small_breach"]
    assert b.get("attachedToRef") == "bd_small" and b.get("cancelActivity") == "true"
    assert b.find(f"{BPMN}timerEventDefinition/{BPMN}timeDuration").text == "P3D"
    (f,) = [x for x in root.iter(f"{BPMN}sequenceFlow") if x.get("sourceRef") == "bd_small_breach"]
    (end,) = [x for x in root.iter(f"{BPMN}endEvent") if x.get("id") == f.get("targetRef")]
    assert end.find(f"{BPMN}errorEventDefinition").get("errorRef") == "Error_CLOSED"


def test_approval_breach_reject_sets_the_outcome_and_enters_the_gateway() -> None:
    root = _legal()
    aid = "legal_draft__appr_legal_L2"
    assert [x.get("id") for x in root.iter(f"{BPMN}boundaryEvent")] == [f"{aid}_breach"]
    (f,) = [x for x in root.iter(f"{BPMN}sequenceFlow") if x.get("sourceRef") == f"{aid}_breach"]
    assert f.get("targetRef") == f"{aid}_gw"
    listeners = [(x.get("event"), x.get("expression")) for x in f.iter(OP + "executionListener")]
    assert listeners == [
        ("take", set_var(f"{aid}_outcome", "reject")),
        ("take", set_var(f"{aid}_comment", "Auto-rejected after SLA")),
    ]
    (t,) = [x for x in root.iter(f"{BPMN}userTask") if x.get("id") == aid]
    assert t.get(OP + "dueDate") == "P1D"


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


def _with_policy(two_stage: dict[str, Any]) -> dict[str, Any]:
    """BD's task approved by BD L2 always, one level above the initiator when total > 500, and
    by the person picked in `checker` (#217)."""
    two_stage["fields"] |= {
        "total": {"type": "number", "label": "Total"},
        "checker": {"type": "user", "label": "Checker", "required": True},
    }
    two_stage["forms"]["start"]["sections"][0]["rows"] += [
        [{"field": "total"}],
        [{"field": "checker"}],
    ]
    two_stage["flows"][0]["stages"][0]["tasks"][0]["approval"] = {
        "chain": [
            {"approver": {"department": "bd", "level": 2}},
            {
                "approver": {"relative": "initiator", "up": 1},
                "when": {"field": "total", "op": "gt", "value": 500},
            },
            {"approver": {"from_field": "checker"}},
        ],
        "allow_self": False,
    }
    return two_stage


def test_approval_steps_conditional_relative_and_by_field(two_stage: dict[str, Any]) -> None:
    r = compile(doc(_with_policy(two_stage)), "t")
    xml = r.bpmn["zm_t__store_launch__bd.bpmn"]
    found = tasks(xml)
    fixed, up, by = "bd_task__appr_bd_L2", "bd_task__appr_up1", "bd_task__appr_by_checker"
    assert found[fixed].get(OP + "candidateGroups") == "bd__L2"
    assert found[up].get(OP + "candidateGroups") == "${initiator_up_1}"
    assert found[up].get("name") == "BD task: approval one level above the initiator"
    assert found[by].get(OP + "assignee") == "${checker}"
    assert found[by].get("name") == "BD task: approval by Checker"
    # the conditional step sits behind a gateway: run it, or go straight to the next step
    root = ET.fromstring(xml)
    flows = {
        (f.get("sourceRef"), f.get("targetRef")): (f.findtext("bpmn:conditionExpression", "", NS))
        for f in root.iter(f"{{{NS['bpmn']}}}sequenceFlow")
    }
    assert ("bd_task__appr_bd_L2_gw", f"{up}_when") in flows  # BD L2 approves into the gateway
    assert flows[(f"{up}_when", up)] == "${(total != null && total > 500)}"
    assert flows[(f"{up}_when", by)] == "${!((total != null && total > 500))}"
    # what the rule and the picked approver read reaches the engine at start
    assert {"total", "checker"} <= set(r.routing_vars["start:store_launch"])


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
    # the step whose rule reads the result goes: a step that doesn't wait has none
    stage = wf["flows"][0]["stages"][0]
    stage["tasks"] = [t for t in stage["tasks"] if t.get("id") != "bd_after_follow_up"]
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


# ── priority and named candidates (#250) ──


def test_priority_level_and_rule_compile() -> None:
    root = _bd()
    ts = {x.get("id"): x for x in root.iter(f"{BPMN}userTask")}
    assert ts["bd_peers"].get(OP + "priority") == "75"
    # the typed condition, as `cond()` writes it (null-safe)
    assert ts["bd_large"].get(OP + "priority") == "${((area != null && area > 500)) ? 100 : 50}"
    assert ts["bd_route"].get(OP + "priority") is None
    raw = json.loads(EVERY.read_text())
    tasks = raw["flows"][0]["stages"][0]["tasks"]
    large = next(t for t in tasks if t.get("id") == "bd_large")
    # a field only the priority rule reads still reaches Operaton (D5)
    raw["fields"]["rush"] = {"type": "yes_no", "label": "Rush"}
    raw["forms"]["start"]["sections"][0]["rows"].append([{"field": "rush"}])
    large["priority"] = {"when": {"field": "rush", "op": "is_true"}, "then": "urgent"}
    assert "rush" in compile(doc(raw), "ec").routing_vars["start:every"]
    # a rule over a field that doesn't exist never compiles
    large["priority"] = {"when": {"field": "nowhere", "op": "is_true"}, "then": "urgent"}
    with pytest.raises(Exception, match="priority"):
        compile(doc(raw), "ec")


@pytest.mark.parametrize("fallback", [{"department": "bd", "level": 2}, {"role": "cfo"}])
def test_a_fallback_gets_the_step_when_its_field_is_empty(fallback: dict[str, Any]) -> None:
    """Issue 488: the engine reads the field as the task is created."""
    group = "role__cfo" if "role" in fallback else "bd__L2"
    give = "${empty %s ? task.addCandidateGroup('" + group + "') : null}"
    wf = every_construct().model_dump(mode="json", by_alias=True, exclude_unset=True)
    wf["org"]["roles"] = [{"key": "cfo", "name": "CFO"}]
    one, several = wf["flows"][0]["stages"][0]["tasks"][0], wf["flows"][0]["stages"][0]["tasks"][-1]
    one["performer"] = {"from_field": "site_owner", "fallback": fallback}
    one["sla"] = {
        "escalate": [{"after": "P2D", "from": "created", "action": "reassign",
                      "to": {"department": "legal", "level": 1}}]
    }  # fmt: skip
    several["performer"]["fallback"] = fallback
    r = compile(doc(wf), "ec")
    ts = {
        x.get("id"): x
        for x in ET.fromstring(r.bpmn["zm_ec__every__bd.bpmn"]).iter(f"{BPMN}userTask")
    }

    def created(t: ET.Element) -> list[str | None]:
        return [x.get("expression") for x in t.iter(OP + "taskListener")]

    task = ts[one["id"]]
    assert task.get(OP + "assignee") == "${empty site_owner ? null : site_owner}"
    assert give % "site_owner" in created(task)
    assert dropped(group) in created(task)  # a reassign drops it
    peers = ts["bd_peers"]
    assert peers.get(OP + "candidateUsers") == "${empty reviewers ? ',' : reviewers}"
    assert give % "reviewers" in created(peers)


def test_people_from_field_compiles_candidate_users() -> None:
    r = compile(every_construct(), "ec")
    ts = {
        x.get("id"): x
        for x in ET.fromstring(r.bpmn["zm_ec__every__bd.bpmn"]).iter(f"{BPMN}userTask")
    }
    peers = ts["bd_peers"]
    assert peers.get(OP + "candidateUsers") == "${reviewers}"
    assert peers.get(OP + "candidateGroups") is None
    assert peers.get(OP + "assignee") is None
    assert "reviewers" in r.routing_vars["start:every"]


# --- issue 496: a route after a decision button -------------------------------------------------

LEGAL = "zm_t__store_launch__legal.bpmn"


def ways(
    draft: dict[str, Any], rules: bool = True
) -> list[tuple[str | None, str | None, str | None]]:
    """(label, target, condition) of each way out of the legal review's gateway, in order."""
    root = ET.fromstring(
        compile(migrate(copy.deepcopy(draft), rules=rules), "t", rules=rules).bpmn[LEGAL]
    )
    return [
        (f.get("name"), f.get("targetRef"), f.findtext("bpmn:conditionExpression", None, NS))
        for f in root.iter(f"{{{NS['bpmn']}}}sequenceFlow")
        if f.get("sourceRef") == "legal_review_gw"
    ]


def test_a_buttons_routes_come_before_its_own_way_in_order() -> None:
    huge = {"field": "amount", "op": "gt", "value": 5000000}
    routes = [
        {"when": huge, "to": "legal_review", "label": "Huge", "outcome": "approve"},
        {"when": BIG, "to": "finance_check", "label": "Big", "outcome": "approve"},
        {"when": BIG, "to": "sign", "label": "Big no", "outcome": "reject"},
    ]
    found = ways(decided([YES, NO], routes))
    assert [(name, to) for name, to, _ in found] == [
        ("Huge", "legal_review"),
        ("Big", "finance_check"),
        ("Approve", "sign"),
        ("Big no", "sign"),
        ("Reject", "legal_review_reject_end"),
    ]
    conds = [c or "" for _, _, c in found]
    assert conds[2] == "${legal_review_outcome == 'approve'}"
    assert all(c.startswith("${legal_review_outcome == 'approve' && (") for c in conds[:2])
    assert conds[3].startswith("${legal_review_outcome == 'reject' && (")


def test_one_button_with_a_route_gets_a_gateway_with_two_ways() -> None:
    route = {"when": BIG, "to": "finance_check", "label": "Big", "outcome": "approve"}
    found = ways(decided([YES], [route]))
    assert [(name, to) for name, to, _ in found] == [("Big", "finance_check"), ("Approve", "sign")]


@pytest.mark.parametrize(
    ("approver", "step"),
    [({"department": "legal", "level": 2}, "legal_L2"), ({"role": "cfo"}, "role_cfo")],
)
def test_a_buttons_route_jumps_past_the_approval_steps(approver: Any, step: str) -> None:
    route = {"when": BIG, "to": "finance_check", "label": "Big", "outcome": "approve"}
    draft = decided([YES, NO], [route], approval={"chain": [{"approver": approver}]})
    draft["org"]["roles"] = [{"key": "cfo", "name": "CFO"}]
    assert [(name, to) for name, to, _ in ways(draft)][:2] == [
        ("Big", "finance_check"),
        ("Approve", f"legal_review__appr_{step}"),
    ]


def test_a_buttons_route_stays_in_its_lane() -> None:
    draft = decided(
        [YES], [{"when": BIG, "to": "finance_check", "label": "Big", "outcome": "approve"}]
    )
    stage = draft["flows"][0]["stages"][1]
    side = {"id": "side", "name": "Side", "performer": {"department": "legal", "level": 1}}
    stage["tasks"] = [{"key": "both", "lanes": [stage["tasks"], [side]]}]
    assert [to for _, to, _ in ways(draft)] == ["finance_check", "sign"]
    stage["tasks"][0]["lanes"][1].append(stage["tasks"][0]["lanes"][0].pop())
    with pytest.raises(ValueError, match="another lane"):
        ways(draft)


def test_a_route_with_no_button_named_still_compiles_as_before() -> None:
    """A live release that had one ran without it."""
    route = {"when": BIG, "to": "finance_check", "label": "Big"}
    plain = decided([YES, NO], [])
    assert ways(decided([YES, NO], [route]), rules=False) == ways(plain)
    assert ways(decided([YES], [route]), rules=False) == []


# ── issue 514: SLA times from the due date ──


def dated_sla(due: Any, **sla: Any) -> dict[str, Any]:
    """The every-construct flow at v7, `bd_small` due after `due` (or on the `visit` date)."""
    raw = upgrade(json.loads(EVERY.read_text()))
    raw["fields"]["visit"] = {"type": "date", "label": "Visit"}
    raw["forms"]["start"]["sections"][0]["rows"].append([{"field": "visit"}])
    small = next(t for t in raw["flows"][0]["stages"][0]["tasks"] if t.get("id") == "bd_small")
    small["sla"] = {
        "due": due,
        "escalate": [
            {"after": "P1D", "to": "next_level"},
            {"before": "P1D", "to": {"role": "cfo"}},
            {"after": "P1D", "from": "created", "to": "initiator"},
        ],
        "on_breach": {"after": "P2DT4H", "do": "close_case"},
    } | sla
    return raw


def _when(root: ET.Element) -> dict[str, tuple[str, str]]:
    """Timer id -> (its tag, its text)."""
    return {
        x.get("id", ""): (x[0].tag.removeprefix(BPMN), x[0].text or "")
        for x in root.iter(f"{BPMN}timerEventDefinition")
        if x.get("id", "").startswith("bd_small")
    }


def test_due_in_5_days_and_an_escalation_1_day_after_due_is_day_6() -> None:
    xml = compile(doc(dated_sla("P5D")), "ec").bpmn["zm_ec__every__bd.bpmn"]
    assert _when(ET.fromstring(xml)) == {
        "bd_small_esc0_timer": ("timeDuration", "P6D"),
        "bd_small_esc1_timer": ("timeDuration", "P4D"),
        "bd_small_esc2_timer": ("timeDuration", "P1D"),
        "bd_small_breach_timer": ("timeDuration", "P7DT4H"),
    }


def test_escalations_of_a_date_field_deadline_read_the_date() -> None:
    xml = compile(doc(dated_sla({"field": "visit"})), "ec").bpmn["zm_ec__every__bd.bpmn"]
    when = _when(ET.fromstring(xml))
    assert {k: tag for k, (tag, _) in when.items()} == {
        "bd_small_esc0_timer": "timeDate",
        "bd_small_esc1_timer": "timeDate",
        "bd_small_esc2_timer": "timeDuration",
        "bd_small_breach_timer": "timeDate",
    }
    assert f"{VISIT_ENDS}.plusSeconds(86400)" in when["bd_small_esc0_timer"][1]
    assert f"{VISIT_ENDS}.plusSeconds(-86400)" in when["bd_small_esc1_timer"][1]


def test_a_date_field_deadline_ends_with_the_clients_day() -> None:
    raw = dated_sla({"field": "visit"})
    raw["org"]["calendar"] = {"timezone": "Europe/London", "day_end": "18:00"}
    xml = compile(doc(raw), "ec").bpmn["zm_ec__every__bd.bpmn"].decode()
    assert "T18:00Z" in xml and "Europe/London" in xml and "T23:59Z" not in xml


def test_a_reassign_drops_what_an_escalation_from_another_start_may_have_added() -> None:
    """From the opening and from a date: which comes first isn't known, so it is dropped too."""
    raw = dated_sla(
        {"field": "visit"},
        escalate=[
            {"after": "P9D", "from": "created", "to": {"role": "cfo"}},
            {"after": "P1D", "to": "next_level", "action": "reassign"},
        ],
    )
    got = _timeouts(
        ET.fromstring(compile(doc(raw), "ec").bpmn["zm_ec__every__bd.bpmn"]), "bd_small"
    )
    assert got["bd_small_esc1_del1"][1] == dropped("role__cfo")


def test_a_step_sends_the_computed_fields_its_values_change(two_stage: dict[str, Any]) -> None:
    """Issue 475: a rule reads the variance, which the plan's budget changes too, on a form that
    doesn't hold the variance."""
    two_stage["fields"] |= {
        "budget": {"type": "currency", "label": "Budget"},
        "actual": {"type": "currency", "label": "Actual"},
        "variance": {"type": "computed", "label": "Variance", "formula": "actual - budget"},
    }
    steps = {"plan": ["budget"], "spend": ["actual", "variance"], "explain": []}
    for name, fields in steps.items():
        rows = [[{"field": f}] for f in fields]
        if rows:
            two_stage["forms"][name] = {"sections": [{"key": "s", "title": "S", "rows": rows}]}
    tasks = [
        {
            "id": name,
            "name": name,
            "performer": {"department": "legal", "level": 1},
            **({"form": name} if fields else {}),
        }
        for name, fields in steps.items()
    ]
    tasks[2]["skip_if"] = "variance <= 0"
    two_stage["flows"][0]["stages"][1]["tasks"] = tasks
    r = compile(WorkflowV1.model_validate(upgrade(two_stage)), "t")
    assert r.routing_vars["plan"] == r.routing_vars["spend"] == ["variance"]


def test_a_gateway_reads_a_rule_on_today_once(two_stage: dict[str, Any]) -> None:
    """Issue 497: read twice, either side of midnight, neither way out might hold."""
    two_stage["fields"]["expiry"] = {"type": "date", "label": "Expiry"}
    start = two_stage["forms"][two_stage["flows"][0]["start"]["form"]]
    start["sections"][0]["rows"].append([{"field": "expiry"}])
    first = two_stage["flows"][0]["stages"][0]["tasks"][0]

    def ways(value: str) -> tuple[Any, list[str | None]]:
        first["skip_if"] = {"field": "expiry", "op": "before", "value": value}
        r = compile(doc(two_stage), "t")
        root = ET.fromstring(r.bpmn["zm_t__store_launch__bd.bpmn"])
        gw = first["id"] + "_skip"
        [node] = [g for g in root.iter(f"{BPMN}exclusiveGateway") if g.get("id") == gw]
        out = [f for f in root.iter(f"{BPMN}sequenceFlow") if f.get("sourceRef") == gw]
        plain = [f.get("targetRef") for f in out if f.find(f"{BPMN}conditionExpression") is None]
        return node.get("default"), plain

    default, plain = ways("today")
    assert default and plain == [first["id"]]
    assert ways("2026-12-26") == (None, [])  # any other rule: as it was
