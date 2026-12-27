"""Issue 504: a step may be kept from whoever did an earlier one."""

from typing import Any

import pytest

from .test_milestones import DRAFT
from .test_step_triggers import draft, errors, of, stage, step

CHECK = stage("a", step("check"), step("other"))
INITIATOR = {"initiator": True}
IN_ORDER = stage("a", [step("check"), step("later")])
ANY = {"any": ["a", "o"]}
OPEN = "'verdict' opens, and one person could do both"


def verdict(*names: str, **more: Any) -> dict[str, Any]:
    return step("verdict", not_done_by=list(names), **more)


@pytest.mark.parametrize(
    "stages",
    [
        [stage("a", [step("check"), verdict("check")])],
        [CHECK, stage("b", verdict("check", "other"), after=["a"])],
        [CHECK, stage("b", step("b1"), after=["a"]), stage("c", verdict("check"), after=["b"])],
        # a stage after part of another: what comes before that part is over
        [IN_ORDER, stage("b", verdict("check"), after=[of("a", "later")])],
        # its own trigger, on a step of another stage or of another lane
        [CHECK, stage("b", step("verdict", of("a", "check"), not_done_by=["check"]))],
        [stage("a", step("check"), step("verdict", of("a", "check"), not_done_by=["check"]))],
        # one that opens on demand has no fixed place
        [CHECK, stage("b", [step("b1")], after=["a"], cleanup=[verdict("b1", "check")])],
    ],
)
def test_a_step_is_kept_apart_from_earlier_ones(stages: list[Any]) -> None:
    assert errors(*stages) == []


@pytest.mark.parametrize(
    ("stages", "said"),
    [
        ([stage("a", [step("check"), verdict("verdict")])], "kept apart from itself"),
        ([stage("a", [step("check"), verdict("nope")])], "'nope' is not a step of this flow"),
        ([stage("a", [verdict("check"), step("check")])], OPEN),
        ([stage("a", step("check"), verdict("check"))], OPEN),  # beside
        ([CHECK, stage("b", verdict("check"))], OPEN),
        # Greptile on #647: the stage starts after a part of the other, or after either of two
        ([IN_ORDER, stage("b", verdict("later"), after=[of("a", "check")])], OPEN),
        ([CHECK, stage("o", step("o1")), stage("b", verdict("check"), after=[ANY])], OPEN),
        ([stage("a", [step("check", holds_stage=False), verdict("check")])], OPEN),
        (
            [stage("a", [step("check", performer=INITIATOR),
                         verdict("check", performer=INITIATOR)])],
            "always go to the same person",
        ),
    ],
)  # fmt: skip
def test_what_a_step_cant_be_kept_apart_from(stages: list[Any], said: str) -> None:
    [error] = errors(*stages)
    assert said in error and ".not_done_by[0]" in error


def test_a_step_of_a_shared_sub_flow_counts_for_the_flow_not_the_other_way() -> None:
    from zm_schema import validate

    doc = draft({"key": "use", "use": "checks"}, stage("b", verdict("check"), after=["use"]))
    doc["subflows"] = {"checks": {"name": "Checks", "stages": [stage("sub", step("check"))]}}
    assert validate(doc) == []
    doc["subflows"]["checks"]["stages"][0]["tasks"][0]["not_done_by"] = ["verdict"]
    assert any("'verdict' is not a step of this flow" in e.message for e in validate(doc))


def test_a_broadcasts_step_may_name_any_step() -> None:
    from zm_schema import validate

    doc = draft(CHECK)
    sent = {"key": "again", "label": "Again", "stages": ["a"], "step": verdict("check")}
    doc["flows"][0]["broadcasts"] = [sent]
    assert [e.message for e in validate(doc)] == []
    assert DRAFT["flows"][0].get("broadcasts") is None
