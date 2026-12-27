"""Issue 493: a rule may ask where a person is in the org: the initiator, whoever did a step, or the
person in a field."""

import copy
from typing import Any

import pytest
from pydantic import TypeAdapter

from zm_schema import WorkflowV1, validate
from zm_schema.conditions import evaluate
from zm_schema.missing import missing_values
from zm_schema.models import Condition
from zm_schema.rules import doers_read, person_inputs

from .test_milestones import DRAFT
from .test_step_triggers import stage, step

LEVELS = {"bd": [1, 2, 3], "legal": [1, 2]}
RULE: TypeAdapter[Any] = TypeAdapter(Condition)


def rule(who: Any, **is_: Any) -> dict[str, Any]:
    return {"person": who, "is": is_}


@pytest.mark.parametrize(
    ("cond", "holds"),
    [
        (rule("initiator", department="bd"), True),
        (rule("initiator", department="bd", level=2), True),
        (rule("initiator", department="bd", level=1), False),
        (rule("initiator", department="bd", level=1, or_above=True), True),
        (rule("initiator", level=3), False),
        (rule("initiator", department="legal"), False),
        (rule("initiator", role="cfo"), True),
        (rule("initiator", department="bd", region="west"), True),
        (rule("initiator", department="bd", region="north"), False),
        # one of their departments fits all of it: BD L2 and Legal L1 isn't "Legal L2"
        (rule({"field": "owner"}, department="legal", level=2), False),
        (rule({"field": "owner"}, department="legal", level=1), True),
        (rule({"did": "check"}, level=1), True),
        # nobody: the step was skipped
        (rule({"did": "skipped"}, level=1), False),
        (rule({"did": "skipped"}, level=1) | {"if_empty": "match"}, True),
        ({"not": rule({"did": "skipped"}, level=1)}, True),
        # someone with no place in the org is somebody
        (rule({"did": "gone"}, level=1) | {"if_empty": "match"}, False),
    ],
)
def test_what_a_rule_on_a_person_says(cond: dict[str, Any], holds: bool) -> None:
    values = {
        "initiator_groups": ",bd__L2,bd__L2__r_west,role__cfo,",
        "owner_groups": ["bd__L2", "legal__L1"],
        "zm_did__check": ",legal__L1,",
        "zm_did__skipped": None,
        "zm_did__gone": ",,",
    }
    assert evaluate(RULE.validate_python(cond), values, {}, LEVELS) is holds


def draft(*stages: Any) -> dict[str, Any]:
    doc = copy.deepcopy(DRAFT)
    doc["org"]["roles"] = [{"key": "cfo", "name": "CFO"}]
    doc["org"]["regions"] = [{"key": "west", "name": "West"}]
    doc["fields"]["owner"] = {"type": "user", "label": "Owner"}
    doc["fields"]["team"] = {"type": "user", "label": "Team", "multiple": True}
    rows = [[{"field": "owner"}], [{"field": "team"}]]
    doc["forms"]["who"] = {"sections": [{"key": "w", "title": "Who", "rows": rows}]}
    doc["flows"][0]["stages"] = list(stages)
    return doc


def errors(cond: Any, *before: Any) -> list[str]:
    tasks = [*(before or [step("check", form="who")]), step("next", skip_if=cond)]
    return [f"{e.path}: {e.message}" for e in validate(draft(stage("a", tasks)))]


@pytest.mark.parametrize(
    "cond",
    [
        rule("initiator", level=1),
        rule({"field": "owner"}, department="legal", level=1),
        rule({"did": "check"}, role="cfo"),
        {"not": rule({"did": "check"}, department="legal", region="west")},
    ],
)
def test_a_step_may_be_skipped_by_who_someone_is(cond: Any) -> None:
    assert errors(cond) == []


@pytest.mark.parametrize(
    ("cond", "said"),
    [
        (rule({"field": "nope"}, level=1), "unknown field 'nope'"),
        (rule({"field": "bd_note"}, level=1), "is not a user field"),
        (rule({"field": "team"}, level=1), "holds several people"),
        (rule({"did": "nope"}, level=1), "'nope' is not a step a person does"),
        (rule({"did": "next"}, level=1), "'next' is not done before this point"),
        (rule("initiator"), "say what the person must be"),
        (rule("initiator", department="nope"), "unknown department 'nope'"),
        (rule("initiator", department="legal", level=7), "department 'legal' has no level 7"),
        (rule("initiator", level=7), "no department has level 7"),
        (rule("initiator", department="legal", region="nope"), "unknown region 'nope'"),
        (rule("initiator", role="nope"), "role 'nope' is not in org.roles"),
        (rule("initiator", role="cfo", level=1), "use `all` for both"),
        (rule("initiator", department="legal", or_above=True), "or_above goes with a level"),
        (rule("initiator", level=1) | {"if_empty": "match"}, "a case always has an initiator"),
    ],
)
def test_what_a_rule_on_a_person_cant_ask(cond: Any, said: str) -> None:
    [error] = errors(cond)
    assert said in error


def test_not_of_a_step_done_once_per_item() -> None:
    doc = draft(
        stage("a", [
            step("pick", form="reg"),
            {"key": "each", "for_each": "sites", "steps": [step("visit")]},
            step("next", skip_if=rule({"did": "visit"}, level=1)),
        ])
    )  # fmt: skip
    doc["fields"]["sites"] = {
        "type": "multi_select", "label": "Sites", "options": [{"id": "x", "label": "X"}]
    }  # fmt: skip
    doc["forms"]["reg"]["sections"][0]["rows"].append([{"field": "sites"}])
    [error] = validate(doc)
    assert "'visit' is done once per item" in error.message


def test_not_where_nothing_waits_for_a_step() -> None:
    """A form's rules and a watch read fields only: neither knows who did what."""
    doc = draft(stage("a", step("check")))
    doc["fields"]["bd_note"]["visible_if"] = rule("initiator", level=1)
    doc["forms"]["reg"]["sections"][0]["rows"].append([{"field": "bd_note"}])
    assert any("a form rule reads only fields" in e.message for e in validate(doc))


def test_a_field_that_may_be_empty_is_warned_of_until_the_rule_says() -> None:
    cond = rule({"field": "owner"}, level=1)

    def warned(c: Any) -> list[str]:
        doc = draft(stage("a", [step("check", form="who"), step("next", skip_if=c)]))
        return [w.message for w in missing_values(WorkflowV1.model_validate(doc))]

    assert len(warned(cond)) == 1 and "'owner', which may be empty" in warned(cond)[0]
    assert warned(cond | {"if_empty": "no_match"}) == []


def test_whose_groups_the_engine_needs() -> None:
    cond = {"any": [rule({"field": "owner"}, level=1), rule({"did": "check"}, level=1)]}
    doc = draft(stage("a", [step("check", form="who"), step("next", skip_if=cond)]))
    assert doers_read(doc) == {"check"} and person_inputs(doc) == {"owner"}
    assert doers_read(DRAFT) == person_inputs(DRAFT) == set()
