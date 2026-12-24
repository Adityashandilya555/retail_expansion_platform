"""Issue 256: approvals by reporting manager, and region groups (opt-in)."""

import copy
import hashlib
import json
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

import pytest

from zm_compiler import compile
from zm_compiler.bpmn import ORIGIN_SET
from zm_schema import validate

from .conftest import GOLDEN, TEMPLATES, TWO_STAGE, doc, template, unmarked

NS = {"bpmn": "http://www.omg.org/spec/BPMN/20100524/MODEL"}
OP = "{http://operaton.org/schema/1.0/bpmn}"
REGIONS = [{"key": "west", "name": "West"}, {"key": "east", "name": "East"}]


def _tasks(xml: bytes) -> dict[str, ET.Element]:
    root = ET.fromstring(xml)
    return {t.get("id", ""): t for t in root.iter(f"{{{NS['bpmn']}}}userTask")}


def capex(*chain: dict[str, Any], **fields: Any) -> dict[str, Any]:
    """BD's task, approved by `chain`; the start form also holds `fields`."""
    data = copy.deepcopy(TWO_STAGE)
    data["schema_version"] = 8
    data["fields"] |= fields
    data["forms"]["start"]["sections"][0]["rows"] += [[{"field": k}] for k in fields]
    data["flows"][0]["stages"][0]["tasks"][0]["approval"] = {"chain": list(chain)}
    return data


def by_manager(**approver: Any) -> dict[str, Any]:
    return {"approver": {"manager_of": "initiator"} | approver}


# ── reporting manager ──


def test_manager_of_the_initiator_up_one_then_two() -> None:
    r = compile(doc(capex(by_manager(up=1), by_manager(up=2))), "t")
    found = _tasks(r.bpmn["zm_t__store_launch__bd.bpmn"])
    one, two = found["bd_task__appr_mgr_initiator_1"], found["bd_task__appr_mgr_initiator_2"]
    assert one.get(OP + "candidateUsers") == "${initiator_manager_1}"
    assert two.get(OP + "candidateUsers") == "${initiator_manager_2}"
    assert one.get(OP + "candidateGroups") is None
    assert one.get("name") == "BD task: approval by the manager of the initiator"
    assert two.get("name") == "BD task: approval by the manager's manager of the initiator"


def test_manager_of_a_user_field() -> None:
    data = capex(
        by_manager(manager_of="owner"), owner={"type": "user", "label": "Owner", "required": True}
    )
    r = compile(doc(data), "t")
    task = _tasks(r.bpmn["zm_t__store_launch__bd.bpmn"])["bd_task__appr_mgr_owner_1"]
    assert task.get(OP + "candidateUsers") == "${owner_manager_1}"
    assert task.get("name") == "BD task: approval by the manager of Owner"


def test_a_fallback_adds_the_manager_or_the_level_on_create() -> None:
    step = by_manager(fallback={"department": "bd", "level": 2})
    r = compile(doc(capex(step)), "t")
    xml = r.bpmn["zm_t__store_launch__bd.bpmn"]
    task = _tasks(xml)["bd_task__appr_mgr_initiator_1"]
    assert task.get(OP + "candidateUsers") is None and task.get(OP + "candidateGroups") is None
    listeners = [
        (x.get("event"), x.get("expression"))
        for x in task.iter(f"{OP}taskListener")
        if x.get("expression") != ORIGIN_SET  # #422's marker, on every task
    ]
    assert listeners == [
        (
            "create",
            "${initiator_manager_1 != '' ? task.addCandidateUser(initiator_manager_1)"
            " : task.addCandidateGroup('bd__L2')}",
        )
    ]


def test_manager_of_validation() -> None:
    bad = capex(
        by_manager(manager_of="site_name"),
        by_manager(fallback={"department": "bd", "level": 9}),
        by_manager() | {"mode": "all", "of": 2},
    )
    msgs = {e.path: e.message for e in validate(bad)}
    chain = "flows[0].stages[0].tasks[0].approval.chain"
    assert "one-person user field" in msgs[f"{chain}[0].approver.manager_of"]
    assert "no level 9" in msgs[f"{chain}[1].approver.fallback.level"]
    assert "only mode one" in msgs[f"{chain}[2].mode"]


def test_manager_of_a_field_filled_later_is_refused() -> None:
    data = capex(by_manager(manager_of="owner"))
    data["fields"]["owner"] = {"type": "user", "label": "Owner"}  # on no form before the step
    msgs = [e.message for e in validate(data)]
    assert any("'owner' is not filled by this or an earlier step" in m for m in msgs)


def test_escalate_to_holders_manager_leaves_no_timer() -> None:
    data = capex()
    task = data["flows"][0]["stages"][0]["tasks"][0]
    del task["approval"]
    task["sla"] = {
        "escalate": [
            {"after": "P2D", "from": "created", "to": "holders_manager"},
            {"after": "P3D", "from": "created", "to": "initiator"},
        ]
    }
    assert validate(data) == []
    xml = compile(doc(data), "t").bpmn["zm_t__store_launch__bd.bpmn"]
    found = _tasks(xml)["bd_task"]
    timeouts = [x.get("id") for x in found.iter(f"{OP}taskListener") if x.get("event") == "timeout"]
    assert timeouts == ["bd_task_esc0"]  # only the initiator's; the worker does the manager
    assert "addCandidateUser(initiator)" in xml.decode()
    task["sla"]["escalate"][0]["action"] = "reassign"
    msgs = {e.path: e.message for e in validate(data)}
    assert msgs["flows[0].stages[0].tasks[0].sla.escalate[0].action"] == (
        "holders_manager takes add or notify only"
    )


# ── regions, level 2 (opt-in) ──


def regional(options: list[str], regions: list[dict[str, str]] = REGIONS) -> dict[str, Any]:
    region = {
        "type": "select",
        "label": "Site region",
        "options": [{"id": o, "label": o.title()} for o in options],
        "required": True,
    }
    data = capex(
        {"approver": {"department": "legal", "level": 2, "region_from": "site_region"}},
        site_region=region,
    )
    data["org"]["regions"] = regions
    return data


def test_region_from_compiles_to_a_composite_candidate_group() -> None:
    r = compile(doc(regional(["west", "east"])), "t")
    task = _tasks(r.bpmn["zm_t__store_launch__bd.bpmn"])["bd_task__appr_legal_L2_r_site_region"]
    assert task.get(OP + "candidateGroups") == "legal__L2__r_${site_region}"
    assert "site_region" in r.routing_vars["start:store_launch"]  # it reaches the engine


def test_regions_make_one_group_per_level_and_region() -> None:
    r = compile(doc(regional(["west", "east"])), "t")
    ids = [g.id for g in r.groups]
    assert "legal__L2__r_west" in ids and "bd__L1__r_east" in ids
    assert ids[: len(ids) - 8] == ["bd__L1", "bd__L2", "legal__L1", "legal__L2"]
    no_regions = compile(doc(TWO_STAGE), "t")
    assert not any("__r_" in g.id for g in no_regions.groups)


def test_region_options_must_match_the_regions() -> None:
    at = "flows[0].stages[0].tasks[0].approval.chain[0].approver.region_from"
    msgs = [e.message for e in validate(regional(["west", "north"])) if e.path == at]
    assert msgs == [
        "'site_region' lacks the region option(s) east",
        "'site_region' has option(s) north that are not regions",
    ]


def test_region_from_without_regions_says_set_regions_first() -> None:
    msgs = {e.path: e.message for e in validate(regional(["west"], regions=[]))}
    at = "flows[0].stages[0].tasks[0].approval.chain[0].approver.region_from"
    assert msgs[at].startswith("Set regions first")


def test_duplicate_region_keys_are_refused() -> None:
    data = regional(["west"], regions=[{"key": "west", "name": "W"}, {"key": "west", "name": "X"}])
    assert "duplicate region key 'west'" in {e.message for e in validate(data)}


# ── the no-regions, no-manager guarantee ──


@pytest.mark.parametrize("key", sorted(p.parent.name for p in TEMPLATES.glob("*/workflow.json")))
def test_a_client_without_regions_or_managers_compiles_as_before(key: str) -> None:
    """Every template (no `org.regions`, no `manager_of`) gives the BPMN it gave before issue
    256, byte for byte: the hashes committed before it, never rewritten here."""
    before = json.loads((GOLDEN / "bpmn_hashes.json").read_text())
    for name, xml in compile(template(key), "golden").bpmn.items():
        assert hashlib.sha256(unmarked(xml)).hexdigest() == before[f"{key}/{name}"], name
    assert not any("__r_" in g.id for g in compile(template(key), "golden").groups)


def test_every_construct_compiles_as_before() -> None:
    before = json.loads((GOLDEN / "bpmn_hashes.json").read_text())
    every = Path(__file__).parent / "fixtures" / "every_construct.json"
    wf = doc(json.loads(every.read_text()))
    for name, xml in compile(wf, "golden").bpmn.items():
        assert hashlib.sha256(unmarked(xml)).hexdigest() == before[f"every_construct/{name}"], name


# ── regions, level 1: no engine feature (the default recipe) ──


def test_region_by_rule_table_to_a_designated_role_without_org_regions() -> None:
    """A Pune site with `site_region` = West goes to `legal_head_west` only: a rule table picks
    the role's group from the region, and no region group exists."""
    data = capex(
        {"approver": {"rule": "legal_by_region", "output": "approver"}},
        site_region={
            "type": "select",
            "label": "Site region",
            "options": [{"id": "west", "label": "West"}, {"id": "east", "label": "East"}],
        },
    )
    data["org"]["roles"] = [
        {"key": "legal_head_west", "name": "Legal head West", "department": "legal"},
        {"key": "legal_head_east", "name": "Legal head East", "department": "legal"},
    ]
    data["rules"] = {
        "legal_by_region": {
            "name": "Legal by region",
            "inputs": ["site_region"],
            "outputs": [{"key": "approver", "type": "group"}],
            "rows": [
                {
                    "when": [{"op": "eq", "value": "west"}],
                    "then": {"approver": "role__legal_head_west"},
                },
                {"when": [{"op": "any"}], "then": {"approver": "role__legal_head_east"}},
            ],
        }
    }
    stage = data["flows"][0]["stages"][0]
    stage["tasks"].insert(0, {"id": "pick_legal", "name": "Pick Legal", "rule": "legal_by_region"})
    assert validate(data) == []
    r = compile(doc(data), "t")
    (dmn,) = [x.decode() for name, x in r.bpmn.items() if name.endswith(".dmn")]
    assert "role__legal_head_west" in dmn and "role__legal_head_east" in dmn
    task = _tasks(r.bpmn["zm_t__store_launch__bd.bpmn"])[
        "bd_task__appr_rule_legal_by_region_approver"
    ]
    assert "legal_by_region__approver" in (task.get(OP + "candidateGroups") or "")
    assert not any("__r_" in g.id for g in r.groups)
