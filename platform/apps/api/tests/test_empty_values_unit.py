"""What a rule answers when a field it reads is empty, and the step that asks for it first
(issue 492): the API's side. On the engine: test_empty_values_integration.py."""

import asyncio
import json
import uuid
from contextlib import asynccontextmanager
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from zm_api import attention, cases, migration, sandbox, tasks, words
from zm_api.errors import FormInvalid
from zm_api.ready import needs
from zm_compiler import compile
from zm_schema import migrate
from zm_schema.blocks import asked_field
from zm_schema.paths import taken

VALID = Path(__file__).parents[3] / "packages" / "schema" / "tests" / "valid" / "rule_tables.json"
ASK = {"ask": {"department": "finance", "level": 3}}
BIG = {"field": "amount", "op": "gt", "value": 1_000_000, "if_empty": ASK}


def workflow() -> dict[str, Any]:
    """A stage that skips a step, routes, approves and decides by an amount, and asks for it."""
    doc: dict[str, Any] = json.loads(VALID.read_text())
    who = {"department": "finance", "level": 2}
    doc["flows"][0]["stages"][0]["tasks"] = [
        {"id": "check", "name": "Check", "performer": who, "skip_if": BIG}
        | {"route": [{"label": "Big", "when": BIG, "to": "pay"}]},
        {"key": "size", "name": "Size", "otherwise": []}
        | {"branches": [{"label": "Big", "when": BIG, "steps": [step("cfo", who)]}]},
        step("pay", who) | {"approval": {"chain": [{"approver": who, "when": BIG}]}},
    ]
    return doc


def step(key: str, who: dict[str, Any]) -> dict[str, Any]:
    return {"id": key, "name": key.title(), "performer": who}


@pytest.mark.parametrize(
    ("key", "name", "at"),
    [
        ("check__ask0_amount", "Check", 0),
        ("check__ask1_amount", "Check", 0),
        ("size__ask0_amount", "Size", 1),
        ("pay__ask2_amount", "Pay", 2),
    ],
)
def test_a_step_that_asks_is_a_step_of_its_stage(key: str, name: str, at: int) -> None:
    doc = workflow()
    assert key in compile(migrate(doc), "pilot").forms
    [flow] = doc["flows"]
    stage = flow["stages"][0]
    assert (tasks.stage_of(doc, key) or {})["key"] == stage["key"]
    assert cases.task_name(doc, key) == name
    assert migration._position(stage["tasks"], key) == at
    assert attention.where(doc, flow["key"], "", key)[0] == stage["name"]
    assert asked_field(key) == "amount"
    assert asked_field("check") is None and asked_field("pick__ask") is None


def test_a_rule_in_words_says_what_an_empty_field_means() -> None:
    fields = {"amount": {"label": "Amount"}}
    said = [
        words.rule_words(BIG | {"if_empty": e}, fields, {"finance": "Finance"})
        for e in ("match", "no_match", ASK)
    ]
    assert said == [
        "Amount is more than 1000000 (yes when empty)",
        "Amount is more than 1000000 (no when empty)",
        "Amount is more than 1000000 (Finance L3 is asked when it is empty)",
    ]


def test_whoever_is_asked_is_needed_to_go_live() -> None:
    assert "Finance L3" in [g.name for g in needs(workflow(), [])]


def test_a_way_to_a_step_that_asks_isnt_one_of_the_rules_ways() -> None:
    """The proof of a path counts a gateway's ways, `<gateway>:<n>`: asking adds none."""
    doc = workflow()
    asks = compile(migrate(doc), "pilot")
    plain = compile(migrate(json.loads(json.dumps(doc).replace(json.dumps(ASK), "null"))), "pilot")
    ways = [sandbox.with_ways(r, {"check_skip", "check_gw"})[1] for r in (asks, plain)]
    assert ways[0] == ways[1] != []


def test_a_case_that_waits_for_a_value_proves_no_way_past_the_rule() -> None:
    doc = workflow()
    gate = "pay__appr_finance_L2_when"
    trace: Any = SimpleNamespace(
        steps=[], activities=[gate], case_status=None, ended=[], broadcasts=[], ways=[],
        triggers=[], open_tasks=[SimpleNamespace(task="pay__ask2_amount")],
    )  # fmt: skip
    below = "approval:pay:0:below"
    assert below not in taken(doc, sandbox.run_of("capex", trace))
    trace.open_tasks = []
    assert below in taken(doc, sandbox.run_of("capex", trace))


# ── an answer and the fields computed from it (review of #624) ──


def taxed() -> dict[str, Any]:
    """`workflow` with a tax computed from the optional amount, both on the start form, which a
    step after the one that asks goes by."""
    doc = workflow()
    doc["fields"]["amount"].pop("required", None)
    doc["fields"] |= {
        "tax": {"type": "computed", "label": "Tax", "formula": "amount * 0.1"},
        "gross": {"type": "computed", "label": "Gross", "formula": "amount + tax"},
        "tip": {"type": "computed", "label": "Tip", "formula": "amount * 2"},
    }
    tip = {"field": "amount", "op": "lt", "value": 0}
    doc["fields"]["tip"]["visible_if"] = tip
    flow = doc["flows"][0]
    rows = [[{"field": k}] for k in ("tax", "gross", "tip")]
    doc["forms"][flow["start"]["form"]]["sections"].append(
        {"key": "sums", "title": "Sums", "rows": rows}
    )
    read = {"field": "gross", "op": "gt", "value": 5}
    flow["stages"][0]["tasks"].append(step("last", {"department": "finance", "level": 2}))
    flow["stages"][0]["tasks"][-1]["skip_if"] = read
    return doc


def test_an_answer_computes_the_cases_fields_that_read_it() -> None:
    doc = taxed()
    release = compile(migrate(doc), "pilot")
    key = "check__ask0_amount"
    empty = {"amount": None, "tax": None, "gross": None, "tip": None}
    found = tasks.recomputed(doc, asdict(release)["forms"], key, {"amount": 100}, empty)
    assert found == {"tax": 10.0, "gross": 110.0}  # `tip` is hidden: it stays empty
    sent = tasks.routing_values(release.routing_vars[key], {"amount": 100, **found})
    assert sent == {"amount": 100, "gross": 110.0}  # and a rule reads no tax
    # a field no step has recorded yet is computed by the step whose form shows it
    assert tasks.recomputed(doc, asdict(release)["forms"], key, {"amount": 1}, {}) == {}


def test_a_step_that_asks_inside_a_for_each_is_in_its_block() -> None:
    doc = workflow()
    who = {"department": "finance", "level": 2}
    inner = {"key": "size", "name": "Size", "branches": [], "otherwise": [step("one", who)]}
    block = {"for_each": "shops", "steps": [inner, step("two", who)]}
    doc["flows"][0]["stages"][0]["tasks"] = [block]
    for key in ("two", "two__ask0_amount", "size__ask0_1_amount", "two__appr_finance_L2"):
        assert tasks.for_each_field(doc, key) == "shops"
    assert tasks.for_each_field(doc, "other__ask0_amount") is None


def test_a_decision_key_two_stages_use_belongs_to_the_stage_that_asks() -> None:
    """Review of #624: by the decision's key alone, the second stage's step was the first's."""
    doc = workflow()
    doc["fields"]["shops"] = {
        "type": "multi_select",
        "label": "Shops",
        "options": [{"id": "s1", "label": "Pune"}],
    }
    flow = doc["flows"][0]
    start = doc["forms"][flow["start"]["form"]]["sections"][0]
    start["rows"].append([{"field": "shops"}])
    who = {"department": "finance", "level": 2}

    def size(name: str, inner: str) -> dict[str, Any]:
        branch = {"label": "Big", "when": BIG, "steps": [step(inner, who)]}
        return {"key": "size", "name": name, "branches": [branch], "otherwise": []}

    stage = {"department": "finance"}
    each = {"key": "each", "for_each": "shops", "steps": [size("Size of one", "one")]}
    flow["stages"] = [
        stage | {"key": "whole", "name": "Whole", "tasks": [size("Size of all", "all")]},
        stage
        | {"key": "shops", "name": "Shops", "after": ["whole"], "department": "management"}
        | {"tasks": [step("before", who), each]},
    ]
    release = compile(migrate(doc), "pilot")
    asks = [k for k in release.forms if "__ask" in k]
    assert asks == ["size__ask0_amount", "size__ask0_amount.capex.shops"]
    found = [(tasks.stage_of(doc, k) or {})["key"] for k in asks]
    assert found == ["whole", "shops"]
    departments = [(tasks.stage_of(doc, k) or {})["department"] for k in asks]
    assert departments == ["finance", "management"]
    assert [tasks.for_each_field(doc, k) for k in asks] == [None, "shops"]
    assert [cases.task_name(doc, k) for k in asks] == ["Size of all", "Size of one"]
    assert [asked_field(k) for k in asks] == ["amount", "amount"]
    assert migration._position(flow["stages"][1]["tasks"], asks[1]) == 1
    for activity in (asks[1], "size"):  # its gateway names no stage: its process does
        said = attention.where(doc, "capex", "zm_pilot__capex__shops", activity)
        assert said == ("Shops", "Size of one")


# ── the limits of the field asked for (review of #624) ──


def dated(*, each: bool = False) -> dict[str, Any]:
    """`starts` is limited by two other dates of its form; a step's skip rule asks for it."""
    doc = workflow()
    late = {"field": "starts", "op": "after", "value": "2027-01-01", "if_empty": ASK}
    who = {"department": "finance", "level": 2}
    limits = {"min_date": {"field": "signed"}, "max_date": {"field": "expires"}}
    doc["fields"] |= {
        "signed": {"type": "date", "label": "Signed"},
        "expires": {"type": "date", "label": "Expires"},
        "starts": {"type": "date", "label": "Starts", "validate": limits},
        "shops": {"type": "multi_select", "label": "Shops", "options": [{"id": "s", "label": "S"}]},
    }
    dates = [[{"field": k}] for k in ("signed", "expires", "starts")]
    doc["forms"]["dates"] = {"sections": [{"key": "d", "title": "Dates", "rows": dates}]}
    start = doc["forms"][doc["flows"][0]["start"]["form"]]["sections"][0]["rows"]
    start.append([{"field": "shops"}])
    steps = [step("dates", who) | {"form": "dates"}, step("pay", who) | {"skip_if": late}]
    if each:  # each item signs again
        rows = [[{"field": "signed"}]]
        doc["forms"]["again"] = {"sections": [{"key": "a", "title": "Again", "rows": rows}]}
        inside = [step("sign", who) | {"form": "again"}, steps.pop()]
        steps.append({"key": "each", "for_each": "shops", "steps": inside})
    doc["flows"][0]["stages"][0]["tasks"] = steps
    return doc


class Case:
    """`dated`'s step that asks for `starts`, on a case with `values`: what its submit refuses."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, each: bool = False, **values: Any) -> None:
        doc, key = dated(each=each), "pay__ask0_starts"
        forms = asdict(compile(migrate(doc), "pilot"))["forms"]
        self.view: Any = SimpleNamespace(
            form_key=key,
            form=forms[key],
            release=SimpleNamespace(workflow=doc, forms=forms),
            case=SimpleNamespace(id=uuid.uuid4(), flow="capex"),
            task={"id": "t", "taskDefinitionKey": key},
            item=SimpleNamespace(item_key="s" if each else None),
            hidden=frozenset(),
        )
        self.sql: list[tuple[str, dict[str, Any]]] = []

        @asynccontextmanager
        async def connect() -> Any:
            yield self

        async def nothing(*_: Any) -> dict[str, Any]:
            return {}

        self.values = values
        self.ctx: Any = SimpleNamespace(db=SimpleNamespace(connect=connect))
        monkeypatch.setattr(tasks, "step_documents", nothing)
        monkeypatch.setattr(tasks, "people_for", nothing)

    async def execute(self, sql: Any, params: dict[str, Any]) -> list[Any]:
        self.sql.append((str(sql), params))
        found = {k: v for k, v in self.values.items() if k in params["f"]}
        return [SimpleNamespace(field=k, value=v) for k, v in found.items()]

    def refuses(self, only: Any = None, **sent: Any) -> dict[str, str]:
        try:
            who = uuid.uuid4()
            done = tasks.check(self.ctx, self.view, who, sent, None, None, None, only=only)
            assert asyncio.run(done)[0] == sent  # nothing but the answer is saved
        except FormInvalid as e:
            return {f.path: f.message for f in e.errors}
        return {}


def test_a_date_asked_for_keeps_the_limits_the_case_gives_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = Case(monkeypatch, signed="2026-03-10", expires="2026-09-30")
    assert case.refuses(starts="2026-03-09") == {"/starts": "On or after 2026-03-10"}
    assert case.refuses(starts="2026-10-01") == {"/starts": "On or before 2026-09-30"}
    assert case.refuses(starts="2026-03-10") == case.refuses(starts="2026-09-30") == {}
    # a date that isn't this form's can't be sent, let alone loosen the limit
    assert "/signed" in case.refuses(starts="2026-03-09", signed="2020-01-01")
    # none yet: no limit, as on the form it is from
    assert Case(monkeypatch, signed=None).refuses(starts="1999-01-01") == {}


def test_a_limit_from_a_hidden_date_holds_without_telling_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = Case(monkeypatch, signed="2026-03-10", expires="2026-09-30")
    case.view.hidden = frozenset({"signed"})
    said = case.refuses(starts="2026-03-09")
    assert said == {"/starts": tasks.UNSEEN_LIMIT} and "2026" not in said["/starts"]
    assert case.refuses(starts="2026-10-01") == {"/starts": "On or before 2026-09-30"}
    assert case.refuses(starts="2026-03-10") == {}
    assert case.refuses(only={"starts"}) == {}  # a colleague left it empty: not theirs to say
    assert asyncio.run(tasks.asked_limits(case.ctx, case.view)) == {
        "signed": "2026-03-10",
        "expires": "2026-09-30",
    }


def test_a_date_asked_for_an_item_is_held_to_that_items_dates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Issue 218: the case's latest value may be another item's."""
    case = Case(monkeypatch, each=True, signed="2026-03-10")
    assert case.refuses(starts="2026-03-09") == {"/starts": "On or after 2026-03-10"}
    *_, (_, latest), (sql, params) = case.sql  # `check` reads what the form names first
    assert latest["f"] == ["expires"]  # no item fills it
    assert "s.item is null or s.item = " in sql
    assert (params["f"], params["i"]) == (["signed"], "s")
