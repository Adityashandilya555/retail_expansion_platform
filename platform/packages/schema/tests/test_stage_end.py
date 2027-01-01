"""Issue 552: a step that ends its stage as rejected, and what becomes of the other teams."""

from typing import Any

import pytest

from zm_schema.coverage import coverage

from .test_session import asked, one_stage, reviewed, task
from .test_step_triggers import APPROVAL, draft, errors, stage, step

NO = {"id": "no", "label": "No", "to": "@reject_stage"}
YES = {"id": "yes", "label": "Yes"}
END = {"after": "P1D", "from": "due", "do": "end_stage"}


def gaps(doc: dict[str, Any]) -> list[Any]:
    return [g for g in coverage(doc) if g.rule == "stage_end_others"]


def test_a_button_and_a_route_may_reject_the_stage_from_a_lane() -> None:
    low = {"when": {"field": "site_name", "op": "is_empty"}, "to": "@reject_stage", "label": "Low"}
    assert errors(stage("a", step("a1", outcomes=[YES, NO]), step("a2"))) == []
    assert errors(stage("a", step("a1", route=[{**low, "others": "finish"}]), step("a2"))) == []


def test_ending_it_as_completed_from_a_lane_is_still_refused() -> None:
    [found] = errors(stage("a", step("a1", outcomes=[YES, {**NO, "to": "@end"}]), step("a2")))
    assert "can't end the stage as completed" in found and "`@reject_stage`" in found


def test_a_for_each_item_cant_reject_the_stage() -> None:
    each = {"key": "each", "for_each": "sites", "steps": [step("a1", outcomes=[YES, NO])]}
    doc_errors = errors({**stage("a", step("a0")), "tasks": [each]})
    assert any("inside a for-each a step can't end the stage" in e for e in doc_errors)


def test_a_watchs_step_cant_reject_the_stage() -> None:
    rule = {"field": "site_name", "op": "eq", "value": "x"}
    watch = {"key": "w", "when": rule, "then": {"add_step": step("w1", outcomes=[YES, NO])}}
    found = errors(stage("a", step("a1"), step("a2"), watch=[watch]))
    assert any("A watch's step can't end the stage" in e for e in found)


@pytest.mark.parametrize(
    "more",
    [
        {"outcomes": [YES, {**NO, "to": "@close", "others": "finish"}]},
        {"approval": {**APPROVAL, "on_reject": "reject_case", "others": "finish"}},
        {"sla": {"due": "P1D", "on_breach": {**END, "do": "close_case", "others": "stop"}}},
    ],
)
def test_others_goes_only_with_what_rejects_the_stage(more: dict[str, Any]) -> None:
    found = errors(stage("a", step("a1", **more), step("a2")))
    assert len(found) == 1 and "`others` goes only with what ends the stage" in found[0]


def test_a_waiting_stage_must_say_what_a_rejection_by_a_button_means() -> None:
    """As for an approval's reject: the stage may now fail, so what waits for it says what then."""
    a = stage("a", step("a1", outcomes=[YES, NO]), step("a2"))
    by_approval = stage("a", step("a1", approval=APPROVAL), step("a2"))
    b = stage("b", step("b1"), after=["a"])
    assert errors(a, b) == errors(by_approval, b)
    assert errors(a, {**b, "if_not_met": "skip"}) == []


def test_the_gap_names_the_teams_until_somebody_says() -> None:
    a = stage("a", step("a1", approval=APPROVAL), step("a2"), step("a3"))
    [gap] = gaps(draft(a))
    assert gap.severity == "warning" and gap.tool == "set_approval_chain"
    assert "'A1' can end its stage while" in gap.message
    assert "('A2', 'A3')" in gap.message
    assert gap.path.endswith("approval.others")
    for said in ("stop", "finish"):
        said_so = stage("a", step("a1", approval={**APPROVAL, "others": said}), step("a2"))
        assert gaps(draft(said_so)) == []


@pytest.mark.parametrize(
    ("more", "tool"),
    [
        ({"outcomes": [YES, NO]}, "set_outcomes"),
        ({"sla": {"due": "P1D", "on_breach": END}}, "set_sla"),
    ],
)
def test_the_gap_names_the_tool_of_each_way(more: dict[str, Any], tool: str) -> None:
    assert [g.tool for g in gaps(draft(stage("a", step("a1", **more), step("a2"))))] == [tool]


def test_a_watch_that_ends_the_stage_is_asked_about_too() -> None:
    rule = {"field": "site_name", "op": "eq", "value": "x"}
    watch = {"key": "w", "when": rule, "then": {"end_stage": True}}
    [gap] = gaps(draft(stage("a", step("a1"), step("a2"), watch=[watch])))
    assert gap.tool == "update_watch" and "'A1', 'A2'" in gap.message


def test_nothing_is_asked_where_nobody_works_beside() -> None:
    alone = stage("a", [step("a1", approval=APPROVAL), step("a2")])
    whole = stage("a", step("a1", approval={**APPROVAL, "on_reject": "reject_case"}), step("a2"))
    assert gaps(draft(alone)) == [] and gaps(draft(whole)) == []


WATCH = {
    "key": "w",
    "when": {"field": "site_name", "op": "eq", "value": "x"},
    "then": {"end_stage": True},
}


def test_a_watch_cancels_whatever_is_open_so_one_lane_is_asked_about_too() -> None:
    [gap] = gaps(draft(stage("a", [step("a1"), step("a2")], watch=[WATCH])))
    assert "'A1', 'A2'" in gap.message


def test_a_step_that_doesnt_hold_the_stage_goes_on_whatever_the_others_do() -> None:
    side = step("it", holds_stage=False, at_stage_end="stay_open")
    assert gaps(draft(stage("a", step("a1", approval=APPROVAL), side))) == []
    [gap] = gaps(draft(stage("a", step("a1", approval=APPROVAL), step("a2"), side)))
    assert "'A2'" in gap.message and "'IT'" not in gap.message


def test_a_broadcasts_team_is_named_too() -> None:
    sent = {"key": "b", "label": "Check it", "stages": ["a"], "step": step("again")}
    doc = draft(stage("a", step("a1", approval=APPROVAL)), stage("b", step("b1"), after=["a"]))
    assert gaps(doc) == []
    doc["flows"][0]["broadcasts"] = [sent]
    [gap] = gaps(doc)
    assert "'AGAIN'" in gap.message
    doc["flows"][0]["broadcasts"] = [{**sent, "stages": ["b"]}]
    assert gaps(doc) == []


def lanes(**a1: Any) -> dict[str, Any]:
    steps = [[task("a1", "A1", **a1)], [task("a2", "A2")], [task("a3", "A3")]]
    return one_stage({"key": "together", "lanes": steps})


def test_the_setup_asks_it_with_the_step_and_says_what_happens_today() -> None:
    a1 = asked(lanes(approval=reviewed("end_stage")))["step_a1"]
    assert "do the others stop at once, or finish their open steps first?" in a1.ask
    assert "('A2', 'A3')" in a1.ask
    assert "are cancelled" in a1.default
    said = asked(lanes(approval={**reviewed("end_stage"), "others": "finish"}))["step_a1"]
    assert "finish their open steps, and the stage then ends as rejected" in said.default
    # not for one that ends the whole case: that always stops everything
    whole = asked(lanes(approval=reviewed("reject_case")))["step_a1"]
    assert "stop at once" not in whole.ask
