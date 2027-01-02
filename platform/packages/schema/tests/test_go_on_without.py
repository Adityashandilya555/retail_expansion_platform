"""Issue 775: the builder names who may let a case go on without a lane's step that is late."""

import copy
from typing import Any

import pytest

from zm_schema import WorkflowV1, migrate, validate
from zm_schema.missing import Placed
from zm_schema.session import _questions

from .test_step_triggers import draft, errors, of, stage, step

HEAD = [{"department": "legal", "level": 1}]
APPROVAL = {
    "chain": [{"approver": {"department": "legal", "level": 1}}],
    "allow_self": True,
    "allow_reject": False,
    "send_back_to": "cost",
}


def late(**more: Any) -> dict[str, Any]:
    return step("cost", go_on_without=HEAD) | more


def one(cost: Any, *more: Any, **then: Any) -> list[str]:
    return errors(stage("a", step("a1"), cost, *more), stage("b", step("b1", **then), after=["a"]))


def test_a_lane_of_one_step_with_its_approval_and_its_deadline() -> None:
    assert one(late(approval=APPROVAL, sla={"due": "P2D"})) == []
    doc = draft(stage("a", step("a1"), late()))
    assert migrate(doc).flows[0].stages[0].tasks[0].lanes[1][0].go_on_without  # type: ignore[union-attr]


@pytest.mark.parametrize(
    ("cost", "said"),
    [
        ([late(), step("cost2")], "only the one step of a lane"),
        (late(holds_stage=False), "holds nothing up"),
        (late(after=[of("a", "a1")]), "can't have a trigger of its own"),
        (late(approval=APPROVAL | {"allow_reject": True}), "send it back instead of rejecting it"),
        (late(outcomes=[{"id": "x", "label": "X", "to": "@reject"}]), "take `to` off its buttons"),
        (
            late(sla={"due": "P1D", "on_breach": {"after": "P1D", "do": "close_case"}}),
            "choose another action for its deadline",
        ),
        (late(go_on_without=[{"department": "legal", "level": 9}]), "level 9"),
        (late(go_on_without=[{"role": "nobody"}]), "nobody"),
    ],
)
def test_where_it_is_refused(cost: Any, said: str) -> None:
    assert any(said in e for e in one(cost)), one(cost)


def test_a_step_outside_a_lane_is_refused() -> None:
    [said] = errors(stage("a", [step("a1"), late()]))
    assert "only the one step of a lane" in said
    each = {"key": "each", "for_each": "shops", "steps": [step("s1"), late()]}
    d = draft(stage("a", [step("a1"), each]))
    options = [{"id": "x", "label": "X"}]
    d["fields"]["shops"] = {"type": "multi_select", "label": "Shops", "options": options}
    assert any("only the one step of a lane" in e.message for e in validate(d))


def test_nothing_waits_for_the_step_itself() -> None:
    a = stage("a", step("a1"), late())
    [said] = errors(a, stage("b", step("b1"), after=[of("a", "cost")]))
    assert "the case may go on without 'cost'" in said
    assert errors(a, stage("b", step("b1"), after=["a"])) == []


def test_a_later_step_kept_apart_from_it_is_refused() -> None:
    """It may still be open then, and one person could do both."""
    said = one(late(), not_done_by=["cost"])
    assert any("may still be open when 'b1' opens" in e for e in said), said


# --- what the case couldn't do without it --------------------------------------------------------

BIG = {"field": "amount", "op": "gt", "value": 100}


def costed(*stages: Any, required: bool = True) -> WorkflowV1:
    d = draft(*stages)
    d["fields"]["amount"] = {"type": "number", "label": "Cost", "required": required}
    d["fields"]["buyer"] = {"type": "user", "label": "Buyer", "required": required}
    rows = [[{"field": "amount"}], [{"field": "buyer"}]]
    d["forms"]["cost"] = {"sections": [{"key": "s", "title": "S", "rows": rows}]}
    d["forms"]["again"] = {"sections": [{"key": "s", "title": "S", "rows": rows[:1]}]}
    assert validate(d) == []
    return migrate(copy.deepcopy(d))


def lacks(doc: WorkflowV1, **values: Any) -> dict[str, list[str]]:
    return Placed(doc, doc.flows[0].key).without_step("cost", [], values)


A = stage("a", step("a1"), late(form="cost"))


def test_a_rule_and_a_person_that_need_its_values() -> None:
    doc = costed(
        A,
        stage(
            "b",
            [step("b1", skip_if=BIG), step("b2", performer={"from_field": "buyer"})],
            after=["a"],
        ),
    )
    assert lacks(doc) == {"amount": ["B1"], "buyer": ["B2"]}
    assert lacks(doc, amount=5) == {"buyer": ["B2"]}  # it was filled before
    assert lacks(doc, amount=5, buyer="u") == {}


def test_a_stages_rule_and_a_step_in_the_same_stage() -> None:
    after = copy.deepcopy(A)
    after["tasks"].append(step("sum", skip_if=BIG))
    doc = costed(after, stage("b", step("b1"), after=["a"], run_if=BIG))
    assert lacks(doc) == {"amount": ["SUM", "B"]}


def test_a_rule_on_its_button() -> None:
    a = copy.deepcopy(A)
    a["tasks"][0]["lanes"][1][0]["outcomes"] = [
        {"id": "ok", "label": "OK"},
        {"id": "no", "label": "No"},
    ]
    said = {"outcome": {"task": "cost", "is": "no"}}
    doc = costed(a, stage("b", step("b1", skip_if=said), after=["a"]))
    assert lacks(doc) == {"": ["B1"]}


def test_a_list_gone_through_and_a_date_a_step_is_due_on() -> None:
    """Empty, the steps for each item would be passed over, and the step would have no deadline."""
    b = [
        {"key": "each", "for_each": "shops", "steps": [step("s1")]},
        step("b2", sla={"due": {"field": "opening"}}),
    ]
    d = draft(A, stage("b", b, after=["a"]))
    options = [{"id": "x", "label": "X"}]
    d["fields"]["shops"] = {
        "type": "multi_select", "label": "Shops", "options": options, "required": True,
    }  # fmt: skip
    d["fields"]["opening"] = {"type": "date", "label": "Opening", "required": True}
    rows = [[{"field": "shops"}], [{"field": "opening"}]]
    d["forms"]["cost"] = {"sections": [{"key": "s", "title": "S", "rows": rows}]}
    assert validate(d) == []
    doc = migrate(d)
    assert lacks(doc) == {"shops": ["B"], "opening": ["B2"]}
    assert lacks(doc, shops=["x"], opening="2027-02-01") == {}


def sends(connector: str, **inputs: Any) -> dict[str, Any]:
    needs = connector in ("http_post", "gstin_verify")
    it = {"connector": connector, "inputs": inputs} | ({"connection": "erp"} if needs else {})
    return {"id": "auto", "name": "AUTO", "integration": it}


MAIL = {"to": "a@b.test", "subject": "Hi"}


@pytest.mark.parametrize(
    ("then", "needs"),
    [
        (sends("email", **MAIL, body="No. {{code}}"), {"code": ["AUTO"]}),
        (sends("email", **MAIL | {"subject": {"field": "code"}}, body="x"), {"code": ["AUTO"]}),
        (sends("http_post", note="No. {{code}}"), {"code": ["AUTO"]}),
        (sends("http_post", note={"field": "code"}), {}),  # sent as null
        ({"id": "auto", "name": "AUTO", "wait": {"until": "opening"}}, {"opening": ["AUTO"]}),
        (step("b2", documents_from="papers"), {"papers": ["B2"]}),
        (step("b2", form="capped"), {"most": ["B2"]}),
    ],
)
def test_what_an_automatic_step_or_a_form_needs(then: Any, needs: dict[str, list[str]]) -> None:
    """Empty, a connector fails on every try, a wait waits for nothing, the step asks for no
    document and nothing limits the answer."""
    d = draft(A, stage("b", [step("b1"), then], after=["a"]))
    d["fields"] |= {
        "code": {"type": "text", "label": "Code", "required": True},
        "opening": {"type": "date", "label": "Opening", "required": True},
        "most": {"type": "number", "label": "Most", "required": True},
        "spent": {"type": "number", "label": "Spent", "validate": {"max": {"field": "most"}}},
        "noc": {"type": "document", "label": "NOC", "document": {"accept": ["pdf"], "max_mb": 5}},
        "papers": {
            "type": "multi_select",
            "label": "Papers",
            "required": True,
            "options": [{"id": "noc", "label": "NOC"}],
        },
    }
    for form, keys in (("cost", ["code", "opening", "most", "papers"]), ("capped", ["spent"])):
        rows = [[{"field": k}] for k in keys]
        d["forms"][form] = {"sections": [{"key": "s", "title": "S", "rows": rows}]}
    if "documents_from" in then:
        then["form"] = "docs"
        rows = [[{"field": "noc"}]]
        d["forms"]["docs"] = {"sections": [{"key": "s", "title": "S", "rows": rows}]}
    assert validate(d) == []
    assert lacks(migrate(d)) == needs


def test_a_case_it_opens_needs_what_its_start_form_requires() -> None:
    opens = {"flow": "child", "map": {"must": "code", "may": "note"}}
    auto = {"id": "auto", "name": "AUTO", "start_case": opens}
    d = draft(A, stage("b", [step("b1"), auto], after=["a"]))
    for key, required in (("code", True), ("note", True), ("must", True), ("may", False)):
        d["fields"][key] = {"type": "text", "label": key, "required": required}
    for form, keys in (("cost", ["code", "note"]), ("child_start", ["must", "may"])):
        rows = [[{"field": k}] for k in keys]
        d["forms"][form] = {"sections": [{"key": "s", "title": "S", "rows": rows}]}
    child = copy.deepcopy(d["flows"][0]) | {"key": "child", "name": "Child"}
    child["start"]["form"] = "child_start"
    child["stages"] = [stage("z", step("z1"))]
    d["flows"].append(child)
    assert validate(d) == []
    assert lacks(migrate(d)) == {"code": ["AUTO"]}


def test_what_does_without_it() -> None:
    """A rule that says what empty means, a fallback, a step shown it, one asked again first."""
    said = BIG | {"if_empty": "no_match"}
    fallback = {"from_field": "buyer", "fallback": {"department": "legal", "level": 1}}
    doc = costed(
        A, stage("b", [step("b1", skip_if=said, performer=fallback, show=["amount"])], after=["a"])
    )
    assert lacks(doc) == {}
    doc = costed(A, stage("b", [step("b1", form="again"), step("b2", skip_if=BIG)], after=["a"]))
    assert lacks(doc) == {}


def test_what_was_empty_anyway_is_not_held_against_it() -> None:
    """A field another step fills and left empty: going on without this one changes nothing."""
    a = copy.deepcopy(A)
    a["tasks"][0]["lanes"][0][0]["form"] = "other"
    rule = {"field": "other", "op": "gt", "value": 1}
    d = draft(a, stage("b", step("b1"), after=["a"], run_if=rule))
    d["fields"]["other"] = {"type": "number", "label": "Other"}
    d["fields"]["amount"] = {"type": "number", "label": "Cost"}
    for form, field in (("other", "other"), ("cost", "amount")):
        rows = [[{"field": field}]]
        d["forms"][form] = {"sections": [{"key": "s", "title": "S", "rows": rows}]}
    assert validate(d) == []
    assert lacks(migrate(d)) == {}


def test_the_deadlines_round_asks_once_for_each_place_where_teams_work_at_once() -> None:
    def asks(doc: dict[str, Any]) -> list[Any]:
        return [q for q in _questions(doc, {}, "deadlines") if q.id.startswith("go_on")]

    flow = draft(stage("a", step("a1"), step("cost")), stage("b", step("b1"), after=["a"]))
    [q] = asks(flow)
    assert q.part == "deadlines" and "A1" in q.ask and "who decides that" in q.ask
    assert q.default == "No: the case waits for all of them."
    [q] = asks(draft(stage("a", step("a1"), late())))
    assert q.default.startswith("As the draft has it")
    two = draft(stage("a", [step("a1"), step("a2")], [step("c1"), step("c2")]))
    assert asks(two) == []  # no lane could take it
    assert asks({"flows": "broken"}) == []
