"""Issue 366: a move re-checks the rules a case already passed."""

import asyncio
import copy
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

from zm_api import migration, recheck
from zm_schema.rules import ROW

from .test_auto_move_unit import FLOW, SkippingOperaton, stage, task, v1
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
    assert rule.id == "fin_ca_entry__appr_management_L1"
    done = {"fin_ca_entry": [AT], "fin_ca_entry__appr_management_L1": [AT]}
    facts = recheck.Facts({"ca_amount": 1_200_000}, {"ca_amount": "number"}, {}, done=done)
    assert recheck.recheck(rule, facts) == recheck.Recheck(
        "approval", "fin_ca_entry__appr_management_L1", "finance", "Asked", "Not asked"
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


# --- review of #366: no guess without evidence, defaults for added or removed conditions ---------

T0, T1, T2 = (datetime(2026, 12, d, tzinfo=UTC) for d in (2, 3, 4))
TYPES = {"ca_amount": "currency"}


def facts(**kw: Any) -> recheck.Facts:
    return recheck.Facts(
        values=kw.get("values", {"ca_amount": 1_200_000}),
        types=TYPES,
        levels={},
        done=kw.get("done", {}),
        at=kw.get("at", {}),
        marks=kw.get("marks", {}),
    )


def test_nothing_is_rechecked_in_a_stage_its_run_if_skipped() -> None:
    [rule] = recheck.changed_rules(with_decision(1_500_000), with_decision(1_000_000), FLOW)
    assert recheck.recheck(rule, facts(marks={"bd_loi": "skipped"})) is None
    found = recheck.recheck(rule, facts(marks={"bd_loi": "done"}))
    assert found == recheck.Recheck("decision", "ca_route", "bd_loi", "Otherwise", "Finance L3")


def test_a_decision_whose_branch_leaves_no_record_is_left_unknown() -> None:
    def doc(amount: int) -> dict[str, Any]:
        out = with_decision(amount)
        [block] = [b for b in stage(out, "bd_loi")["tasks"] if "branches" in b]
        block["branches"][0]["steps"] = [{"id": "ca_table", "name": "CA table", "rule": "x"}]
        return out

    [rule] = recheck.changed_rules(doc(1_500_000), doc(1_000_000), FLOW)
    assert recheck.recheck(rule, facts(marks={"bd_loi": "done"})) is None


def test_a_condition_added_or_removed_is_compared_with_the_default() -> None:
    gated = v1()
    stage(gated, "finance")["run_if"] = above(1_500_000)
    [added] = recheck.changed_rules(v1(), gated, FLOW)
    assert (added.kind, added.id, added.body is not None) == ("run_if", "finance", True)
    # it ran with no condition; on 12 L the new one would skip it
    found = recheck.recheck(added, facts(marks={"finance": "done"}))
    assert found == recheck.Recheck("run_if", "finance", "finance", "Runs", "Skipped")
    [removed] = recheck.changed_rules(gated, v1(), FLOW)
    found = recheck.recheck(removed, facts(marks={"finance": "skipped"}))
    assert found == recheck.Recheck("run_if", "finance", "finance", "Skipped", "Runs")


def chain_doc(amount: int) -> dict[str, Any]:
    out = v1()
    stage(out, "finance")["tasks"][0]["approval"] = {
        "chain": [
            {"approver": {"department": "pe", "level": 1}},
            {"approver": {"department": "management", "level": 1}, "when": above(amount)},
        ]
    }
    return out


def test_an_approval_passed_while_its_stage_runs_is_rechecked() -> None:
    [rule] = recheck.changed_rules(chain_doc(1_500_000), chain_doc(1_000_000), FLOW)
    done = {"fin_ca_entry": [T0], "fin_ca_entry__appr_pe_L1": [T1]}
    later = facts(done=done, at={"finance": {"fin_supervisor"}})
    assert recheck.recheck(rule, later) == recheck.Recheck(
        "approval", "fin_ca_entry__appr_management_L1", "finance", "Not asked", "Asked"
    )
    earlier = facts(done=done | {}, at={"finance": {"fin_ca_entry__appr_pe_L1"}})
    assert recheck.recheck(rule, earlier) is None  # its turn hasn't come


def route_doc(amount: int) -> dict[str, Any]:
    out = v1()
    entry = stage(out, "finance")["tasks"][0]
    entry["route"] = [{"label": "Straight to admin", "to": "fin_admin", "when": above(amount)}]
    return out


def test_a_route_that_may_have_ended_the_stage_is_not_guessed() -> None:
    """Issue 495: `@end` leaves no record, so with no later step the way it went isn't known."""

    def ended(amount: int) -> dict[str, Any]:
        out = route_doc(amount)
        stage(out, "finance")["tasks"][0]["route"][0]["to"] = "@end"
        return out

    [rule] = recheck.changed_rules(ended(1_500_000), ended(1_000_000), FLOW)
    done = {"fin_ca_entry": [T0]}
    assert recheck.recheck(rule, facts(done=done, marks={"finance": "done"})) is None
    done["fin_supervisor"] = [T1]
    found = recheck.recheck(rule, facts(done=done, marks={"finance": "done"}))
    assert found is not None and found.was == "Next step"


def test_a_route_target_reached_the_default_way_is_not_the_route() -> None:
    [rule] = recheck.changed_rules(route_doc(1_500_000), route_doc(1_000_000), FLOW)
    default_way = {"fin_ca_entry": [T0], "fin_supervisor": [T1], "fin_admin": [T2]}
    found = recheck.recheck(rule, facts(done=default_way, marks={"finance": "done"}))
    assert found == recheck.Recheck(
        "route", "fin_ca_entry", "finance", "Next step", "Straight to admin"
    )
    jumped = {"fin_ca_entry": [T0], "fin_admin": [T2]}
    assert recheck.recheck(rule, facts(done=jumped, marks={"finance": "done"})) is None


def test_would_run_reads_the_branch_holding_the_step() -> None:
    doc = with_decision(1_500_000)
    assert not recheck.would_run(doc, FLOW, "bd_loi", "bd_l3_check", facts())
    assert recheck.would_run(doc, FLOW, "bd_loi", "bd_l3_check", facts(values={"ca_amount": 2e6}))


def test_a_table_is_read_at_its_latest_run_and_evaluated_once() -> None:
    recheck._EVALUATED.clear()

    class Tables:
        evaluated = 0

        async def history_instances(self, code: str) -> list[dict[str, Any]]:
            return [
                {"id": "a", "processDefinitionKey": "p__finance"},
                {"id": "b", "processDefinitionKey": "p__finance"},
            ]

        async def decision_history(self, instance: str) -> list[dict[str, Any]]:
            old = {
                "activityId": "t",
                "evaluationTime": "2026-12-01T00:00:00",
                "outputs": [{"variableName": "who", "value": "old"}],
            }
            new = {
                "activityId": "t",
                "evaluationTime": "2026-12-03T00:00:00",
                "outputs": [{"variableName": "who", "value": "latest"}],
            }
            return [new] if instance == "a" else [old]

        async def decision_id(self, deployment: str, key: str) -> str:
            return "d1"

        async def evaluate_decision(self, decision: str, values: Any) -> list[dict[str, Any]]:
            Tables.evaluated += 1
            return [{"who": {"value": "latest"}}]

    rule = recheck.Rule("rule_table", "t", "finance", {"inputs": ["ca_amount"]}, {"rule": "x"})
    new = SimpleNamespace(process_keys={FLOW: f"p__{FLOW}"}, deployment_id="dep", workflow={})
    for _ in range(2):
        got = asyncio.run(recheck.tables(Tables(), new, FLOW, "MX-1", [rule], {"ca_amount": 1}))  # type: ignore[arg-type]
        assert got == {"t": ("who: latest", "who: latest")}
    assert Tables.evaluated == 1


def test_a_watch_or_cleanup_step_never_reached_is_not_rechecked() -> None:
    """Greptile on #380: a stage finishing doesn't pass the step a watch adds, nor its cleanup:
    a changed skip_if there is rechecked only once that path ran."""

    def doc(amount: int) -> dict[str, Any]:
        out = v1()
        s = stage(out, "finance")
        added = {"id": "w_step", "name": "Watch step", "skip_if": above(amount)}
        s["watch"] = [{"then": {"add_step": added}}]
        s["cleanup"] = [
            {"id": "c_one", "name": "Undo CA"},
            {"id": "c_two", "name": "Close CA", "skip_if": above(amount)},
        ]
        return out

    # on 12 L, v1 skips both (above 10 L) and v2 wouldn't (above 15 L)
    rules = {r.id: r for r in recheck.changed_rules(doc(1_000_000), doc(1_500_000), FLOW)}
    assert set(rules) == {"w_step", "c_two"}
    finished = facts(marks={"finance": "done"})
    assert recheck.recheck(rules["w_step"], finished) is None
    assert recheck.recheck(rules["c_two"], finished) is None
    # the cleanup ran (its first step is done) and skipped its second: that was decided
    cleaned = facts(marks={"finance": "done"}, done={"c_one": [AT]})
    found = recheck.recheck(rules["c_two"], cleaned)
    assert found == recheck.Recheck("skip_if", "c_two", "finance", "Skipped", "Runs")


def test_only_the_chosen_buttons_routes_are_rechecked() -> None:
    """Issue 496: Positive goes to Save agreement, or by rule to the change request."""

    def doc(amount: int) -> dict[str, Any]:
        out = v1()
        [verdict] = [t for t in stage(out, "legal")["tasks"] if t.get("id") == "legal_dd_verdict"]
        verdict["route"] = [
            {
                "when": above(amount),
                "to": "legal_change_request",
                "label": "Costly",
                "outcome": "positive",
            }
        ]
        return out

    def said(outcome: str | None, went_to: str, was: int, now: int) -> recheck.Recheck | None:
        [rule] = recheck.changed_rules(doc(was), doc(now), FLOW)
        picked = {} if outcome is None else {"legal_dd_verdict_outcome": outcome}
        done = {"legal_dd_verdict": [T0], went_to: [T1]}
        return recheck.recheck(rule, facts(values={"ca_amount": 1_200_000, **picked}, done=done))

    high, low = 1_500_000, 1_000_000
    found = said("positive", "legal_agreement", high, low)
    assert found is not None and (found.was, found.now) == ("Positive", "Costly")
    found = said("positive", "legal_change_request", low, high)
    assert found is not None and (found.was, found.now) == ("Costly", "Positive")
    assert said("negative", "legal_change_request", low, high) is None
    assert said(None, "legal_agreement", high, low) is None


def test_a_table_that_collects_shows_every_row_that_matched() -> None:
    """Issue 557: the engine's history lists one output per row, told apart by `ruleOrder`."""
    recheck._EVALUATED.clear()

    class Tables:
        async def history_instances(self, code: str) -> list[dict[str, Any]]:
            return [{"id": "a", "processDefinitionKey": "p__finance"}]

        async def decision_history(self, instance: str) -> list[dict[str, Any]]:
            out = [
                {"ruleOrder": n, "variableName": k, "value": v}
                for n, row in ((2, {"paper": "noc", ROW: 3}), (1, {"paper": "fssai", ROW: 1}))
                for k, v in row.items()
            ]
            return [{"activityId": "t", "evaluationTime": "2026-12-01", "outputs": out}]

        async def decision_id(self, deployment: str, key: str) -> str:
            return "d1"

        async def evaluate_decision(self, decision: str, values: Any) -> list[dict[str, Any]]:
            return []

    rule = recheck.Rule("rule_table", "t", "finance", {"inputs": ["ca_amount"]}, {"rule": "x"})
    new = SimpleNamespace(process_keys={FLOW: f"p__{FLOW}"}, deployment_id="dep", workflow={})
    got = asyncio.run(recheck.tables(Tables(), new, FLOW, "MX-1", [rule], {"ca_amount": 1}))  # type: ignore[arg-type]
    assert got == {"t": ("paper: fssai; paper: noc", "No row")}
