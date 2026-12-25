"""Issue 509: a role is an approval step, `{approver: {role: <key>}}`."""

import copy
import xml.etree.ElementTree as ET
from typing import Any

from zm_compiler import compile
from zm_schema import validate
from zm_schema.approvals import step_ids, step_name
from zm_schema.semantics import roles_used

from .conftest import TWO_STAGE, doc

NS = {"bpmn": "http://www.omg.org/spec/BPMN/20100524/MODEL"}
OP = "{http://operaton.org/schema/1.0/bpmn}"
CHAIN = "flows[0].stages[0].tasks[0].approval.chain"


def _tasks(xml: bytes) -> dict[str, ET.Element]:
    root = ET.fromstring(xml)
    return {t.get("id", ""): t for t in root.iter(f"{{{NS['bpmn']}}}userTask")}


def role_chain(*chain: dict[str, Any], sla: dict[str, Any] | None = None) -> dict[str, Any]:
    """BD's task approved by BD L2, then `chain`; the org has a Business admin role and the start
    form an amount."""
    data = copy.deepcopy(TWO_STAGE)
    data["schema_version"] = 6
    data["org"]["roles"] = [{"key": "business_admin", "name": "Business admin"}]
    data["fields"]["amount"] = {"type": "number", "label": "Amount"}
    data["forms"]["start"]["sections"][0]["rows"].append([{"field": "amount"}])
    approval: dict[str, Any] = {"chain": [{"approver": {"department": "bd", "level": 2}}, *chain]}
    if sla is not None:
        approval["sla"] = sla
    data["flows"][0]["stages"][0]["tasks"][0]["approval"] = approval
    return data


ABOVE_10_L = {"field": "amount", "op": "gt", "value": 1_000_000}
ADMIN = {"approver": {"role": "business_admin"}, "when": ABOVE_10_L}


def test_a_role_step_goes_to_the_roles_group_when_its_condition_holds() -> None:
    data = role_chain(ADMIN)
    assert validate(data) == []
    r = compile(doc(data), "t")
    xml = r.bpmn["zm_t__store_launch__bd.bpmn"]
    task = _tasks(xml)["bd_task__appr_role_business_admin"]
    assert task.get(OP + "candidateGroups") == "role__business_admin"
    assert task.get(OP + "candidateUsers") is None
    assert task.get("name") == "BD task: Business admin approval"
    # the `when` gateway skips it below 10 L, as any conditional step
    assert b'id="bd_task__appr_role_business_admin_when"' in xml
    assert "role__business_admin" in {g.id for g in r.groups}


def test_a_role_step_takes_a_mode_and_an_sla_without_next_level() -> None:
    sla = {
        "due": "P2D",
        "escalate": [
            {"after": "P3D", "to": "next_level"},
            {"after": "P4D", "to": {"department": "legal", "level": 2}, "action": "reassign"},
        ],
    }
    data = role_chain(ADMIN | {"mode": "at_least", "of": 3, "k": 2}, sla=sla)
    chain = data["flows"][0]["stages"][0]["tasks"][0]["approval"]["chain"]
    chain[0]["approver"]["level"] = 1  # BD L1's step escalates to BD L2
    assert validate(data) == []
    tasks = _tasks(compile(doc(data), "t").bpmn["zm_t__store_launch__bd.bpmn"])
    role = ET.tostring(tasks["bd_task__appr_role_business_admin"]).decode()
    assert ">3</" in role  # three role holders are asked, each a different person
    # a reassign takes the step from the role's group, as from a level's; no level above a role
    assert "deleteCandidateGroup('role__business_admin')" in role
    assert "addCandidateGroup('legal__L2')" in role
    assert "bd__L2" not in role
    assert "addCandidateGroup('bd__L2')" in ET.tostring(tasks["bd_task__appr_bd_L1"]).decode()


def test_an_unknown_role_is_refused() -> None:
    data = role_chain({"approver": {"role": "cfo"}})
    msgs = {e.path: e.message for e in validate(data)}
    assert msgs[f"{CHAIN}[1].approver.role"] == "role 'cfo' is not in org.roles"


def test_ids_names_and_uses_of_a_role_step() -> None:
    data = role_chain(ADMIN, {"approver": {"role": "business_admin"}})
    chain = data["flows"][0]["stages"][0]["tasks"][0]["approval"]["chain"]
    assert step_ids("bd_task", chain) == [
        "bd_task__appr_bd_L2",
        "bd_task__appr_role_business_admin",
        "bd_task__appr_role_business_admin_2",
    ]
    assert step_name(data, "Capex", chain[1]) == "Capex: Business admin approval"
    assert roles_used(doc(data)) == {"business_admin": ["approval of bd_task"]}


def own_deadlines() -> dict[str, Any]:
    """Issue 519: Business admin, then Legal L3, the top; each late step goes to its own target."""
    data = role_chain(
        {
            "approver": {"role": "business_admin"},
            "sla": {
                "due": "P1D",
                "escalate": [
                    {"after": "P1D", "to": {"department": "bd", "level": 2}, "action": "reassign"}
                ],
            },
        },
        {
            "approver": {"department": "legal", "level": 3},
            "sla": {
                "due": "P5D",
                "escalate": [
                    {"after": "P2D", "to": "next_level", "top_level_to": {"role": "cfo"}},
                ],
                "on_breach": {"after": "P9D", "do": "reject"},
            },
        },
        sla={"due": "P3D"},
    )
    data["schema_version"] = 9  # times count from the due date
    data["org"]["roles"].append({"key": "cfo", "name": "CFO"})
    legal = next(d for d in data["org"]["departments"] if d["key"] == "legal")
    legal["levels"] = [{"n": n, "name": f"L{n}"} for n in (1, 2, 3)]
    return data


def test_each_approval_step_runs_its_own_deadline() -> None:
    data = own_deadlines()
    assert validate(data) == []
    xml = compile(doc(data), "t").bpmn["zm_t__store_launch__bd.bpmn"]
    steps = {k.removeprefix("bd_task__appr_"): v for k, v in _tasks(xml).items() if "appr" in k}
    due = {k: v.get(OP + "dueDate") for k, v in steps.items()}
    assert due == {"bd_L2": "P3D", "role_business_admin": "P1D", "legal_L3": "P5D"}
    said = {k: ET.tostring(v).decode() for k, v in steps.items()}
    assert "addCandidateGroup" not in said["bd_L2"]
    admin, top = said["role_business_admin"], said["legal_L3"]
    assert ">P2D<" in admin and "addCandidateGroup('bd__L2')" in admin
    assert "deleteCandidateGroup('role__business_admin')" in admin and "cfo" not in admin
    assert ">P7D<" in top and "addCandidateGroup('role__cfo')" in top and "L4" not in top
    assert xml.count(b"_breach_timer") == 1 and b'id="bd_task__appr_legal_L3_breach"' in xml


def test_a_steps_own_date_deadline_ends_with_the_clients_day() -> None:
    """Issues 515 and 519: its due date and its breach read the client's calendar."""
    data = own_deadlines()
    data["org"]["calendar"] = {"timezone": "Europe/London", "day_end": "18:00"}
    data["fields"]["by_day"] = {"type": "date", "label": "By", "required": True}
    rows = data["forms"][data["flows"][0]["start"]["form"]]["sections"][0]["rows"]
    rows.append([{"field": "by_day"}])
    chain = data["flows"][0]["stages"][0]["tasks"][0]["approval"]["chain"]
    chain[-1]["sla"]["due"] = {"field": "by_day"}
    assert validate(data) == []
    xml = compile(doc(data), "t").bpmn["zm_t__store_launch__bd.bpmn"]
    due = _tasks(xml)["bd_task__appr_legal_L3"].get(OP + "dueDate") or ""
    late = xml.decode().split('id="bd_task__appr_legal_L3_breach"')[1].split("boundaryEvent>")[0]
    for said in (due, late):
        assert "T18:00Z" in said and "Europe/London" in said, said
    assert f"plusSeconds({9 * 86400})" in late
