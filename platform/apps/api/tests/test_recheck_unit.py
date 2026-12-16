"""Issue 366: a move re-checks the rules a case already passed."""

import asyncio
import copy
from collections import Counter
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from zm_api import migration, recheck
from zm_schema.rules import ROW

from .test_auto_move_unit import FLOW, SkippingOperaton, Vault, moving, running, stage, task, v1
from .test_migration_unit import CASE, MAIN, release

AT = datetime(2026, 12, 1, tzinfo=UTC)
READS = {
    "definitions_in",
    "generate_migration",
    "validate_migration",
    "find_instances",
    "activity_instances",
    "variable",
    "history_instances",
    "decision_history",
    "decision_id",
    "evaluate_decision",
}
"""What `impact` may call: reads, and `evaluate_decision`, which starts nothing."""


class Recording(SkippingOperaton):
    """MX-1 at Save agreement in Legal, BD - LOI done; every method called is recorded."""

    def __init__(self) -> None:
        super().__init__()
        self.called: list[str] = []

    def __getattribute__(self, name: str) -> Any:
        found = super().__getattribute__(name)
        if callable(found) and not name.startswith("_"):
            super().__getattribute__("called").append(name)
        return found


def above(amount: int) -> dict[str, Any]:
    return {"field": "ca_amount", "op": "gt", "value": amount}


def with_decision(amount: int) -> dict[str, Any]:
    """BD - LOI ends with a decision: above `amount`, Finance L3 checks the case."""
    doc = v1()
    stage(doc, "bd_loi")["tasks"].append(
        {
            "key": "ca_route",
            "name": "CA route",
            "branches": [
                {
                    "label": "Finance L3",
                    "when": above(amount),
                    "steps": [task("bd_l3_check", "Finance L3 check")],
                }
            ],
            "otherwise": [],
        }
    )
    return doc


def assess(
    operaton: Any, old: dict[str, Any], new: dict[str, Any], **rec: Any
) -> migration.Running:
    async def run() -> migration.Running:
        a, b = release(1, old), release(2, new)
        plans = await migration.Plans.between(operaton, a, b)
        return await migration._assess(
            operaton,
            plans,
            a,
            b,
            CASE,
            {"id": "p1", "definitionId": f"{MAIN}:1"},
            set(),
            asyncio.Semaphore(2),
            None,
            recheck.CaseRecords(**rec),
        )

    return asyncio.run(run())


CASE_12L = {"values": {"ca_amount": 1_200_000}, "done": {"bd_l3_check": [AT]}}


def test_a_changed_decision_the_case_passed_is_rechecked_without_a_write() -> None:
    operaton = Recording()
    found = assess(operaton, with_decision(1_000_000), with_decision(1_500_000), **CASE_12L)
    assert found.rechecks == [
        recheck.Recheck("decision", "ca_route", "bd_loi", "Finance L3", "Otherwise")
    ]
    assert set(operaton.called) <= READS, set(operaton.called) - READS
    out = migration._impact_out(migration.Impact(2, [migration.FromRelease(1, [found])]))
    assert out.releases[0].cases[0].rechecks[0].model_dump() == {
        "kind": "decision",
        "rule": "ca_route",
        "stage": "bd_loi",
        "was": "Finance L3",
        "now": "Otherwise",
    }


def test_an_unchanged_rule_or_one_deciding_the_same_is_not_rechecked() -> None:
    doc = with_decision(1_000_000)
    assert assess(SkippingOperaton(), doc, copy.deepcopy(doc), **CASE_12L).rechecks == []
    lower = with_decision(900_000)  # changed, but 12 L is above it too
    assert assess(SkippingOperaton(), doc, lower, **CASE_12L).rechecks == []


def test_a_skipped_step_says_whether_its_skip_if_would_run_it() -> None:
    new = v1()
    stage(new, "bd_loi")["tasks"].append(task("bd_fire_noc", "Fire NOC upload"))
    found = assess(SkippingOperaton(), v1(), new, values={"ca_amount": 1_200_000})
    assert [(s.task, s.would_run) for s in found.skipped] == [("bd_fire_noc", True)]
    stage(new, "bd_loi")["tasks"][-1]["skip_if"] = above(1_000_000)
    found = assess(SkippingOperaton(), v1(), new, values={"ca_amount": 1_200_000})
    assert [(s.task, s.would_run) for s in found.skipped] == [("bd_fire_noc", False)]


def test_an_approval_step_whose_rule_changed_is_rechecked() -> None:
    def doc(amount: int) -> dict[str, Any]:
        out = v1()
        stage(out, "finance")["tasks"][0]["approval"] = {
            "chain": [
                {"approver": {"department": "pe", "level": 1}},
                {"approver": {"department": "management", "level": 1}, "when": above(amount)},
            ]
        }
        return out

    old, new = doc(1_000_000), doc(1_500_000)
    [rule] = recheck.changed_rules(old, new, FLOW)
    assert rule.id == "fin_ca_entry#1"
    done = {"fin_ca_entry": [AT], "fin_ca_entry__appr_management_L1": [AT]}
    facts = recheck.Facts({"ca_amount": 1_200_000}, {"ca_amount": "number"}, {}, done=done)
    assert recheck.recheck(rule, facts) == recheck.Recheck(
        "approval", "fin_ca_entry#1", "finance", "Asked", "Not asked"
    )
    # its turn hasn't come yet: the new rule applies when it does
    assert recheck.recheck(rule, recheck.Facts({"ca_amount": 1_200_000}, {}, {})) is None


def with_table(approver: str) -> dict[str, Any]:
    doc = v1()
    doc["rules"] = {
        "ca_approver": {
            "name": "CA approver",
            "inputs": ["ca_amount"],
            "outputs": [{"key": "approver", "type": "group"}],
            "rows": [{"when": [{"op": "gt", "value": 0}], "then": {"approver": approver}}],
        }
    }
    stage(doc, "legal")["tasks"].insert(
        0, {"id": "legal_rule", "name": "Who approves", "rule": "ca_approver"}
    )
    return doc


class Tables:
    """The case's Legal stage ran the table's v1 decision; v2's would pick Management L1."""

    def __init__(self) -> None:
        self.evaluated: list[tuple[str, dict[str, Any]]] = []

    async def history_instances(self, code: str) -> list[dict[str, Any]]:
        return [
            {"id": "p1", "processDefinitionKey": "zm_pilot_local__store_launch"},
            {"id": "s1", "processDefinitionKey": "zm_pilot_local__store_launch__legal"},
        ]

    async def decision_history(self, instance: str) -> list[dict[str, Any]]:
        out = [{"variableName": "approver", "value": "legal__L2"}, {"variableName": ROW}]
        return [{"activityId": "legal_rule", "outputs": out}] if instance == "s1" else []

    async def decision_id(self, deployment: str, key: str) -> str:
        assert (deployment, key) == ("d2", "zm_pilot_local__rule__ca_approver")
        return "dec:2"

    async def evaluate_decision(self, id_: str, values: dict[str, Any]) -> list[dict[str, Any]]:
        self.evaluated.append((id_, values))
        return [{"approver": {"value": "management__L1"}, ROW: {"value": 0}}]


def test_a_changed_rule_table_shows_both_outputs() -> None:
    old, new = with_table("legal__L2"), with_table("management__L1")
    changed = recheck.changed_rules(old, new, FLOW)
    assert [(r.kind, r.id) for r in changed] == [("rule_table", "legal_rule")]
    operaton = Tables()
    found = asyncio.run(
        recheck.tables(operaton, release(2, new), FLOW, "MX-1", changed, {"ca_amount": 1})  # type: ignore[arg-type]
    )
    assert found == {"legal_rule": ("approver: legal__L2", "approver: management__L1")}
    assert operaton.evaluated == [("dec:2", {"ca_amount": 1})]
    facts = recheck.Facts({}, {}, {}, tables=found)
    assert recheck.recheck(changed[0], facts) == recheck.Recheck(
        "rule_table", "legal_rule", "legal", "approver: legal__L2", "approver: management__L1"
    )


def test_auto_move_leaves_a_case_with_a_recheck(monkeypatch: pytest.MonkeyPatch) -> None:
    held = running("MX-2")
    held.rechecks = [recheck.Recheck("decision", "ca_route", "bd_loi", "Finance L3", "Otherwise")]
    started = moving(monkeypatch, {1: [running("MX-1"), held]})
    ctx: Any = SimpleNamespace(db=Vault(active=3, older=[1]))
    assert asyncio.run(migration.auto_move(ctx)) == Counter(auto_moving=1)
    assert started == [(1, ["MX-1"], None)]


def test_a_rule_on_an_outcome_reads_the_submission_and_one_on_an_engine_variable_is_left() -> None:
    rule = recheck.Rule(
        "skip_if",
        "bd_send_legal",
        "bd_loi",
        {"outcome": {"task": "bd_upload_loi", "is": "reject"}},
        {},
    )
    at = {"bd_loi": {"bd_send_legal"}}  # the case is at the step: its rule let it run
    facts = recheck.Facts({"bd_upload_loi_outcome": "reject"}, {}, {}, at=at)
    assert recheck.recheck(rule, facts) == recheck.Recheck(
        "skip_if", "bd_send_legal", "bd_loi", "Runs", "Skipped"
    )
    # no record of the outcome, or a stage's result: nothing to say, nothing held back
    assert recheck.recheck(rule, recheck.Facts({}, {}, {}, at=at)) is None
    on_stage = recheck.Rule(
        "skip_if", "bd_send_legal", "bd_loi", {"stage": "legal", "is": "ok"}, {}
    )
    assert recheck.recheck(on_stage, recheck.Facts({}, {}, {}, at=at)) is None
