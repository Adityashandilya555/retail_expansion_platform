"""Issue 507: a step may run beside the flow, without holding its stage."""

import copy
from typing import Any

import pytest

from zm_schema import migrate, validate
from zm_schema.missing import missing_values

from .test_step_triggers import draft, errors, of, stage, step

APPROVAL = {"chain": [{"approver": {"department": "legal", "level": 1}}], "allow_self": True}


def side(key: str = "photo", **more: Any) -> dict[str, Any]:
    return step(key, holds_stage=False) | more


def one(photo: dict[str, Any], *more: Any) -> list[str]:
    return errors(stage("a", [step("a1"), photo, step("a2")]), stage("b", step("b1"), after=["a"]))


@pytest.mark.parametrize("how", ["stay_open", "close", "move_to_case"])
def test_a_side_step_and_what_happens_to_it_when_its_stage_ends(how: str) -> None:
    approval = APPROVAL | {"allow_reject": False, "send_back_to": "photo"}
    outcomes = [{"id": "ok", "label": "OK"}, {"id": "none", "label": "None"}]
    more = {"approval": approval, "sla": {"due": "P2D"}, "outcomes": outcomes}
    assert one(side(at_stage_end=how, **more)) == []


@pytest.mark.parametrize(
    ("photo", "said"),
    [
        (step("photo", at_stage_end="close"), "only a step with `holds_stage: false` takes it"),
        (side(after=[of("a", "a1")]), "can't have a trigger of its own"),
        (side(approval=APPROVAL), "send it back instead of rejecting it"),
        (side(approval=APPROVAL | {"allow_reject": False, "send_back_to": "a1"}), "itself only"),
        (side(outcomes=[{"id": "x", "label": "X", "to": "@reject"}]), "take `to` off its buttons"),
        (side(outcomes=[{"id": "x", "label": "X", "to": "a1"}]), "take `to` off its buttons"),
        (
            side(sla={"due": "P1D", "on_breach": {"after": "P1D", "do": "close_case"}}),
            "choose another action for its deadline",
        ),
    ],
)
def test_what_a_side_step_cannot_do(photo: dict[str, Any], said: str) -> None:
    assert any(said in e for e in one(photo)), one(photo)


def test_nothing_waits_for_a_side_step_or_goes_to_it() -> None:
    a = stage("a", [step("a1"), side()])
    [said] = errors(a, stage("b", step("b1"), after=[of("a", "photo")]))
    assert "doesn't hold its stage, so nothing can wait for it" in said
    [said] = errors(a, stage("b", step("b1", of("a", "photo")), after=["a"]))
    assert "doesn't hold its stage, so nothing can wait for it" in said
    back = [{"id": "ok", "label": "OK"}, {"id": "no", "label": "No", "to": "photo"}]
    said_all = errors(stage("a", [side(), step("a1", outcomes=back)]))
    assert any("the case can't be sent to it" in e for e in said_all)


def test_a_side_step_is_in_a_stage_of_the_flow() -> None:
    each = {"key": "each", "for_each": "shops", "steps": [side()]}
    d = draft(stage("a", [step("a1"), each]))
    options = [{"id": "x", "label": "X"}]
    d["fields"]["shops"] = {"type": "multi_select", "label": "Shops", "options": options}
    assert any("in a for-each always holds" in e for e in said_of(d))
    d = draft(stage("a", step("a1"), cleanup=[side()]))
    assert any("a cleanup step always holds" in e for e in said_of(d))
    d = draft(stage("a", step("a1")), {"key": "u", "use": "sub", "after": ["a"]})
    d["subflows"] = {"sub": {"name": "Sub", "stages": [stage("s", [step("s1"), side()])]}}
    assert any("a step of a sub-flow always holds" in e for e in said_of(d))
    d = draft(stage("a", step("a1")))
    d["flows"][0]["broadcasts"] = [{"key": "k", "label": "K", "stages": ["a"], "step": side()}]
    assert any("a broadcast step always holds" in e for e in said_of(d))


def said_of(doc: dict[str, Any]) -> list[str]:
    return [e.message for e in validate(doc)]


def with_shots(*stages: Any) -> dict[str, Any]:
    d = draft(*stages)
    d["fields"]["shots"] = {"type": "number", "label": "Shots", "required": True}
    rows = [[{"field": "shots"}]]
    d["forms"]["photo"] = {"sections": [{"key": "s", "title": "S", "rows": rows}]}
    return d


def test_what_only_a_side_step_fills_is_never_sure_to_be_there() -> None:
    a = stage("a", [step("a1"), side(form="photo"), step("a2")])
    many = {"field": "shots", "op": "gt", "value": 2}
    said = said_of(with_shots(a, stage("b", step("b1"), after=["a"], run_if=many)))
    why = "'shots' may be empty here: step 'photo', which fills it, doesn't hold its stage"
    assert said == [why]
    shows = stage("b", step("b1", show=["shots"]), after=["a"])
    [said_show] = said_of(with_shots(a, shows))
    assert "list it in `show_unfilled` too" in said_show
    late = stage("b", step("b1", show=["shots"], show_unfilled=["shots"]), after=["a"])
    assert said_of(with_shots(a, late)) == []


def test_a_watch_cannot_see_what_a_side_step_fills() -> None:
    many = {"field": "shots", "op": "gt", "value": 2}
    told = [{"to": "initiator", "channel": "in_app"}]
    watch = [{"key": "w", "when": many, "then": {"notify": told}}]
    doc = with_shots(stage("a", [step("a1"), side(form="photo"), step("a2")], watch=watch))
    [said] = said_of(doc)
    assert "a watch can't see 'shots': step 'photo'" in said
    # it sees what an ordinary step fills, whatever a side step fills after it
    doc["flows"][0]["stages"][0]["tasks"][0]["form"] = "photo"
    assert said_of(doc) == []


def test_a_side_step_of_another_flow_leaves_a_watch_alone() -> None:
    many = {"field": "shots", "op": "gt", "value": 2}
    told = [{"to": "initiator", "channel": "in_app"}]
    watch = [{"key": "w", "when": many, "then": {"notify": told}}]
    doc = with_shots(stage("a", step("a1", form="photo"), watch=watch))
    other = copy.deepcopy(doc["flows"][0]) | {"key": "other", "name": "Other"}
    other["stages"] = [stage("z", [step("z1"), side("z2", form="photo")])]
    doc["flows"].append(other)
    assert said_of(doc) == []


def test_a_field_filled_before_is_still_there_after_a_side_step() -> None:
    many = {"field": "shots", "op": "gt", "value": 2}
    again = side("again", form="photo")
    a = stage("a", [step("photo", form="photo"), again, step("a2", skip_if=many)])
    doc = with_shots(a)
    assert said_of(doc) == []
    assert missing_values(migrate(doc)) == []
