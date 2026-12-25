"""The guided setup session (issue 229): its parts, and the questions it names from the draft."""

import copy
import json
from pathlib import Path
from typing import Any, get_args

import pytest

from zm_schema import coverage, validate
from zm_schema.models import BriefPart
from zm_schema.session import OLDER, PARTS, QUESTIONS, object_unsettled, session

TEMPLATES = Path(__file__).resolve().parents[2] / "templates"


def template(key: str) -> dict[str, Any]:
    return json.loads((TEMPLATES / key / "workflow.json").read_text())


def item(i: str, part: str, state: str = "answered") -> dict[str, Any]:
    return {"id": i, "part": part, "ask": f"{i}?", "state": state, "answer": "yes"}


def task(i: str, name: str, **more: Any) -> dict[str, Any]:
    return {"id": i, "name": name, "performer": {"department": "admin", "level": 1}, **more}


def stage(key: str, after: list[Any], *tasks: dict[str, Any], **more: Any) -> dict[str, Any]:
    return {"key": key, "name": key.title(), "department": "admin", "after": after,
            "tasks": list(tasks), **more}  # fmt: skip


def four_and_five(**a1: Any) -> dict[str, Any]:
    """Legal has A1 to A4 at once, Projects five one-step stages, each with its own trigger."""
    lanes = [[task("a1", "A1", **a1)], *([task(f"a{n}", f"A{n}")] for n in (2, 3, 4))]
    doc = template("blank")
    doc["flows"][0]["stages"] = [
        stage("legal", [], {"key": "together", "lanes": lanes}),
        stage("b1", [{"stage": "legal", "step": "a1"}, {"stage": "legal", "step": "a2"}],
              task("b1", "B1")),
        stage("b2", [{"stage": "legal", "step": "a3"}], task("b2", "B2")),
        stage("b3", ["b1"], task("b3", "B3")),
        stage("b4", ["legal"], task("b4", "B4")),
        stage("b5", ["b2", "b3", "b4"], task("b5", "B5")),
    ]  # fmt: skip
    asked = [item(q.id, q.part) for q in QUESTIONS if q.part not in ("approvals", "roles")]
    doc["brief"] = {"items": [*asked, item("tasks_admin", "tasks")]}
    assert validate(doc) == []
    return doc


def asked(doc: dict[str, Any]) -> dict[str, Any]:
    found = session(doc)
    assert found.part == "tasks"
    return {q.id: q for q in found.ask}


def reviewed(on_reject: Any) -> dict[str, Any]:
    chain = [{"approver": {"department": "admin", "level": 1}}]
    return {"chain": chain, "allow_self": True, "on_reject": on_reject}


def test_the_4_and_5_example_asks_what_happens_to_b1_if_a1_is_skipped_or_rejected() -> None:
    found = asked(four_and_five(approval=reviewed("close_case")))
    assert list(found) == [f"step_{s}" for s in
                           ("a1", "a2", "a3", "a4", "b1", "b2", "b3", "b4", "b5")]  # fmt: skip
    b1 = found["step_b1"]
    assert "what happens to 'B1' if 'A1' or 'A2' is skipped or rejected?" in b1.ask
    assert "If 'B1' itself is rejected or can't be done" in b1.ask and "How long" in b1.ask
    assert "starts when 'A1' is approved and 'A2' is done" in b1.default
    by_hand = "once 'Legal' ends 'B1' doesn't start by itself: someone has to start it"
    assert f"If 'A1' is skipped, {by_hand}" in b1.default  # until `if_not_met` says otherwise
    assert "if it is rejected, the case closes and 'B1' never starts" in b1.default
    assert "'A2' is skipped" in b1.default and "nobody can reject it" in b1.default
    # a whole stage: its last steps, each lane's
    assert "if 'A1' or 'A2' or 'A3' or 'A4' is skipped or rejected?" in found["step_b4"].ask
    assert found["step_a1"].default.startswith("It starts with the case.")
    assert "Rejected, it closes the case." in found["step_a1"].default


@pytest.mark.parametrize(
    ("on_reject", "b1", "a1"),
    [
        (
            "end_stage",
            "once 'Legal' ends 'B1' doesn't start by itself: someone has to start it",
            "it ends its stage",
        ),
        ({"to": "a1"}, "it goes back to be redone and 'B1' waits", "it goes back to be redone"),
    ],
)
def test_the_default_is_what_the_draft_does_today(on_reject: Any, b1: str, a1: str) -> None:
    doc = four_and_five(approval=reviewed("close_case"))
    lanes = doc["flows"][0]["stages"][0]["tasks"][0]["lanes"]
    lanes[0][0]["approval"]["on_reject"] = on_reject
    found = asked(doc)
    assert f"if it is rejected, {b1}" in found["step_b1"].default
    assert a1 in found["step_a1"].default


def test_steps_of_one_stage_and_a_button_that_closes() -> None:
    doc = four_and_five()
    close = [{"id": "ok", "label": "OK"}, {"id": "no", "label": "Failed", "to": "@close"},
             {"id": "again", "label": "Again", "to": "c1"}]  # fmt: skip
    doc["flows"][0]["stages"].append(
        stage("c", ["b5"], task("c1", "C1"), task("c2", "C2", outcomes=close), task("c3", "C3"))
    )
    found = asked(doc)
    # a button back to it isn't what starts it
    assert "if 'B5' is skipped" in found["step_c1"].ask and "C2" not in found["step_c1"].ask
    assert "'Failed' closes the case and 'C3' never starts" in found["step_c3"].default
    assert "'Failed' closes the case." in found["step_c2"].default


def test_a_reject_of_the_whole_case_is_told_as_one() -> None:
    """Issue 552: an approval's `reject_case`, and an `@reject` button."""
    found = asked(four_and_five(approval=reviewed("reject_case")))
    assert "Rejected, it rejects the case." in found["step_a1"].default
    assert "if it is rejected, the case is rejected and 'B1' never starts" in (
        found["step_b1"].default
    )
    failed = [{"id": "ok", "label": "OK"}, {"id": "no", "label": "Failed", "to": "@reject"}]
    found = asked(one_stage(task("a", "A", outcomes=failed), task("b", "B")))
    assert "'Failed' rejects the case." in found["step_a"].default
    assert "can't fail" not in found["step_a"].default
    assert "'Failed' rejects the case and 'B' never starts" in found["step_b"].default


def test_a_route_to_an_ending_is_told() -> None:
    """Issue 495: as a button's; one to a step isn't a failure."""
    said = {"@reject": "rejects the case", "@close": "closes the case", "@end": "ends the stage"}
    for to, does in said.items():
        low = {"when": {"initiator_at_least": {"department": "admin", "level": 1}}, "to": to}
        low["label"] = "Low"
        found = asked(one_stage(task("a", "A", route=[low]), task("b", "B")))
        assert f"'Low' {does}." in found["step_a"].default
        assert f"'Low' {does}" in found["step_b"].default


def test_a_deadline_that_closes_the_case_is_told() -> None:
    late = {"due": "P2D", "on_breach": {"after": "P1D", "do": "close_case"}}
    dear = [{"id": "dear", "label": "Too dear", "to": "@close"}, {"id": "ok", "label": "OK"}]
    found = asked(one_stage(task("a", "A", sla=late, outcomes=dear), task("b", "B")))
    assert "'Too dear' closes the case. Missing its deadline closes the case." in (
        found["step_a"].default
    )
    assert "'Too dear' closes the case and 'B' never starts" in found["step_b"].default
    assert "missing its deadline closes the case and 'B' never starts" in found["step_b"].default
    assert "can't fail" not in found["step_a"].default
    assert "nobody can reject it" not in found["step_b"].default

    def slow(do: str) -> str:
        sla = {"due": "P2D", "on_breach": {"after": "P1D", "do": do}}
        chain = reviewed("end_stage") | {"sla": sla}
        return asked(one_stage(task("a", "A", approval=chain), task("b", "B")))["step_a"].default

    assert "An approval that comes too late closes the case." in slow("close_case")
    assert "Not approved in time, it counts as rejected." in slow("reject")
    assert "Not approved in time, it counts as approved." in slow("approve")


def test_a_button_that_ends_the_stage_or_goes_elsewhere_is_told() -> None:
    buttons = [{"id": "ok", "label": "OK"}, {"id": "stop", "label": "Stop", "to": "@end"},
               {"id": "skip", "label": "Straight on", "to": "c"}]  # fmt: skip
    steps = task("a", "A", outcomes=buttons), task("b", "B"), task("c", "C")
    found = asked(one_stage(*steps))
    assert "'Stop' ends the stage. 'Straight on' goes to 'C'." in found["step_a"].default
    assert "can't fail" not in found["step_a"].default
    b = found["step_b"].default
    assert "'Stop' ends the stage without 'B'; 'Straight on' goes to 'C'" in b
    assert "nobody can reject it" not in b
    assert "'Straight on'" not in found["step_c"].default.split("If 'A'")[-1]  # that starts it


def test_a_button_that_goes_the_normal_way_isnt_told_unless_it_passes_the_approval_by() -> None:
    on = [{"id": "ok", "label": "OK", "to": "b"}]
    end = [{"id": "ok", "label": "OK", "to": "@end"}]
    found = asked(one_stage(task("a", "A", outcomes=on), task("b", "B", outcomes=end)))
    for q in found.values():
        assert "It can't fail" in q.default and "'OK'" not in q.default
    found = asked(
        one_stage(task("a", "A", outcomes=on, approval=reviewed("end_stage")), task("b", "B"))
    )
    assert "'OK' goes to 'B' without the approval." in found["step_a"].default


def test_a_stage_that_waits_for_a_step_waits_longer_when_a_button_leaves_the_way() -> None:
    buttons = [{"id": "ok", "label": "OK"}, {"id": "stop", "label": "Stop", "to": "@end"}]
    doc = four_and_five()
    doc["flows"][0]["stages"] = [
        stage("legal", [], task("a", "A", outcomes=buttons), task("z", "Z")),
        stage("b1", [{"stage": "legal", "step": "a", "needs": "ended"}], task("b1", "B1")),
    ]
    assert validate(doc) == []
    assert "answered 'Stop', 'B1' waits until 'Legal' ends" in asked(doc)["step_b1"].default


def test_a_stage_that_waits_for_one_button_says_which() -> None:
    buttons = [{"id": "signed", "label": "Signed"}, {"id": "later", "label": "Later"}]
    doc = four_and_five(outcomes=buttons)
    doc["flows"][0]["stages"][1]["after"][0] |= {"outcome": "signed", "needs": "ended"}
    assert validate(doc) == []
    b1 = asked(doc)["step_b1"].default
    assert "It starts when 'A1' is answered 'Signed' and 'A2' is done." in b1
    assert "answered otherwise, 'B1' waits until 'Legal' ends" in b1


@pytest.mark.parametrize(
    ("if_not_met", "says"),
    [
        ("skip", "'B1' is skipped"),
        ("wait", "'B1' doesn't start by itself: someone has to start it"),
        ({"reason": "No title"}, 'the case is rejected ("No title")'),
    ],
)
def test_a_stage_says_what_a_failed_trigger_does(if_not_met: Any, says: str) -> None:
    """Issue 546: as its `if_not_met` has it, for a step skipped or answered otherwise."""
    buttons = [{"id": "signed", "label": "Signed"}, {"id": "later", "label": "Later"}]
    doc = four_and_five(outcomes=buttons)
    del doc["flows"][0]["stages"][2:]
    b1 = doc["flows"][0]["stages"][1]
    b1["after"][0]["outcome"] = "signed"
    b1["if_not_met"] = if_not_met
    assert validate(doc) == []
    said = asked(doc)["step_b1"].default
    says = f"once 'Legal' ends {says}"
    assert f"skipped, {says}" in said and f"answered otherwise, {says}" in said
    b1["if_not_met"] = "start"
    assert "skipped, 'B1' starts anyway once 'Legal' ends" in asked(doc)["step_b1"].default


def test_a_stage_that_needs_only_some_of_its_triggers_says_so() -> None:
    """Issue 547."""
    doc = four_and_five()
    del doc["flows"][0]["stages"][2:]
    b1 = doc["flows"][0]["stages"][1]
    steps = [{"stage": "legal", "step": f"a{n}"} for n in (1, 2, 3)]
    b1 |= {"after": [{"any": steps, "at_least": 2}], "if_not_met": "skip"}
    assert validate(doc) == []
    said = asked(doc)["step_b1"].default
    assert "starts when at least 2 of these hold: 'A1' is done, 'A2' is done, 'A3' is done" in said
    assert "the others can still start 'B1', and once too few are left 'B1' is skipped" in said
    b1["after"] = [{"any": steps[:2]}]
    assert "It starts when 'A1' is done or 'A2' is done" in asked(doc)["step_b1"].default


def test_a_step_and_a_choice_with_its_whole_stage_are_told_apart() -> None:
    """Issue 547: A1 is needed for sure; the whole of its stage is one of two."""
    doc = four_and_five()
    stages = doc["flows"][0]["stages"]
    del stages[3:]
    stages[1] |= {"after": [{"any": ["legal", "b2"]}, {"stage": "legal", "step": "a1"}]}
    stages[1]["if_not_met"] = "skip"
    assert validate(doc) == []
    said = asked(doc)["step_b1"].default
    assert "If 'A1' is skipped, once 'Legal' ends 'B1' is skipped" in said


def one_stage(*steps: dict[str, Any], **more: Any) -> dict[str, Any]:
    doc = four_and_five() | more
    doc["flows"][0]["stages"] = [stage("one", [], *steps)]
    assert validate(doc) == []
    return doc


def test_a_branch_or_the_other_starts_a_step_and_both_lanes_do() -> None:
    big = {"field": "title", "op": "eq", "value": "big"}
    p, a, b, c = (task(x, x.upper()) for x in "pabc")
    fork = {
        "key": "fork",
        "name": "Big?",
        "branches": [{"label": "Big", "when": big, "steps": [a]}],
        "otherwise": [b],
    }

    def starts(*steps: dict[str, Any]) -> str:
        return asked(one_stage(*steps))["step_c"].default.split(". ")[0]

    assert starts(p, fork, c) == "It starts when 'A' is done or 'B' is done"
    assert starts(p, fork | {"otherwise": []}, c) == "It starts when 'P' is done or 'A' is done"
    assert starts(fork | {"otherwise": []}, c) == (
        "It starts when 'A' is done or nothing before it is needed"
    )
    both = {"key": "both", "lanes": [[a], [b]]}
    assert starts(p, both, c) == "It starts when 'A' is done and 'B' is done"
    d = task("d", "D")
    assert starts(p, {"key": "both", "lanes": [[fork], [d]]}, c) == (
        "It starts when ('A' is done or 'B' is done) and 'D' is done"
    )
    each = fork | {
        "mode": "all",
        "branches": [*fork["branches"], {"label": "Late", "when": big, "steps": [d]}],
    }
    assert starts(p, each | {"otherwise": []}, c) == (
        "It starts when ('A' is done, if the case needs it) and ('D' is done, if the case needs it)"
    )


def test_a_step_nobody_does_is_asked_about_too() -> None:
    signed = {"key": "signed", "label": "Vendor signed", "case_code_from": "code"}
    wait = {"id": "w", "name": "Vendor signs", "wait": {
        "event": "signed", "timeout": "P2DT4H", "on_timeout": "close_case"}}  # fmt: skip
    call = {"id": "i", "name": "Tell the ERP", "integration": {
        "connector": "http_post", "connection": "erp", "inputs": {"name": {"field": "title"}},
        "on_error": {"to": "a"}}}  # fmt: skip
    opens = {"id": "s", "name": "Open the audit", "start_case": {
        "flow": "audit", "map": {"title": "title"}, "wait": True}}  # fmt: skip
    doc = four_and_five()
    audit = copy.deepcopy(doc["flows"][0]) | {"key": "audit", "name": "Audit"}
    audit["case_code"] = {"pattern": "A-{seq:4}"}
    audit["stages"] = [stage("check", [], task("z", "Z"))]
    doc["flows"][0]["stages"] = [stage("one", [], task("a", "A"), wait, call, opens)]
    doc["flows"].append(audit)
    doc["events"] = [signed]
    assert validate(doc) == []
    found = asked(doc)
    assert list(found) == ["step_a", "step_w", "step_i", "step_s", "step_z"]
    assert "How long may it wait for 'Vendor signed'" in found["step_w"].ask
    late = "f 'Vendor signed' hasn't come after 2 days and 4 hours, the case closes"
    assert "It starts when 'A' is done. If 'A' is skipped, 'Vendor signs' starts" in (
        found["step_w"].default
    )
    assert found["step_w"].default.endswith(f"I{late}.") and f"i{late}." in found["step_i"].default
    assert found["step_i"].default.endswith(
        "the other side refuses the data, the case goes to 'A'."
    )
    assert "waits until the Audit case ends" in found["step_s"].default


def test_every_question_has_an_id_an_answer_can_be_saved_under() -> None:
    long = "a" * 60
    doc = one_stage(task(f"{long}_one", "One"), task(f"{long}_two", "Two"))
    dept = doc["org"]["departments"][0]
    doc["org"]["departments"] += [dept | {"key": "legal-ops"}, dept | {"key": "legal_ops"}]
    first = asked(doc)
    assert len(first) == 2 and "tasks_legal_ops" in first
    doc["brief"]["items"] += [item(i, "tasks") for i in first]
    steps = asked(doc)
    assert len(steps) == 2
    doc["brief"]["items"] += [item(i, "tasks") for i in steps]
    assert validate(doc) == []  # each is a brief item's id
    assert session(doc).part == "approvals"


def test_a_step_with_an_answer_isnt_asked_again() -> None:
    doc = four_and_five()
    doc["brief"]["items"] += [item(f"step_{s}", "tasks") for s in ("a1", "a2", "a3", "a4", "b1")]
    assert list(asked(doc)) == ["step_b2", "step_b3", "step_b4", "step_b5"]


def test_steps_are_asked_about_only_once_each_department_is() -> None:
    doc = four_and_five()
    doc["brief"]["items"] = [i for i in doc["brief"]["items"] if i["id"] != "tasks_admin"]
    assert list(asked(doc)) == ["tasks_admin"]


def test_a_question_asked_already_keeps_its_words() -> None:
    doc = template("blank")
    doc["brief"]["items"][0] |= {"state": "open", "ask": "What do you open: a shop?"}
    assert session(doc).ask[0].ask == "What do you open: a shop?"
    assert session(doc).part == "central_object"


def test_an_older_brief_counts_its_own_items_and_gates_nothing() -> None:
    for key in ("qsr", "matrix-retail"):
        doc = template(key)
        found = session(doc)
        assert not found.guided and object_unsettled(doc) == []
        assert found.part == "associated_objects"  # its case, starters and stages are said
        assert found.settled["central_object"] and found.settled["tasks"]
    empty = template("qsr") | {"brief": {"items": []}}
    assert session(empty).part == "central_object" and object_unsettled(empty) == []


def test_the_blank_template_is_unsettled_and_still_publishes() -> None:
    doc = template("blank")
    assert len(object_unsettled(doc)) == 3
    assert not [g for g in coverage(doc) if g.severity == "error"]


def test_later_stops_nothing_but_a_compulsory_answer_cant_be_later() -> None:
    doc = template("blank")
    doc["brief"]["items"] = [
        *(item(q.id, q.part) for q in QUESTIONS if q.part == "central_object"),
        item("associated_objects", "associated_objects", "later"),
    ]
    assert session(doc).part == "organisation"
    assert not [g for g in coverage(doc) if g.severity == "error"]
    doc["brief"]["items"][0]["state"] = "later"
    assert object_unsettled(doc) == ["central_name"]


@pytest.mark.parametrize(
    "broken",
    [
        {"brief": None},
        {"brief": {"items": [None, {"id": 3}, {"id": "x", "part": []}]}},
        {"org": []},
        {"flows": [{"key": "a"}]},
    ],
)
def test_a_draft_that_isnt_valid_yet_still_has_a_session(broken: dict[str, Any]) -> None:
    doc = copy.deepcopy(four_and_five()) | broken
    assert session(doc).as_dict()["parts"][0]["part"] == "central_object"


def test_every_part_of_the_schema_belongs_to_one_of_the_session() -> None:
    assert set(PARTS) | set(OLDER) == set(get_args(BriefPart))
    assert set(OLDER.values()) <= set(PARTS) and not set(PARTS) & set(OLDER)
    assert list(get_args(BriefPart))[: len(PARTS)] == list(PARTS)
    ids = [q.id for q in QUESTIONS]
    assert len(set(ids)) == len(ids) and all(q.ask and q.default for q in QUESTIONS)


def test_an_approval_with_a_deadline_of_its_own_is_named() -> None:
    """Issue 519."""
    late = {"due": "P2D", "on_breach": {"after": "P1D", "do": "approve"}}
    chain = reviewed("end_stage")
    chain["chain"] = [{**chain["chain"][0], "sla": late}]
    said = asked(one_stage(task("a", "A", approval=chain)))["step_a"].default
    assert "Not approved in time by approval 1, it counts as approved." in said
