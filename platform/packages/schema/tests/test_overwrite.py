"""Issue 644: one step replaces another's value. A small draft for each kind, with a rule that reads
the value, and one of each without a finding. `test_missing_values` has what may be open at once."""

from typing import Any

import pytest

from zm_schema import coverage, validate
from zm_schema.models import WorkflowV1
from zm_schema.overwrite import Overwrite, overwrites, rules_reading

from .test_missing_values import A, B, build, step

Doc = dict[str, Any]
BIG = {"field": "amount", "op": "gt", "value": 5}
AFTER = step("c", "note", skip_if=BIG)
"""A step after them, whose skip rule reads `amount`."""


def found(doc: Doc) -> list[Overwrite]:
    assert validate(doc) == []
    return overwrites(WorkflowV1.model_validate(doc))


def one(doc: Doc) -> Overwrite:
    (it,) = found(doc)
    return it


def lanes(*steps: Doc) -> Doc:
    return {"key": "both", "lanes": [[s] for s in steps]}


def table(doc: Doc, into: str = "amount") -> Doc:
    """A rule table that sums into a field."""
    doc["rules"] = {
        "score": {
            "name": "Score",
            "inputs": ["size"],
            "outputs": [{"key": "points", "type": "number"}],
            "hit": "sum",
            "into": into,
            "rows": [{"when": [{"op": "any"}], "then": {"points": 1}}],
        }
    }
    return doc


RULE = {"id": "add_up", "name": "Add up", "rule": "score"}
ERP = {
    "id": "erp",
    "name": "Ask the ERP",
    "integration": {
        "connector": "http_post",
        "connection": "erp",
        "inputs": {"size": {"field": "size"}},
        "outputs": {"total": "amount"},
    },
}


def test_two_people_at_once_with_a_rule_are_advised_of() -> None:
    it = one(build([lanes(A, B)], [AFTER]))
    assert (it.kind, it.silent, it.field) == ("at_once", False, "amount")
    assert "is asked before replacing" in it.message
    assert "The skip rule of 'c' may go by either" in it.message.replace("'C'", "'c'")
    assert "add_task" in it.message and "set_after" in it.message


def test_the_last_wins_holds_up_going_live_once_a_rule_reads_it() -> None:
    last = {"amount": {"on_conflict": "last_wins"}}
    it = one(build([lanes(A, B)], [AFTER], **last))
    assert it.silent and "nobody is asked" in it.message and "to refuse" in it.message
    assert found(build([lanes(A, B)], [step("c", "note")], **last)) == []  # as it was meant


@pytest.mark.parametrize("other", ["connector", "rule table", "event"])
def test_what_nobody_is_asked_about_beside_a_person(other: str) -> None:
    by = {"connector": ERP, "rule table": RULE}.get(other) or {
        "id": "w", "name": "Wait for it", "wait": {"event": "paid"},
    }  # fmt: skip
    doc = table(build([lanes(A, by)], [AFTER]))
    doc["events"] = [
        {
            "key": "paid",
            "label": "Paid",
            "case_code_from": "code",
            "sets": [{"from": "sum", "field": "amount"}],
        }
    ]
    if other != "rule table":
        del doc["rules"]
    it = one(doc)
    assert it.silent and f"{other} replaces the other's value without asking" in it.message
    # one after the other: the rule goes by the last
    doc["flows"][0]["stages"][0]["tasks"] = [by, A]
    assert found(doc) == []
    # and with no rule it only advises
    doc["flows"][0]["stages"] = [{**doc["flows"][0]["stages"][0], "tasks": [lanes(A, by)]}]
    assert not one(doc).silent


def each(order: str, *after: Any) -> Doc:
    doc = build(
        [{"key": "per_area", "for_each": "areas", "order": order, "steps": [A]}],
        *after,
        areas={
            "type": "multi_select",
            "label": "Areas",
            "required": True,
            "options": [{"id": "n", "label": "N"}, {"id": "s", "label": "S"}],
        },
    )
    rows = doc["forms"]["size"]["sections"][0]["rows"]
    rows.append([{"field": "areas"}])
    return doc


@pytest.mark.parametrize("order", ["sequential", "parallel"])
def test_items_that_share_one_field_a_later_rule_reads(order: str) -> None:
    it = one(each(order, [AFTER]))
    assert (it.kind, it.silent) == ("items", True)
    assert "every item of 'per_area' fills 'amount'" in it.message
    assert "line_items" in it.message and "goes by the last one" in it.message
    assert found(each(order, [step("c", "note")])) == []


def test_a_value_changed_after_a_rule_went_by_it() -> None:
    change = step("d", "amount")
    it = one(build([A], [AFTER], [change]))
    assert (it.kind, it.silent, it.path) == ("later", False, "flows[0].stages[2].tasks[0]")
    assert "'d' may change 'amount' after the skip rule of 'C' went by it" in it.message
    assert found(build([A], [change], [AFTER])) == []  # the rule after the last write
    assert found(build([AFTER | {"skip_if": {"field": "size", "op": "gt", "value": 5}}], [A])) == []
    # in one stage, and of the start form's value
    assert one(build([step("x", None, skip_if={"field": "size", "op": "gt", "value": 1}),
                      step("y", "size")])).kind == "later"  # fmt: skip


def test_each_place_a_rule_reads_from_counts() -> None:
    route = [{"when": BIG, "to": "z", "label": "Big"}]
    stage = {"tasks": [step("c", "note")], "run_if": BIG}
    big = {"label": "Big", "when": BIG, "steps": [step("c", "note")]}
    decision = {"key": "d", "name": "Way", "otherwise": [], "branches": [big]}
    last = {"amount": {"on_conflict": "last_wins"}}
    for rule, words in (
        (stage, "The condition of stage 's1'"),
        ([decision], "The branches of 'd'"),
        ([step("c", "note", route=route), step("y"), step("z")], "A route of 'c'"),
    ):
        it = one(build([lanes(A, B)], rule, **last))
        assert it.silent and words.lower() in it.message.lower()


def test_a_field_filled_and_routed_on_in_one_step_is_no_overwrite() -> None:
    route = [{"when": BIG, "to": "z", "label": "Big"}]
    assert found(build([step("a", "amount", route=route), step("y"), step("z")])) == []


def test_a_step_sent_twice_competes_with_itself_where_a_rule_reads_it() -> None:
    doc = build([A], [step("x", "note")], [AFTER])
    sent = {"key": "again", "label": "Again", "stages": ["s1"], "step": B}
    doc["flows"][0]["broadcasts"] = [sent]
    kinds = {(o.kind, o.silent) for o in found(doc)}
    assert ("at_once", False) in kinds
    assert any("'b', sent twice," in o.message for o in found(doc))


def test_two_branches_of_one_decision_never_meet() -> None:
    ways = {
        "key": "d", "name": "Way", "otherwise": [B],
        "branches": [{"label": "Big", "when": {"field": "size", "op": "gt", "value": 5},
                      "steps": [A]}],
    }  # fmt: skip
    assert found(build([ways], [AFTER])) == []


def test_only_a_silent_one_a_rule_reads_is_more_than_advice() -> None:
    def gaps(doc: Doc) -> list[Any]:
        return [g for g in coverage(doc) if g.rule == "value_overwrite"]

    (asked,) = gaps(build([lanes(A, B)], [AFTER]))
    (quiet,) = gaps(build([lanes(A, B)], [AFTER], amount={"on_conflict": "last_wins"}))
    assert (asked.advice, quiet.advice) == (True, False)
    assert asked.phase == 7 and asked.tool == "add_field"
    assert "advice" not in asked.as_dict()
    assert gaps({"flows": 3}) == []


def test_advice_never_hides_a_conflict_nobody_is_asked_about() -> None:
    """`a` or the ERP, by a decision, beside `b`: the first pair is asked, the second isn't."""
    ways = {
        "key": "d", "name": "Way", "otherwise": [ERP],
        "branches": [{"label": "Big", "when": {"field": "size", "op": "gt", "value": 5},
                      "steps": [A]}],
    }  # fmt: skip
    beside = {"after": ["s0"]}
    doc = build([step("x")], {"tasks": [ways]} | beside, {"tasks": [B]} | beside, [AFTER])
    doc["flows"][0]["stages"][3]["after"] = [{"stage": k, "needs": "ended"} for k in ("s1", "s2")]
    it = found(doc)
    assert {(o.silent, o.message.split(" may ")[0]) for o in it} == {
        (False, "'a' and 'b'"), (True, "'erp' and 'b'"),
    }  # fmt: skip


def test_an_item_of_a_loop_isnt_asked_beside_another_step() -> None:
    doc = each("parallel", [AFTER])
    loop = doc["flows"][0]["stages"][0]["tasks"]
    doc["flows"][0]["stages"][0]["tasks"] = [{"key": "both", "lanes": [loop, [B]]}]
    kinds = {o.kind: o for o in found(doc)}
    it = kinds["at_once"]
    assert it.silent and "an item of a for-each replaces the other's value" in it.message


def test_the_end_of_a_loop_and_a_start_rule_read_too() -> None:
    doc = each("sequential", [step("c", "note")])
    doc["flows"][0]["stages"][0]["tasks"][0]["until"] = BIG
    assert found(doc) == []  # read after each item, as it is meant
    doc["flows"][0]["stages"][0]["tasks"] = [
        {"key": "both", "lanes": [doc["flows"][0]["stages"][0]["tasks"], [ERP]]}
    ]
    it = one(doc)
    assert it.silent and "The end of the loop 'per_area'" in it.message
    doc = build([lanes(A, ERP)], [step("c", "note")])
    assert not one(doc).silent
    doc["flows"][0]["start_rules"] = [
        {"key": "soon", "label": "Start it", "opens": {"stage": "s1"}, "when": BIG,
         "who": [{"role": "cfo"}]}
    ]  # fmt: skip
    assert one(doc).silent


def test_the_rules_that_read_a_field_are_named_once() -> None:
    wf = WorkflowV1.model_validate(build([A], [AFTER, AFTER | {"id": "e"}]))
    assert rules_reading(wf, wf.flows[0]) == {"amount": ["the skip rule of 'C'"]}


def test_a_rule_on_a_formula_reads_what_it_is_worked_out_from() -> None:
    computed = {"type": "computed", "label": "x"}
    fields = {
        "yearly": computed | {"formula": "amount * 12"},
        "both": computed | {"formula": "yearly + size"},
    }
    after = step("c", "note", skip_if={"field": "both", "op": "gt", "value": 5})
    doc = build([lanes(A, B)], [after], **fields)
    rows = doc["forms"]["amount"]["sections"][0]["rows"]
    rows += [[{"field": "yearly"}], [{"field": "both"}]]
    it = one(doc)
    assert (it.kind, it.field) == ("at_once", "amount") and "skip rule of 'c'" in it.message.lower()
    model = WorkflowV1.model_validate(doc)
    reads = rules_reading(model, model.flows[0])
    assert set(reads) == {"both", "yearly", "amount", "size"}
