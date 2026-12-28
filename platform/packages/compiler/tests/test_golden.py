"""Golden files: set ZM_UPDATE_GOLDEN=1 to rewrite them after an intended change."""

import copy
import json
import os
from pathlib import Path
from typing import Any

import pytest

from zm_compiler import compile
from zm_schema import validate

from .conftest import GOLDEN, PLATFORM, TWO_STAGE, doc, template, unmarked

FORM_FIXTURES = PLATFORM / "packages" / "schema" / "tests" / "fixtures"

UPDATE = os.environ.get("ZM_UPDATE_GOLDEN") == "1"


def check(path: Path, content: bytes) -> None:
    if UPDATE:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    assert path.exists(), f"missing golden file {path.name}: run with ZM_UPDATE_GOLDEN=1"
    assert path.read_bytes() == content, f"{path.name} differs: review, then ZM_UPDATE_GOLDEN=1"


def test_approval_chain() -> None:
    """QSR's Legal stage: a task by Legal L1+, then Legal L2 -> L3 approvals with send-back."""
    r = compile(template("qsr"), "qsr")
    xml = r.bpmn["zm_qsr__store_launch__statutory.bpmn"]
    check(GOLDEN / "approval_chain.bpmn", xml)
    text = xml.decode()
    assert text.index('id="qsr_licences__appr_legal_L2"') < text.index(
        'id="qsr_licences__appr_legal_L3"'
    )
    assert 'targetRef="qsr_licences" name="Send back"' in text


def qsr_with_send_back_choices() -> dict[str, Any]:
    """QSR's Legal stage with a due-diligence step before the licences, and the licences'
    approvers able to send back to either, with reject reasons (#52)."""
    from .conftest import TEMPLATES

    wf = json.loads((TEMPLATES / "qsr" / "workflow.json").read_text())
    stage = next(s for f in wf["flows"] for s in f["stages"] if s["key"] == "statutory")
    licences = stage["tasks"][0]
    stage["tasks"].insert(
        0,
        {"id": "qsr_dd", "name": "Due diligence", "performer": {"department": "legal", "level": 1}},
    )
    licences["approval"]["send_back_to"] = ["qsr_licences", "qsr_dd"]
    licences["approval"]["reject_reasons"] = [
        {"id": "title", "label": "Title not clear"},
        {"id": "zoning", "label": "Zoning doesn't allow it"},
    ]
    return wf


def test_approval_chain_with_send_back_choices() -> None:
    """Several send-back targets: one outcome and one gateway flow each, `send_back__<task>`;
    no plain `send_back` (#52, S3-D6)."""
    r = compile(doc(qsr_with_send_back_choices()), "qsr")
    xml = r.bpmn["zm_qsr__store_launch__statutory.bpmn"]
    check(GOLDEN / "approval_chain_send_back_choices.bpmn", xml)
    text = xml.decode()
    assert 'targetRef="qsr_dd" name="Send back to Due diligence"' in text
    assert 'targetRef="qsr_licences" name="Send back to Statutory licences"' in text
    assert "== &#x27;send_back&#x27;" not in text and "== 'send_back'" not in text
    form = r.forms["qsr_licences__appr_legal_L2"]
    outcome = form.schema["properties"]["qsr_licences__appr_legal_L2_outcome"]
    assert [o["id"] for o in outcome["x-zm-options"]] == [
        "approve",
        "send_back__qsr_licences",
        "send_back__qsr_dd",
        "reject",
    ]


def test_case_status(two_stage: dict[str, Any]) -> None:
    r = compile(doc(two_stage), "t")
    xml = r.bpmn["zm_t__store_launch.bpmn"]
    check(GOLDEN / "case_status_main.bpmn", xml)
    text = xml.decode()
    assert "execution.setVariable(&#x27;case_status&#x27;, &#x27;open&#x27;)" in text or (
        "setVariable('case_status', 'open')" in text
    )
    assert "setVariable('case_status', 'completed')" in text
    assert "setVariable('case_status', 'closed:legal')" in text
    assert "setVariable('case_status', 'closed:bd')" in text


@pytest.mark.parametrize(
    "form_id", ["qsr_licences", "qsr_site_signoff", "qsr_licences__appr_legal_L3"]
)
def test_forms(form_id: str) -> None:
    r = compile(template("qsr"), "qsr")
    blob = json.dumps(r.forms[form_id].schema, indent=2, sort_keys=True) + "\n"
    check(GOLDEN / "forms" / f"{form_id}.json", blob.encode())


@pytest.mark.parametrize(
    ("key", "form_id"),
    [
        ("matrix-retail", "legal_dd_checklist"),
        ("matrix-retail", "fin_ca_entry"),
        ("matrix-retail", "design_allocate"),
        ("qsr", "qsr_licences"),
        ("qsr", "qsr_licences__appr_legal_L3"),
    ],
)
def test_shared_form_fixtures(key: str, form_id: str) -> None:
    """Schemas that @zm/forms (vitest) and zm_schema.submission_errors (pytest) both check (#28)."""
    r = compile(template(key), key)
    blob = json.dumps(r.forms[form_id].schema, indent=2, sort_keys=True) + "\n"
    check(FORM_FIXTURES / f"{form_id}.schema.json", blob.encode())


def test_form_rules_fixture() -> None:
    """Issue 221's rules as the compiler emits them, for the cases @zm/forms and the API share."""
    wf = json.loads((Path(__file__).parent / "fixtures" / "form_rules.json").read_text())
    r = compile(doc(wf), "t")
    blob = json.dumps(r.forms["start:store_launch"].schema, indent=2, sort_keys=True) + "\n"
    check(FORM_FIXTURES / "vendor_rules.schema.json", blob.encode())


def test_field_types_fixture() -> None:
    """S3-55's six types as the compiler emits them, for the cases @zm/forms and the API share."""
    wf = json.loads((Path(__file__).parent / "fixtures" / "field_types.json").read_text())
    r = compile(doc(wf), "t")
    blob = json.dumps(r.forms["start:store_launch"].schema, indent=2, sort_keys=True) + "\n"
    check(FORM_FIXTURES / "site_types.schema.json", blob.encode())


def accepted_answers() -> dict[str, Any]:
    """Issue 479: fields that take only certain answers, and a table whose rows are checked."""
    wf = json.loads((Path(__file__).parent / "fixtures" / "form_rules.json").read_text())
    waived = {"field": "loi", "op": "eq", "value": "waived"}

    def options(**labels: str) -> list[dict[str, str]]:
        return [{"id": k, "label": v} for k, v in labels.items()]

    wf["fields"] = {
        "kyc_complete": {"type": "yes_no", "label": "KYC complete", "required": True,
                         "validate": {"must_be": ["yes"], "message": "Finish the KYC first"}},
        "loi": {"type": "select", "label": "LOI", "required": True,
                "options": options(draft="Draft", signed="Signed", waived="Waived"),
                "validate": {"must_be": ["signed", "waived"]}},
        "readiness": {"type": "checklist", "label": "Readiness", "required_if": waived,
                      "options": options(power="Power", water="Water"),
                      "validate": {"must_be": ["yes"]}},
        "licences": {"type": "multi_select", "label": "Licences", "required_if": waived,
                     "options": options(fssai="FSSAI", trade="Trade", music="Music"),
                     "validate": {"must_be": ["fssai", "trade"]}},
        "budget": {"type": "line_items", "label": "Budget",
                   "validate": {"min_rows": 2, "columns": {
                       "label": {"min_length": 2}, "amount": {"min": 0, "max": 5000000}}}},
    }  # fmt: skip
    rows = [[{"field": k}] for k in wf["fields"]]
    wf["forms"]["start"]["sections"] = [{"key": "s", "title": "Ready", "rows": rows}]
    return wf


def test_accepted_answers_fixture() -> None:
    """Issue 479's checks as the compiler emits them, for the cases @zm/forms and the API share."""
    r = compile(doc(accepted_answers()), "t")
    blob = json.dumps(r.forms["start:store_launch"].schema, indent=2, sort_keys=True) + "\n"
    check(FORM_FIXTURES / "accepted_answers.schema.json", blob.encode())


def test_an_answer_named_twice_is_said_once() -> None:
    """Greptile on #611: a repeated `must_be` answer means the same as one."""
    wf = accepted_answers()
    for name, must in (("readiness", ["yes"]), ("licences", ["fssai", "trade"])):
        wf["fields"][name]["validate"]["must_be"] = must * 2
    fields = compile(doc(wf), "t").forms["start:store_launch"].schema["properties"]
    said = {k: fields[k]["x-zm-validate"]["message"] for k in ("readiness", "licences")}
    assert said == {
        "readiness": "Every item must be Yes",
        "licences": "Must include FSSAI, Trade",
    }


def test_drafts_without_stage_rules_compile_as_before() -> None:
    """#216: a draft with no `run_if` and no `on_reject` compiles byte-identically to the
    compiler before them: every template's and the every-construct fixture's BPMN, by hash."""
    import hashlib

    from .conftest import TEMPLATES

    every = Path(__file__).parent / "fixtures" / "every_construct.json"
    keys = sorted(p.parent.name for p in TEMPLATES.glob("*/workflow.json"))
    wfs = {k: template(k) for k in keys}
    wfs["every_construct"] = doc(json.loads(every.read_text()))
    hashes = {
        f"{k}/{name}": hashlib.sha256(unmarked(xml)).hexdigest()
        for k, wf in wfs.items()
        for name, xml in sorted(compile(wf, "golden").bpmn.items())
    }
    check(GOLDEN / "bpmn_hashes.json", (json.dumps(hashes, indent=2) + "\n").encode())


def test_working_day_sla_timers_are_dormant() -> None:
    """Issue 257: a `count: working` SLA's due, escalations and breach wait at P3650D until the
    worker sets their real due dates (an escalation's index is its seconds, the only thing the
    engine's job tells the worker); the ids (`<task>_esc<i>`, `<task>_breach`) don't change,
    and a calendar SLA compiles exactly as before."""
    fixture = Path(__file__).parent / "fixtures" / "every_construct.json"
    raw = json.loads(fixture.read_text())
    before = compile(doc(json.loads(fixture.read_text())), "ec").bpmn["zm_ec__every__bd.bpmn"]
    small = next(t for t in raw["flows"][0]["stages"][0]["tasks"] if t["id"] == "bd_small")
    small["sla"]["count"] = "working"
    xml = compile(doc(raw), "ec").bpmn["zm_ec__every__bd.bpmn"]
    check(GOLDEN / "working_day_sla.bpmn", xml)
    text = xml.decode()
    for timer in ("P1D", "P1DT12H", "P3D"):
        assert f">{timer}<" in before.decode() and f">{timer}<" not in text
    assert 'operaton:dueDate="P2D"' in before.decode()
    for timer in ("P3650DT0S", "P3650DT1S", "P3650D"):  # the escalations by index, the breach
        assert text.count(f"<bpmn:timeDuration>{timer}</bpmn:timeDuration>") == 1
    assert 'operaton:dueDate="P3650D"' in text
    for kept in ('id="bd_small_esc0"', 'id="bd_small_esc1"', 'id="bd_small_breach"'):
        assert kept in text


def test_only_what_working_days_decide_is_dormant() -> None:
    """Issue 518: each part by the days it counts, or that the due date it counts from does. One the
    engine times has its own duration, and an escalation keeps its index."""
    fixture = json.loads((Path(__file__).parent / "fixtures" / "every_construct.json").read_text())

    def compiled(**sla: Any) -> str:
        raw = copy.deepcopy(fixture)
        tasks = raw["flows"][0]["stages"][0]["tasks"]
        next(t for t in tasks if t["id"] == "bd_small")["sla"] = sla
        return compile(doc(raw), "ec").bpmn["zm_ec__every__bd.bpmn"].decode()

    def up(after: str, **more: str) -> dict[str, str]:
        return {"after": after, "from": "due", "to": "initiator", **more}

    late = {"after": "P9D", "from": "due", "do": "close_case"}
    text = compiled(due="P30D", escalate=[up("P1D"), up("P2D", count="working")], on_breach=late)
    assert 'operaton:dueDate="P30D"' in text
    for timer in ("P31D", "P3650DT1S", "P39D"):
        assert text.count(f"<bpmn:timeDuration>{timer}</bpmn:timeDuration>") == 1, timer
    assert "P3650DT0S" not in text

    text = compiled(
        due="P5D",
        count="working",
        escalate=[up("P1D", count="calendar"), up("P2D", count="calendar") | {"from": "created"}],
        on_breach=late | {"count": "calendar"},
    )
    assert 'operaton:dueDate="P3650D"' in text
    for timer in ("P3650DT0S", "P2D", "P3650D"):  # only one counts from the opening
        assert text.count(f"<bpmn:timeDuration>{timer}</bpmn:timeDuration>") == 1, timer


def test_a_reassign_takes_the_step_from_whoever_may_have_got_it_before() -> None:
    """Issue 518: five working days may come before or after six others, seven can't come before
    six."""
    fixture = json.loads((Path(__file__).parent / "fixtures" / "every_construct.json").read_text())
    tasks = fixture["flows"][0]["stages"][0]["tasks"]
    task = next(t for t in tasks if t["id"] == "bd_small")
    for days, dropped in (("P5D", True), ("P7D", False)):
        task["sla"] = {
            "due": "P30D",
            "escalate": [
                {"after": days, "from": "due", "to": "initiator", "count": "working"},
                {
                    "after": "P6D",
                    "from": "due",
                    "to": {"department": "bd", "level": 2},
                    "action": "reassign",
                },
            ],
        }
        text = compile(doc(fixture), "ec").bpmn["zm_ec__every__bd.bpmn"].decode()
        assert ("deleteCandidateUser(initiator)" in text) is dropped, days


def approver_form() -> dict[str, Any]:
    """Issue 505: BD's task approved by BD L2, who gives a date with it, then by Legal L2 above
    a cost the first approver may give."""
    wf = copy.deepcopy(TWO_STAGE)
    wf["schema_version"] = 9
    wf["fields"] |= {
        "rent": {"type": "number", "label": "Rent"},
        "board_date": {"type": "date", "label": "Board approval date", "required": True},
        "cost": {"type": "number", "label": "Agreed cost", "validate": {"min": 0}},
    }
    for key, names in (("bd", ["rent"]), ("board", ["board_date", "cost"])):
        rows = [[{"field": k}] for k in names]
        wf["forms"][key] = {"sections": [{"key": "s", "title": "Approval", "rows": rows}]}
    wf["flows"][0]["stages"][0]["tasks"][0] |= {
        "form": "bd",
        "approval": {"chain": [
            {"approver": {"department": "bd", "level": 2},
             "name": "Board sign-off", "form": "board"},
            {"approver": {"department": "legal", "level": 2},
             "when": {"field": "cost", "op": "gt", "value": 100}},
        ]},
    }  # fmt: skip
    return wf


BOARD = "bd_task__appr_bd_L2"


def test_approver_form_fixture() -> None:
    """Issue 505's form as the compiler emits it, for the cases @zm/forms and the API share."""
    blob = json.dumps(compile(doc(approver_form()), "t").forms[BOARD].schema, indent=2,
                      sort_keys=True) + "\n"  # fmt: skip
    check(FORM_FIXTURES / "approver_form.schema.json", blob.encode())


def test_an_approver_gives_the_case_what_they_fill_in() -> None:
    """Issue 505: under the step's own name; the engine gets what a rule reads, and whoever
    approves next sees it. A chain without either compiles as it did."""
    r = compile(doc(approver_form()), "t")
    xml = r.bpmn["zm_t__store_launch__bd.bpmn"].decode()
    assert f'id="{BOARD}" name="Board sign-off"' in xml
    assert r.routing_vars[BOARD] == ["cost", f"{BOARD}_outcome", f"{BOARD}_comment"]
    assert r.forms[BOARD].schema["x-zm-show"] == ["rent"]
    after = r.forms["bd_task__appr_legal_L2"].schema
    assert after["x-zm-show"] == ["rent", "board_date", "cost"]
    assert "x-zm-asked-for" not in after and "board_date" not in after["properties"]


def test_a_waiting_stage_gets_what_an_approver_filled_in() -> None:
    """Issue 505: a stage that waits for the approved step reads the approver's answer in its
    rules, so the step hands it to the case before the mark that opens the stage."""
    wf = approver_form()
    bd, legal = wf["flows"][0]["stages"]
    bd["tasks"].append({"id": "after", "name": "After", "performer": {"initiator": True}})
    legal["after"] = [{"stage": "bd", "step": "bd_task"}]
    legal["run_if"] = {"field": "cost", "op": "gt", "value": 5}
    assert validate(wf) == []
    xml = compile(doc(wf), "t").bpmn["zm_t__store_launch__bd.bpmn"].decode()
    mark = xml[xml.index('id="bd_task__ms"') :]
    mark = mark[: mark.index("</bpmn:intermediateThrowEvent>")]
    assert "'cost'" in mark and f"{BOARD}_outcome" not in mark


def test_a_limit_starts_with_the_case_and_stands_in_for_the_number() -> None:
    """Issue 494: the case's own value when it holds one, else the published; sent as it starts."""
    wf = copy.deepcopy(TWO_STAGE)
    wf["schema_version"] = 9
    wf["fields"]["rent"] = {"type": "number", "label": "Rent"}
    wf["forms"]["start"]["sections"][0]["rows"].append([{"field": "rent"}])
    wf["limits"] = {k: {"label": k, "value": 1000000} for k in ("cfo_above", "unread")}
    above = {"field": "rent", "op": "gt", "value": {"limit": "cfo_above"}}
    wf["flows"][0]["stages"][1]["run_if"] = above
    r = compile(doc(wf), "t")
    var = "zm_limit__cfo_above"
    rule = f"rent &gt; ({var} == null ? 1000000 : {var})"
    assert any(rule in xml.decode() for xml in r.bpmn.values())
    assert var in r.routing_vars["start:store_launch"]
    assert "zm_limit__unread" not in r.routing_vars["start:store_launch"]
