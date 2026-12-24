"""What a rule answers when a field it reads is empty, and the step that asks for it first
(issue 492): the API's side. On the engine: test_empty_values_integration.py."""

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from zm_api import attention, cases, migration, sandbox, tasks, words
from zm_api.ready import needs
from zm_compiler import compile
from zm_schema import migrate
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
    assert sandbox.asks_for(key) == "amount"
    assert sandbox.asks_for("check") is None and sandbox.asks_for("pick__ask") is None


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
