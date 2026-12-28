"""Issue 505: an approval step may have its own name and a small form."""

import copy
from typing import Any

import pytest

from zm_schema import WorkflowV1, submission_errors, validate
from zm_schema.approvals import forms_of, step_forms, step_name
from zm_schema.at_once import shared_fields
from zm_schema.correct import reached
from zm_schema.missing import missing_values
from zm_schema.semantics import filled_in

from .test_milestones import DRAFT
from .test_step_triggers import stage, step

LEGAL = {"department": "legal", "level": 1}
PROJ = {"department": "proj", "level": 1}


def link(who: Any = LEGAL, **more: Any) -> dict[str, Any]:
    return {"approver": who} | more


def approved(*chain: dict[str, Any], **more: Any) -> dict[str, Any]:
    return step("check", form="bd", approval={"chain": list(chain)}, **more)


def draft(*stages: Any) -> dict[str, Any]:
    doc = copy.deepcopy(DRAFT)
    doc["fields"]["boss"] = {"type": "user", "label": "Boss", "required": True}
    doc["forms"]["boss"] = {
        "sections": [{"key": "b", "title": "Boss", "rows": [[{"field": "boss"}]]}]
    }
    doc["flows"][0]["stages"] = list(stages)
    return doc


def errors(*stages: Any) -> list[str]:
    return [f"{e.path}: {e.message}" for e in validate(draft(*stages))]


BIG = {"field": "loi_no", "op": "is_set"}


@pytest.mark.parametrize(
    "stages",
    [
        [stage("a", approved(link(name="Publish", form="loi")))],
        # a later approver, a later step and a later stage read what an approver filled in
        [stage("a", approved(link(form="loi"), link(PROJ, when=BIG)))],
        [stage("a", approved(link(form="boss"), link({"from_field": "boss"})))],
        [stage("a", [approved(link(form="loi")), step("next", show=["loi_no"], skip_if=BIG)])],
        [stage("a", approved(link(form="loi"))),
         stage("b", step("next", show=["loi_no"]), after=["a"], run_if=BIG)],
    ],
)  # fmt: skip
def test_what_an_approver_fills_in_is_known_after(stages: list[Any]) -> None:
    assert errors(*stages) == []


EACH = [{"key": "each", "for_each": "sites", "steps": [approved(link(form="loi"))]}]


@pytest.mark.parametrize(
    ("made", "said"),
    [
        (approved(link(form="nope")), "unknown form 'nope'"),
        (approved(link(name="${x}")), "must not contain ${"),
        (approved(link(form="bd")), "is filled in by 'check', the step this approves"),
        (approved(link(form="loi", mode="all", of=2)), "several people decide this step"),
        # not to the step itself, nor to an approver before it
        (approved(link(form="loi"), show=["loi_no"]), "is not filled by an earlier step"),
        (approved(link(when=BIG), link(PROJ, form="loi")), "loi_no"),
    ],
)
def test_what_an_approvers_form_cant_be(made: dict[str, Any], said: str) -> None:
    [error] = errors(stage("a", made))
    assert said in error


def test_not_inside_a_for_each() -> None:
    doc = draft(stage("a", [step("pick", form="reg"), *EACH]))
    doc["fields"]["sites"] = {
        "type": "multi_select", "label": "Sites", "options": [{"id": "x", "label": "X"}]
    }  # fmt: skip
    doc["forms"]["reg"]["sections"][0]["rows"].append([{"field": "sites"}])
    [error] = validate(doc)
    assert error.path.endswith("approval.chain[0].form") and "for-each" in error.message


@pytest.mark.parametrize("who", [LEGAL, LEGAL | {"region_from": "zone"}])
def test_an_approver_must_see_what_their_form_requires(who: dict[str, Any]) -> None:
    doc = draft(stage("a", approved(link(who, form="loi"))))
    doc["org"]["regions"] = [{"key": "west", "name": "West"}]
    options = [{"id": "west", "label": "West"}]
    zone = {"type": "select", "label": "Zone", "required": True, "options": options}
    doc["fields"]["zone"] = zone
    doc["forms"]["start"]["sections"][0]["rows"].append([{"field": "zone"}])
    doc["fields"]["loi_no"]["required"] = True
    doc["forms"]["loi"]["sections"][0]["visible_to"] = ["proj"]
    [error] = validate(doc)
    assert "legal L1 fills this form and can't see it" in error.message


def test_the_answer_may_be_missing_where_the_approval_may_be_skipped() -> None:
    """A rule after it is told of the way round: a step asked only sometimes, or one its deadline
    approves without anyone filling it in."""
    late = {"due": "P1D", "on_breach": {"after": "P1D", "do": "approve"}}
    when = {"field": "bd_note", "op": "is_set"}
    next_ = step("next", skip_if={"field": "loi_no", "op": "eq", "value": "1"})

    def found(**more: Any) -> list[str]:
        doc = draft(stage("a", [approved(link(form="loi", **more)), next_]))
        doc["fields"]["loi_no"]["required"] = True
        assert validate(doc) == []
        return [w.message for w in missing_values(WorkflowV1.model_validate(doc))]

    assert found() == []
    assert len(found(when=when)) == 1
    [said] = found(sla=late)
    assert "deadline" in said


def test_the_readers_of_a_steps_forms_see_its_approvers() -> None:
    task = approved(link(form="loi"), link(PROJ, form="reg"))
    assert forms_of(task) == ["bd", "loi", "reg"]
    assert step_forms(task) == [
        ("check", "bd"),
        ("check__appr_legal_L1", "loi"),
        ("check__appr_proj_L1", "reg"),
    ]
    doc = draft(stage("a", task, step("beside", form="loi")))
    wf = WorkflowV1.model_validate(doc)
    assert {"bd_note", "loi_no", "reg_no"} <= filled_in(wf, wf.flows[0])
    assert any("'loi_no'" in w.message for w in shared_fields(wf))  # both may be open at once
    assert reached(doc, doc["flows"][0], {"departments": ["proj"]}) == {"reg_no"}


def test_the_name_of_an_approval_step() -> None:
    doc = draft()
    assert step_name(doc, "Check", link()) == "Check: Legal L1 approval"
    assert step_name(doc, "Check", link(name="Publish the licence")) == "Publish the licence"
    two = link(name="Board", mode="at_least", of=3, k=2)
    assert step_name(doc, "Check", two) == "Board (2 of 3)"


def test_a_form_without_the_marker_is_read_as_before() -> None:
    schema = {
        "type": "object",
        "properties": {"x_outcome": {"type": "string", "x-zm-type": "outcome"}, "a": {}},
        "required": ["a"],
    }
    assert [e["path"] for e in submission_errors(schema, {"x_outcome": "reject"})] == ["/a"]
