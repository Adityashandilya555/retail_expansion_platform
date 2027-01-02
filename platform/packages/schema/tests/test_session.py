"""The guided setup session (issue 229): its parts, and the questions it names from the draft."""

import copy
import json
from pathlib import Path
from typing import Any, get_args

import pytest

from zm_schema import coverage, process, validate
from zm_schema.coverage import RULES
from zm_schema.models import BriefPart, RuleStep, WorkflowV1
from zm_schema.reach import _walk
from zm_schema.session import (
    ANSWERS,
    FIGURE,
    NONE_SAID,
    OLDER,
    PART_ROUND,
    PARTS,
    QUESTIONS,
    ROUNDS,
    TOLD,
    _Around,
    object_unsettled,
    round_of,
    session,
)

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
    """What would be asked of each step in words, whether the draft can decide it or not."""
    wf = WorkflowV1.model_validate(doc, context={"structural_only": True})
    found: dict[str, Any] = {}
    for flow in wf.flows:
        around = _Around(wf, flow)
        for st in around.stages.values():
            for step in _walk(st.tasks):
                if not isinstance(step, RuleStep):
                    found.setdefault(f"step_{step.id}", around._question(st, step))
    return found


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


def settle(doc: dict[str, Any], *ids: str, state: str = "answered") -> None:
    """These questions answered, or all that are asked now."""
    parts = {q.id: q.part for q in QUESTIONS}
    for i in ids or [q.id for q in session(doc).ask]:
        doc["brief"]["items"].append(item(i, parts.get(i, "tasks"), state))


def offices(*more: str, **changes: Any) -> dict[str, Any]:
    """Legal checks a title while Projects surveys; then Projects fits out. Nothing of the steps is
    agreed yet."""
    doc = template("blank")
    dept = doc["org"]["departments"][0]
    doc["org"]["departments"] += [
        dept | {"key": k, "name": k.title()} for k in ("legal", "projects", *more)
    ]
    doc["org"]["roles"] = [{"key": "cfo", "name": "CFO"}]

    def by(who: str, i: str, name: str, **own: Any) -> dict[str, Any]:
        return task(i, name, **own) | {"performer": {"department": who, "level": 1}}

    doc["flows"][0]["stages"] = [
        stage("legal", [], by("legal", "title", "Title check", **changes), department="legal"),
        stage("survey", [], by("projects", "survey", "Site survey"), department="projects"),
        stage("fit_out", ["survey"], by("projects", "fit", "Fit-out"), department="projects"),
    ]
    early = [q for q in QUESTIONS if round_of({"id": q.id}) in ("people", "way")]
    doc["brief"] = {"items": [item(q.id, q.part) for q in early]}
    assert validate(doc) == []
    return doc


def test_the_rounds_ask_people_then_the_way_then_steps_then_trouble_then_screens() -> None:
    doc = template("blank")
    doc["brief"]["items"] = []
    settle(doc, "central_name")
    seen = []
    while (found := session(doc)).part is not None:
        seen.append((found.part, [q.id for q in found.ask]))
        settle(doc)
    assert [p for p, _ in seen if p != "steps"] == ["people", "way", "exceptions", "screens"]
    asked_in = dict(seen)
    assert {"roles_named", "associated_objects", "org_starters"} <= set(asked_in["people"])
    assert asked_in["way"] == ["way_normal", "pages_home"]  # figures before any form
    assert [ids for p, ids in seen if p == "steps"] == [
        ["tasks_admin"], ["approvals_who", "approvals_when"]
    ]  # fmt: skip
    assert "roles_repair" in asked_in["exceptions"] and "pages_home" not in asked_in["screens"]


def test_a_flow_of_54_steps_in_6_departments_is_one_department_at_a_time() -> None:
    doc = offices("finance", "design", "stores")
    doc["flows"][0]["stages"] = [
        stage(key, [], *(
            task(f"{key}_{n}", f"{key.title()} {n}", performer={"department": key, "level": 1})
            for n in range(9)
        )) | {"department": key}
        for key in ("admin", "legal", "projects", "finance", "design", "stores")
    ]  # fmt: skip
    assert validate(doc) == []
    for key in ("admin", "legal", "projects", "finance", "design", "stores"):
        found = session(doc)
        [only] = found.ask
        assert only.id == f"tasks_{key}" and len(only.rows) == 9
        assert {r["who"].split()[0] for r in only.rows} == {key.title()}
        assert len(json.dumps(found.as_dict())) < 8000  # it was 31,000 characters
        settle(doc)  # one yes
    assert [q.id for q in session(doc).ask] == ["approvals_who", "approvals_when"]


def test_a_row_says_who_what_from_when_and_what_a_no_does() -> None:
    doc = offices()
    doc["flows"][0]["stages"][0]["tasks"][0] |= dict(
        form="title",
        sla={"due": "P3D"},
        approval={"chain": [
            {"approver": {"department": "legal", "level": 1}},
            {"approver": {"role": "cfo"}, "when": {"field": "rent", "op": "gt", "value": 1000000}},
        ], "on_reject": "end_stage"},
    )  # fmt: skip
    doc["fields"] |= {
        "rent": {"type": "number", "label": "Rent"},
        "deed": {"type": "document", "label": "Title deed", "document": {"accept": ["pdf"]}},
    }
    rows = [[{"field": "rent"}], [{"field": "deed"}]]
    doc["forms"]["title"] = {"sections": [{"key": "a", "title": "A", "rows": rows}]}
    assert validate(doc) == []
    settle(doc, "tasks_admin")
    [legal] = session(doc).ask
    assert legal.as_dict()["rows"] == [
        {
            "step": "Title check",
            "stage": "Legal",
            "waits_for": "the case's start",
            "who": f"Legal {doc['org']['departments'][1]['levels'][0]['name']}",
            "fills_in": ["Rent"],
            "uploads": ["Title deed"],
            "approval": "Legal L1, then CFO when 'Rent' is above 1000000",
            "time": "3 days",
            "a_no": "Rejected, it ends its stage and the case goes on.",
        }
    ]


def test_a_row_keeps_what_changes_its_meaning() -> None:
    """Review of #875: brackets, limits, who steps in, approvers' forms and their deadlines."""
    from zm_schema.step_table import rule, who

    doc = offices()
    doc["fields"] |= {k: {"type": "number", "label": k.upper()} for k in ("aa", "bb", "cc")}
    doc["fields"]["buyer"] = {"type": "user", "label": "Buyer"}
    a, b, c = ({"field": k, "op": "gt", "value": 1} for k in ("aa", "bb", "cc"))
    assert rule(doc, {"all": [{"any": [a, b]}, c]}) == (
        "('AA' is above 1 or 'BB' is above 1) and 'CC' is above 1"
    )
    assert rule(doc, {"any": [a, {"all": [b, c]}]}) == (
        "'AA' is above 1 or ('BB' is above 1 and 'CC' is above 1)"
    )
    doc["limits"] = {"cfo_above": {"label": "CFO approves above", "value": 1000000}}
    limited = {"field": "aa", "op": "gt", "value": {"limit": "cfo_above"}}
    assert rule(doc, limited) == "'AA' is above 'CFO approves above' (now 1000000)"
    assert who(doc, {"from_field": "buyer", "fallback": {"role": "cfo"}}) == (
        "whoever 'Buyer' names, or CFO when it is empty"
    )
    doc["forms"]["sign"] = {
        "sections": [{"key": "s", "title": "Sign", "rows": [[{"field": "cc"}]]}]
    }
    title = doc["flows"][0]["stages"][0]["tasks"][0]
    title["approval"] = {
        "chain": [{"approver": {"role": "cfo"}, "form": "sign"}],
        "sla": {"due": "P2D"},
        "on_reject": "end_stage",
    }
    assert validate(doc) == []
    settle(doc, "tasks_admin")
    [row] = session(doc).ask[0].rows
    assert row["approvers_fill_in"] == ["CFO: CC"] and row["time"] == "approval 1: 2 days"
    # who decides, whatever the step is called
    link = {"approver": {"department": "legal", "level": 1, "or_above": True}, "name": "Publish"}
    title["approval"]["chain"] = [link]
    [row] = session(doc).ask[0].rows
    assert row["approval"] == "Legal L1 or above (called 'Publish')"


def test_words_are_asked_for_only_where_the_draft_cant_decide() -> None:
    doc = offices()
    settle(doc, "tasks_admin", "tasks_legal")
    assert [q.id for q in session(doc).ask] == ["tasks_projects"]  # nothing can be skipped
    survey = doc["flows"][0]["stages"][1]["tasks"][0]
    survey["skip_if"] = {"initiator_at_least": {"department": "admin", "level": 1}}
    doc["flows"][0]["stages"][2]["after"] = [{"stage": "survey", "step": "survey"}]
    ask = {q.id: q for q in session(doc).ask}
    assert list(ask) == ["tasks_projects", "step_fit"]
    assert "what happens to 'Fit-out' if 'Site survey' is skipped" in ask["step_fit"].ask
    for says, row in (
        ("skip", "it is skipped"),
        ("start", "it starts anyway"),
        ("wait", "it waits until someone starts it"),
        ({"reason": "No survey"}, 'the case is rejected ("No survey")'),
    ):
        doc["flows"][0]["stages"][2]["if_not_met"] = says
        [table] = session(doc).ask
        assert table.id == "tasks_projects"  # said, so the table has it
        assert table.rows[1]["if_that_cant_be_met"] == row
        assert "if_that_cant_be_met" not in table.rows[0]


@pytest.mark.parametrize("on_reject", ["reject_case", "end_stage"])
def test_a_no_that_stops_another_departments_work_is_asked_about(on_reject: str) -> None:
    doc = offices(approval=reviewed(on_reject))
    settle(doc, "tasks_admin")
    found = {q.id: q for q in session(doc).ask}
    if on_reject == "end_stage":
        assert list(found) == ["tasks_legal"]
        return
    assert list(found) == ["tasks_legal", "step_title"]
    says = "ends the whole case, also while Projects still works on it"
    assert says in found["step_title"].ask
    title = doc["flows"][0]["stages"][0]["tasks"][0]
    title["performer"] = {"role": "cfo"}  # by position: its stage says whose work it is
    assert says in {q.id: q for q in session(doc).ask}["step_title"].ask
    # the only work beside it is a step a watch adds
    survey = doc["flows"][0]["stages"].pop(1)
    doc["flows"][0]["stages"][1]["after"] = ["legal"]
    settle(doc, "tasks_projects")
    doc["fields"]["rent"] = {"type": "number", "label": "Rent"}
    doc["flows"][0]["stages"][0]["watch"] = [
        {"key": "dear", "when": {"field": "rent", "op": "gt", "value": 5},
         "then": {"add_step": survey["tasks"][0]}}
    ]  # fmt: skip
    assert says in {q.id: q for q in session(doc).ask}["step_title"].ask


def test_a_figure_no_form_collects_is_said_before_the_forms_are_settled() -> None:
    doc = offices()
    rent = item(f"{FIGURE}rent", "pages") | {"answer": "total rent agreed", "refs": ["fields.rent"]}
    doc["brief"]["items"].append(rent)
    says = ("The figure 'total rent agreed' needs 'rent', which no form asks for",)
    found = session(doc)
    assert found.part == "steps" and found.figures == says
    assert [g.message for g in coverage(doc) if g.rule == "figure_source"][0].startswith(says[0])
    doc["fields"]["rent"] = {"type": "number", "label": "Rent"}
    assert session(doc).figures == says  # a detail nobody is asked for
    start = doc["forms"][doc["flows"][0]["start"]["form"]]
    start["sections"][0]["rows"].append([{"field": "rent"}])
    assert session(doc).figures == ()
    start["sections"][0]["rows"].pop()
    first = doc["flows"][0]["stages"][0]["tasks"][0]
    first["skip_if"] = {"field": "rent", "op": "gt", "value": 5}  # a rule reads it, no form asks
    assert session(doc).figures == says
    del first["skip_if"]
    rent["refs"] = []  # a count of cases
    assert session(doc).figures == ()


ABOUT_WHAT_IS_THERE = {
    "condition_matrix": "several rules somebody gave, better as one table",
    "case_told": "the next thing asked, once every round is settled",
}


def test_everything_that_can_be_missing_has_a_question() -> None:
    """Issue 742: with every question settled, five things were missing nobody was asked about."""
    ids = {q.id for q in QUESTIONS}
    assert set(ANSWERS.values()) <= ids and set(ANSWERS) <= set(RULES)
    for rule in (r for r, x in RULES.items() if x.phase in (4, 5, 6)):
        assert rule in ANSWERS or rule in ABOUT_WHAT_IS_THERE or rule == "page_name", rule


def test_a_client_that_took_every_default_misses_only_what_it_agreed_to_have_built() -> None:
    doc = offices()
    while session(doc).part is not None:
        settle(doc, state="default")
    rules = {g.rule for g in coverage(doc)} - {"case_told"}
    assert not rules & set(NONE_SAID)
    assert rules <= set(ANSWERS)
    # somebody was named, and it isn't built yet: that is missing
    for i in doc["brief"]["items"]:
        i["state"] = "answered"
    assert set(NONE_SAID) <= {g.rule for g in coverage(doc)}


def test_the_told_case_is_asked_again_only_when_a_case_moves_otherwise() -> None:
    doc = offices()

    def told() -> list[str]:
        return [g.message for g in coverage(doc) if g.rule == "case_told"]

    # before the rounds are over it isn't asked for, and Release waits all the same
    assert len(told()) == 1 and "aren't all settled" in told()[0]
    while session(doc).part is not None:
        settle(doc, state="default")
    assert "hasn't heard one case" in told()[0]
    yes = item(TOLD, "pages") | {"process": process.digest(doc)}
    doc["brief"]["items"].append(yes)
    assert validate(doc) == [] and told() == []
    doc["apps"]["nav"][0]["label"] = "Start"
    doc["flows"][0]["stages"][0]["tasks"][0]["name"] = "Check of the title"
    assert told() == []
    doc["flows"][0]["stages"][0]["tasks"][0]["approval"] = reviewed("end_stage")
    assert "has changed since the owner agreed" in told()[0]
    # passed for this process, and not for the next one
    [one] = [g for g in coverage(doc) if g.rule == "case_told"]
    doc["flows"][0]["stages"][0]["tasks"][0]["sla"] = {"due": "P1D"}
    [other] = [g for g in coverage(doc) if g.rule == "case_told"]
    assert one.message == other.message and one.id != other.id
    rule = RULES["case_told"]
    assert (rule.stop, rule.release_only, rule.passable) == ("release", True, True)
    assert rule.phase < RULES["paths_proved"].phase  # told before it is proved


def test_a_setup_half_done_before_the_rounds_keeps_its_answers() -> None:
    doc = offices()
    old = ("central_object", "associated_objects", "organisation")
    doc["brief"]["items"] = [item(q.id, q.part) for q in QUESTIONS if q.part in old]
    doc["brief"]["items"] += [item(f"tasks_{d}", "tasks") for d in ("admin", "legal", "projects")]
    before = {i["id"] for i in doc["brief"]["items"]}
    again: set[str] = set()
    while session(doc).part is not None:
        again |= {q.id for q in session(doc).ask}
        settle(doc)
    assert not again & before and "way_normal" not in again  # the steps were told already
    assert {"roles_named", "pages_statuses", "roles_repair"} <= again


def test_a_setup_finished_before_the_rounds_stays_finished() -> None:
    doc = offices()
    new = ("way_normal", "roles_repair", "pages_statuses")
    doc["brief"]["items"] = [item(q.id, q.part) for q in QUESTIONS if q.id not in new]
    doc["brief"]["items"] += [item(f"tasks_{d}", "tasks") for d in ("admin", "legal", "projects")]
    assert session(doc).part is None


def test_every_question_has_an_id_an_answer_can_be_saved_under() -> None:
    doc = offices("legal-ops", "legal_ops", "l" * 40)
    ids = []
    while session(doc).part == "steps":
        ids += [q.id for q in session(doc).ask]
        settle(doc)
    assert "tasks_legal_ops" in ids and len(set(ids)) == len(ids)
    assert validate(doc) == []  # each is a brief item's id


def test_a_question_asked_already_keeps_its_words() -> None:
    doc = template("blank")
    doc["brief"]["items"][0] |= {"state": "open", "ask": "What do you open: a shop?"}
    assert session(doc).ask[0].ask == "What do you open: a shop?"
    assert session(doc).part == "people"


def test_an_older_brief_counts_its_own_items_and_gates_nothing() -> None:
    for key in ("qsr", "matrix-retail"):
        doc = template(key)
        found = session(doc)
        assert not found.guided and object_unsettled(doc) == []
        assert found.settled["people"] and found.settled["steps"]  # its own items say them
    empty = template("qsr") | {"brief": {"items": []}}
    assert session(empty).part == "people" and object_unsettled(empty) == []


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
    assert [q.id for q in session(doc).ask][0] == "org_departments"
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
    assert session(doc).as_dict()["parts"][0]["part"] == "people"


def test_every_part_of_the_schema_belongs_to_one_of_the_session() -> None:
    assert set(PARTS) | set(OLDER) == set(get_args(BriefPart))
    assert set(OLDER.values()) <= set(PARTS) and not set(PARTS) & set(OLDER)
    assert list(get_args(BriefPart))[: len(PARTS)] == list(PARTS)
    assert set(PART_ROUND) == set(PARTS)
    assert {round_of({"id": q.id}) for q in QUESTIONS} == set(ROUNDS)
    ids = [q.id for q in QUESTIONS]
    assert len(set(ids)) == len(ids) and all(q.ask and q.default for q in QUESTIONS)


def test_an_approval_with_a_deadline_of_its_own_is_named() -> None:
    """Issue 519."""
    late = {"due": "P2D", "on_breach": {"after": "P1D", "do": "approve"}}
    chain = reviewed("end_stage")
    chain["chain"] = [{**chain["chain"][0], "sla": late}]
    said = asked(one_stage(task("a", "A", approval=chain)))["step_a"].default
    assert "Not approved in time by approval 1, it counts as approved." in said
