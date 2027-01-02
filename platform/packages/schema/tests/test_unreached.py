"""Issue 751: a step no case can reach is named with why, and who will never be asked."""

import json
from pathlib import Path
from typing import Any

import pytest

from zm_schema import coverage, validate
from zm_schema.coverage import RULES
from zm_schema.unreached import new_ones, unreached
from zm_schema.ways import NONE, ways

TEMPLATES = Path(__file__).resolve().parents[2] / "templates"
NEVER = {
    "all": [{"field": "price", "op": "gt", "value": 5}, {"field": "price", "op": "lt", "value": 3}]
}
ALWAYS = {
    "any": [{"field": "price", "op": "gte", "value": 5}, {"field": "price", "op": "lt", "value": 5}]
}


def task(i: str, name: str, **more: Any) -> dict[str, Any]:
    return {"id": i, "name": name, "performer": {"department": "admin", "level": 1}, **more}


def vendor(*tasks: dict[str, Any], **stage: Any) -> dict[str, Any]:
    """A flow whose only stage has these steps, and a price asked at its start."""
    doc = json.loads((TEMPLATES / "blank" / "workflow.json").read_text())
    doc["org"]["roles"] = [{"key": "cfo", "name": "CFO"}]
    doc["fields"]["price"] = {"type": "number", "label": "Price", "required": True}
    doc["forms"][doc["flows"][0]["start"]["form"]]["sections"][0]["rows"].append(
        [{"field": "price"}]
    )
    one = doc["flows"][0]["stages"][0]
    doc["flows"][0]["stages"] = [{**one, "tasks": list(tasks), **stage}]
    return doc


def choose(yes: str | None, no: str | None = "@reject") -> dict[str, Any]:
    buttons = [{"id": "yes", "label": "Yes"}, {"id": "no", "label": "No"}]
    for button, to in zip(buttons, (yes, no), strict=True):
        if to is not None:
            button["to"] = to
    return task("choose", "Choose vendor", outcomes=buttons)


PAYMENT = task("payment", "Payment", approval={"chain": [{"approver": {"role": "cfo"}}]})
SEND = task("send", "Send contract")


def test_the_example_names_the_step_the_buttons_and_who_is_never_asked() -> None:
    fine = vendor(choose(None), PAYMENT, SEND)
    assert validate(fine) == [] and unreached(fine) == []
    past = vendor(choose("send"), PAYMENT, SEND)
    assert validate(past) == []  # a draft may hold it
    [one] = unreached(past)
    assert one.message == (
        "No case reaches 'Payment': on 'Choose vendor', 'Yes' goes to 'Send contract' and 'No'"
        " rejects the case. CFO will never be asked to approve. Should 'Yes' go to 'Payment' first?"
    )
    assert (one.steps, one.tool) == (("payment",), "set_outcomes")
    assert one.at == "flows[0].stages[0].tasks[1]"
    assert [x.steps for x in new_ones(fine, past)] == [("payment",)]
    assert new_ones(past, past) == [] and new_ones(past, fine) == []


def test_it_stops_publish_and_a_person_may_pass_it() -> None:
    [gap] = [
        g for g in coverage(vendor(choose("send"), PAYMENT, SEND)) if g.rule == "unreachable_step"
    ]
    assert gap.severity == "error" and gap.phase == 3
    assert RULES["unreachable_step"].stop == "publish" and RULES["unreachable_step"].passable


def test_several_steps_lost_for_one_reason_are_one_problem() -> None:
    check = task("check", "Check the bill")
    [one] = unreached(vendor(choose("send"), check, PAYMENT, SEND))
    assert one.steps == ("check", "payment")
    assert one.message.startswith("No case reaches 'Check the bill' and 'Payment':")
    assert "Should 'Yes' go to 'Check the bill' first?" in one.message


@pytest.mark.parametrize(
    "send",
    [
        task("send", "Send contract", outcomes=[{"id": "ok", "label": "Sent"},
                                                {"id": "back", "label": "Redo", "to": "payment"}]),
        task("send", "Send contract", approval={"chain": [{"approver": {"role": "cfo"}}],
                                                "send_back_to": "payment"}),
        task("send", "Send contract",
             route=[{"when": {"field": "price", "op": "gt", "value": 9}, "to": "payment",
                     "label": "Dear"}]),
    ],
)  # fmt: skip
def test_a_step_only_gone_back_to_is_reached(send: dict[str, Any]) -> None:
    assert unreached(vendor(choose("send"), PAYMENT, send)) == []


def test_an_approval_every_button_passes_by_is_lost_though_its_step_isnt() -> None:
    first = choose("send") | {
        "approval": {"chain": [{"approver": {"department": "admin", "level": 1}}]}
    }
    [one] = unreached(vendor(first, SEND))
    assert one.steps == ("choose:approval",) and one.at.endswith("tasks[0].approval")
    assert one.message.startswith("No case reaches the approval of 'Choose vendor': ")
    assert "L1 will never be asked to approve" in one.message


def test_a_rule_that_can_never_hold_is_named() -> None:
    branch = {"label": "Very dear", "when": NEVER, "steps": [PAYMENT]}
    decision = {"key": "dear", "name": "How dear?", "branches": [branch], "otherwise": []}
    [one] = unreached(vendor(choose(None), decision, SEND))
    assert "the rule of 'Very dear' in 'How dear?' can never hold" in one.message
    assert "CFO will never be asked" in one.message and one.tool == "update_decision"

    [skipped] = unreached(vendor(task("a", "Ask") | {"skip_if": ALWAYS}, SEND))
    assert "the skip rule of 'Ask' always holds" in skipped.message
    assert skipped.tool == "set_skip_if"


def test_a_stage_whose_rule_never_holds_loses_all_its_steps() -> None:
    doc = vendor(choose(None), SEND)
    first = doc["flows"][0]["stages"][0]
    late = {**first, "key": "late", "name": "Late", "after": [first["key"]], "run_if": NEVER,
            "tasks": [PAYMENT, task("file", "File it")]}  # fmt: skip
    doc["flows"][0]["stages"].append(late)
    [one] = unreached(doc)
    assert (
        one.steps == ("payment", "file")
        and "the rule of stage 'Late' can never hold" in one.message
    )


@pytest.mark.parametrize(
    "path", sorted(TEMPLATES.glob("*/workflow.json")), ids=lambda p: p.parent.name
)
def test_no_starter_template_has_any(path: Path) -> None:
    assert unreached(json.loads(path.read_text())) == []


@pytest.mark.parametrize("doc", [{}, {"flows": 3}, {"flows": [{"stages": [{"tasks": [3]}]}]}])
def test_a_draft_that_cant_be_read_has_none(doc: dict[str, Any]) -> None:
    assert unreached(doc) == []


def test_the_ways_of_a_flow_in_words_and_what_none_comes_to() -> None:
    doc = vendor(choose("send"), PAYMENT, SEND)
    said = ways(doc, doc["flows"][0]["key"])
    assert said[0].startswith("The normal way")
    assert "'Choose vendor' is answered 'No'" in said
    at = said.index(NONE)
    assert said[at + 1].startswith("No case reaches 'Payment'") and len(said) == at + 2
    assert not any("payment" in x for x in said[:at])
    assert ways({"flows": 3}) == []
    fine = vendor(choose(None), PAYMENT, SEND)
    assert NONE not in ways(fine)
    assert "The approval of 'Payment' is rejected: the case is rejected" in ways(fine)


@pytest.mark.parametrize(
    "path", sorted(TEMPLATES.glob("*/workflow.json")), ids=lambda p: p.parent.name
)
def test_every_way_of_a_template_is_said_in_words(path: Path) -> None:
    doc = json.loads(path.read_text())
    said = ways(doc)
    assert said and not [x for x in said if "Path " in x or "path " in x or "_" in x]


def test_branches_fallbacks_and_two_flows_keep_their_names() -> None:
    dear = {"field": "price", "op": "gt", "value": 9}
    price = task("price", "Agree the price", route=[{"when": dear, "to": "send", "label": "Dear"}])
    branch = {"label": "Very dear", "when": dear, "steps": [PAYMENT]}
    block = {"key": "dear", "name": "How dear?", "branches": [branch], "otherwise": [SEND]}
    doc = vendor(price, block)
    price["route"][0]["to"] = "@reject"
    button = choose(None) | {"route": [{"when": dear, "to": "@reject", "outcome": "yes"}]}
    other = vendor(button, SEND)["flows"][0]
    doc["flows"][0] |= {"name": "Buy"}
    doc["flows"].append({**other, "key": "rent", "name": "Rent"})
    doc["flows"][1]["stages"][0]["name"] = "Renting"
    said = ways(doc)
    for line in (
        "Buy: After 'Agree the price' the rule 'Dear' holds",
        "Buy: After 'Agree the price' none of its rules holds",
        "Buy: At 'How dear?' the rule 'Very dear' holds",
        "Buy: At 'How dear?' none of the rules holds",
        "Rent: 'Choose vendor' is answered 'Yes', and the rule '1' holds",
        "Rent: 'Choose vendor' is answered 'Yes', and none of that answer's rules holds",
    ):
        assert line in said, said
    assert sum("The normal way" in x for x in said) == 2
    assert not any(x.startswith("Rent: ") for x in ways(doc, "rent"))


def test_a_flow_isnt_told_of_a_sub_flow_only_another_uses() -> None:
    doc = vendor(SEND)
    lost = vendor(choose("send"), PAYMENT, SEND)["flows"][0]["stages"]
    doc["subflows"] = {"pay": {"name": "Pay", "stages": lost}}
    doc["flows"].append({**doc["flows"][0], "key": "rent", "name": "Rent",
                         "stages": [{"key": "p", "use": "pay"}]})  # fmt: skip
    assert NONE in ways(doc, "rent") and NONE not in ways(doc, doc["flows"][0]["key"])


def test_a_stage_a_person_may_start_is_reached_whatever_its_rule() -> None:
    doc = vendor(choose(None), SEND)
    first = doc["flows"][0]["stages"][0]
    doc["flows"][0]["stages"].append(
        {**first, "key": "late", "name": "Late", "after": [first["key"]], "run_if": NEVER,
         "if_not_met": "wait", "tasks": [PAYMENT]}
    )  # fmt: skip
    assert unreached(doc) == []
    # what its own buttons pass by is lost all the same
    doc["flows"][0]["stages"][1]["tasks"] = [
        choose("sent") | {"id": "pick"}, PAYMENT, task("sent", "Send it")
    ]  # fmt: skip
    [one] = unreached(doc)
    assert one.steps == ("payment",) and "CFO will never be asked" in one.message
    # one that waits for nothing starts with the case, and nobody starts it by hand
    dear = {"field": "price", "op": "gt", "value": 5}
    doc = vendor(task("a", "Ask") | {"skip_if": dear}, SEND, run_if=dear, if_not_met="wait")
    assert [one.steps for one in unreached(doc)] == [("a",)]


def test_an_approval_none_of_whose_rules_can_hold_is_named() -> None:
    never = {"chain": [{"approver": {"role": "cfo"}, "when": NEVER}]}
    [one] = unreached(vendor(task("payment", "Payment", approval=never), SEND))
    assert one.steps == ("payment:approval",) and one.tool == "set_approval_chain"
    assert one.message == (
        "No case reaches the approval of 'Payment': none of the rules of its approvers can ever"
        " hold. CFO will never be asked to approve. When should the approval of 'Payment' be asked"
        " for, and of whom?"
    )
