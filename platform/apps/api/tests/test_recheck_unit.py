"""Issue 366: a move re-checks the rules a case already passed."""

import asyncio
import copy
import uuid
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from zm_api import migration, org_moves, recheck, tasks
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
    operaton: Any,
    old: dict[str, Any],
    new: dict[str, Any],
    org: Any = (),
    forms: Any = None,
    earlier: Any = None,
    **rec: Any,
) -> migration.Running:
    async def run() -> migration.Running:
        a, b = release(1, old), replace(release(2, new), forms=forms or {})
        plans = await migration.Plans.between(operaton, a, b)
        return await migration._assess(
            operaton,
            plans,
            a,
            b,
            replace(CASE, started_version=0) if earlier else CASE,
            {"id": "p1", "definitionId": f"{MAIN}:1"},
            set(),
            asyncio.Semaphore(2),
            None,
            recheck.CaseRecords(**rec, sent=sent(rec.get("done", {}), rec.get("values", {}))),
            org,
            earlier,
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
TYPES = {"ca_amount": "currency", "city": "text"}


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


# --- issue 691: an approval added to a step the case already finished ----------------------------

STEP = "legal_dd_checklist"
"""Legal's first step; `SkippingOperaton`'s case is past it, at `legal_agreement`."""
PAST = {"legal": {"legal_agreement"}}
WHY = "finished Fill DD checklist before the {} approval was added"


def by(department: str, level: int, **link: Any) -> dict[str, Any]:
    return {"approver": {"department": department, "level": level}, **link}


def asks(*chain: dict[str, Any]) -> dict[str, Any]:
    """The template with this approval chain on `STEP` (none: no approval), Legal up to L3."""
    out = v1()
    [legal] = [d for d in out["org"]["departments"] if d["key"] == "legal"]
    legal["levels"].append({**legal["levels"][-1], "n": 3, "name": "Head"})
    if chain:
        [t] = [t for t in stage(out, "legal")["tasks"] if t["id"] == STEP]
        t["approval"] = {"chain": list(chain)}
    return out


def appr(who: str) -> str:
    return f"{STEP}__appr_{who}"


def sent(
    done: dict[str, list[datetime]], values: dict[str, Any], **kw: Any
) -> dict[str, list[recheck.Sent]]:
    """`done` as the records hold it. `said`: a step's outcome each time, else its latest; `on`:
    the release it was sent on, else v1."""
    said, on = kw.get("said", {}), kw.get("on", {})
    return {
        k: [
            recheck.Sent(t, o, on.get(k, 1))
            for t, o in zip(at, said.get(k, [values.get(f"{k}_outcome")] * len(at)), strict=True)
        ]
        for k, at in done.items()
    }


def missing(old: dict[str, Any], new: dict[str, Any], **kw: Any) -> list[tuple[str, str]]:
    """Each approval a case on v1 (`runs`) misses, by approver, with the reason. `moves`: the org
    moves by release."""
    kw = {"at": PAST, "marks": {"legal": "in progress"}, "runs": 1, "moves": [], **kw}
    f = facts(**kw)
    f.sent = sent(f.done, f.values, said=kw.get("said", {}), on=kw.get("on", {}))
    f.on, f.moves = kw["runs"], kw["moves"]
    for name in ("due", "beside", "again"):
        setattr(f, name, kw.get(name, set()))
    moved = org_moves.since(f.moves, f.on)
    found = [recheck.recheck(r, f) for r in recheck.changed_rules(old, new, FLOW, moved)]
    return [(x.rule.removeprefix(appr("")), x.why) for x in found if x is not None]


def test_a_first_approval_or_another_approver_on_a_finished_step_is_missing() -> None:
    done = {STEP: [T0]}
    expected = [("legal_L2", WHY.format("Legal L2"))]
    assert missing(asks(), asks(by("legal", 2)), done=done) == expected
    # its stage finished too
    marks = {"legal": "done"}
    assert missing(asks(), asks(by("legal", 2)), done=done, at={}, marks=marks) == expected
    old, new = asks(by("legal", 1)), asks(by("legal", 1), by("legal", 2))
    given = {**done, appr("legal_L1"): [T1]}
    assert missing(old, new, done=given) == expected
    # one put before the approval the case waits at is passed by as well
    first = asks(by("pe", 2), by("legal", 1))
    waits = {"legal": {appr("legal_L1")}}
    assert missing(old, first, done=done, at=waits) == [
        ("pe_L2", WHY.format("Project estimation L2"))
    ]
    # the step's own name for it
    named = asks(by("legal", 2, name="CFO approval"))
    [(_, why)] = missing(asks(), named, done=done)
    assert why == "finished Fill DD checklist before the CFO approval was added"


def test_an_approval_the_new_flow_still_asks_is_not_missing() -> None:
    old, new = asks(by("legal", 1)), asks(by("legal", 1), by("legal", 2))
    assert missing(old, new) == []  # the step wasn't done
    for here in (STEP, appr("legal_L1"), f"{appr('legal_L1')}#multiInstanceBody"):
        assert missing(old, new, done={STEP: [T0]}, at={"legal": {here}}) == []
    # sent back: to an earlier step of the stage, in a block or out of it, or to an earlier stage
    for doc in (old, new):
        steps = stage(doc, "legal")["tasks"]
        [own] = [t for t in steps if t["id"] == STEP]
        lanes = [[own], [task("legal_kyc", "KYC check")]]
        steps[0:1] = [task("legal_open", "Open file"), {"key": "both", "lanes": lanes}]
    done = {STEP: [T0], appr("legal_L1"): [T1]}
    assert missing(old, new, done=done, at={"legal": {"legal_open"}}) == []
    assert missing(old, new, done=done, at={"bd_loi": {"bd_upload_loi"}}, marks={}) == []
    # the engine goes on to Legal again, though its mark says done
    back = {"at": {"bd_loi": {"bd_upload_loi"}}, "marks": {"legal": "done"}}
    assert missing(old, new, done=done, **back, again={"legal"}) == []
    assert missing(old, new, done=done, **back) != []
    # at what the step waits for or asks first, before it or before an approval's condition
    for here in (f"{STEP}__after", f"{STEP}__ask0_city", f"{STEP}__ask2_ca_amount"):
        assert missing(old, new, done={STEP: [T0]}, at={"legal": {here}}) == []
    # beside it in the other lane, or past both: it doesn't come again
    assert missing(old, new, done=done, at={"legal": {"legal_kyc"}}) != []
    assert missing(old, new, done=done) != []


def test_a_case_sent_back_to_the_decision_before_the_step_reaches_it_again() -> None:
    def branch(*chain: dict[str, Any]) -> dict[str, Any]:
        out = asks(*chain)
        steps = stage(out, "legal")["tasks"]
        ways = [{"label": "Big", "when": above(1), "steps": [steps[0]]}]
        steps[0:1] = [{"key": "size", "name": "Size", "branches": ways, "otherwise": []}]
        return out

    old, new, done = branch(), branch(by("legal", 2)), {STEP: [T0]}
    assert missing(old, new, done=done, at={"legal": {"size__ask0_ca_amount"}}) == []
    assert missing(old, new, done=done) != []


def test_a_step_its_stage_does_not_wait_for_is_seen_beside_it() -> None:
    """Issue 507: it is open in the case's main process, whatever its stage does."""
    old, new = asks(by("legal", 1)), asks(by("legal", 1), by("legal", 2))
    done = {STEP: [T0], appr("legal_L1"): [T1]}
    assert missing(old, new, done={STEP: [T0]}, beside={appr("legal_L1")}) == []
    for doc in (old, new):  # one before the step, still open, doesn't lead to it again
        stage(doc, "legal")["tasks"].insert(0, task("legal_side", "Collect papers"))
    assert missing(old, new, done=done, beside={"legal_side"}) != []


def test_an_approval_the_flow_would_not_have_reached_is_not_missing() -> None:
    old, new = asks(by("legal", 1)), asks(by("legal", 1), by("legal", 2))
    done = {STEP: [T0], appr("legal_L1"): [T1]}
    for said in ("reject", "send_back"):
        values = {f"{appr('legal_L1')}_outcome": said}
        assert missing(old, new, done=done, values=values) == []
    # what was said of earlier answers doesn't count
    again = {STEP: [T0, T2], appr("legal_L1"): [T1]}
    assert missing(old, new, done=again, values=values) != []

    def verdict(*chain: dict[str, Any]) -> dict[str, Any]:
        """Two buttons, one of which leads away, and a route."""
        out = asks(*chain)
        [t] = [t for t in stage(out, "legal")["tasks"] if t["id"] == STEP]
        t["outcomes"] = [
            {"id": "ok", "label": "OK", "to": None},
            {"id": "ask", "label": "Ask", "to": "legal_change_request"},
        ]
        t["route"] = [
            {"label": "Big", "outcome": "ok", "to": "legal_agreement", "when": above(1_500_000)}
        ]
        return out

    old, new = verdict(), verdict(by("legal", 2))
    for said, amount, count in (("ok", 1, 1), ("ask", 1, 0), ("ok", 2_000_000, 0)):
        values = {f"{STEP}_outcome": said, "ca_amount": amount}
        assert len(missing(old, new, done={STEP: [T0]}, values=values)) == count


def test_a_condition_decides_whether_an_added_approval_is_missing() -> None:
    old, done = asks(), {STEP: [T0]}
    high, low = (asks(by("legal", 2, when=above(n))) for n in (1_500_000, 1_000_000))
    assert missing(old, high, done=done) == []  # 12 L isn't above 15 L
    assert missing(old, low, done=done) == [("legal_L2", WHY.format("Legal L2"))]
    # a detail still to come can't turn it
    west = {"all": [{"field": "city", "op": "eq", "value": "Pune"}, above(1)]}
    here = {"values": {"city": "Delhi"}, "due": {"ca_amount"}}
    assert missing(old, asks(by("legal", 2, when=west)), done=done, **here) == []
    either = asks(by("legal", 2, when={"any": west["all"]}))
    assert missing(old, either, done=done, **here | {"values": {"city": "Pune"}}) == [
        ("legal_L2", WHY.format("Legal L2"))
    ]
    # it can't be read: the amount is still to come, or it asks about a stage's result
    later = f"{WHY.format('Legal L2')}, and whether it is needed can't be told yet"
    assert missing(old, high, done=done, values={}, due={"ca_amount"}) == [("legal_L2", later)]
    assert missing(old, high, done=done, values={}) == []  # an optional field, left empty
    result = asks(by("legal", 2, when={"stage": "finance", "is": "rejected"}))
    assert missing(old, result, done=done) == [("legal_L2", later)]


def test_the_same_or_a_higher_level_of_the_department_covers_an_added_approval() -> None:
    def left(had: list[Any], now: list[Any], given: dict[str, Any], **kw: Any) -> list[str]:
        done = {STEP: [T0], **{appr(k): v for k, v in given.items()}}
        return [who for who, _ in missing(asks(*had), asks(*now), done=done, **kw)]

    l1, l2, l3 = (by("legal", n) for n in (1, 2, 3))
    assert left([l3], [l2, l3], {"legal_L3": [T1]}) == []
    assert left([l3], [l2], {"legal_L3": [T1]}) == []
    assert left([l1], [l2], {"legal_L1": [T1]}) == ["legal_L2"]  # replaced by a senior
    assert left([by("pe", 2)], [l1], {"pe_L2": [T1]}) == ["legal_L1"]
    # the case waits at it: it is given before the case goes on
    waits = {"legal": {appr("legal_L3")}}
    assert left([l3], [l2, l3], {}, at=waits) == []
    # its condition was false then, so nobody approved
    assert left([{**l3, "when": above(1)}], [l2, {**l3, "when": above(1)}], {}) == ["legal_L2"]
    # one approval isn't two; the same approver's second step keeps its own when others come first
    two = {**l2, "mode": "all", "of": 2}
    assert left([l3], [two, l3], {"legal_L3": [T1]}) == ["legal_L2"]
    assert left([{**l3, "mode": "all", "of": 2}], [two], {"legal_L3": [T1, T2]}) == []
    assert left([l3], [two, l3], {}, at=waits) == ["legal_L2"]  # nor will it be
    given = {"legal_L1": [T1], "legal_L1_1": [T2]}
    assert left([l1, l1], [by("pe", 2), l1, l1], given) == ["pe_L2"]
    assert left([l1], [l1, l1], {"legal_L1": [T1]}) == ["legal_L1_1"]
    # a region's approver stands for the level, not for another region's
    west = {"approver": {"department": "legal", "level": 2, "region_from": "city"}}
    assert left([west], [l1], {"legal_L2_r_city": [T1]}) == []
    assert left([l2], [west], {"legal_L2": [T1]}) == ["legal_L2_r_city"]
    # an approver who is no level of a department stands for themselves only
    lead = {"approver": {"role": "lead"}}
    old, new = asks(lead), asks(lead, lead)
    for doc in (old, new):
        doc["org"]["roles"] = [{"key": "lead", "name": "Project lead"}]
    [(who, _)] = missing(old, new, done={STEP: [T0], appr("role_lead"): [T1]})
    assert who == "role_lead_1"


def test_only_an_approval_of_the_answers_as_they_are_now_covers_one() -> None:
    old, new = asks(by("legal", 3)), asks(by("legal", 2))
    stale = {STEP: [T0, T2], appr("legal_L3"): [T1]}
    assert missing(old, new, done=stale) == [("legal_L2", WHY.format("Legal L2"))]


def test_renumbered_levels_are_not_missing_approvals() -> None:
    old, new = asks(by("legal", 2)), asks(by("legal", 3))
    done = {STEP: [T0], appr("legal_L2"): [T1]}
    up = [(2, {("legal", 2): ("legal", 3)})]
    assert missing(old, new, done=done) != []
    assert missing(old, new, done=done, moves=up) == []
    # its condition was false then: the renumbered step isn't an added one
    old, new = (asks(by("legal", n, when=above(1))) for n in (2, 3))
    assert missing(old, new, done={STEP: [T0]}, moves=up) == []
    # a new senior took the number of the one who approved
    same = asks(by("legal", 3))
    approved, down = {STEP: [T0], appr("legal_L3"): [T1]}, [(2, {("legal", 3): ("legal", 2)})]
    assert missing(same, same, done=approved) == []
    assert missing(same, same, done=approved, moves=down) == [("legal_L3", WHY.format("Legal L3"))]
    plans = [(2, {("bd", 2): ("legal", 1)}), (3, {("legal", 1): ("legal", 2)}), (4, {})]
    assert org_moves.since(plans, 1) == {("bd", 2): ("legal", 2), ("legal", 1): ("legal", 2)}
    assert org_moves.since(plans, 2) == {("legal", 1): ("legal", 2)}


def test_an_approval_that_now_needs_more_people_is_missing_too() -> None:
    def many(k: int, of: int, level: int = 2) -> dict[str, Any]:
        mode = {"mode": "all", "of": of} if k == of else {"mode": "at_least", "k": k, "of": of}
        return by("legal", level, **mode)

    one, l2, l3 = by("legal", 2), appr("legal_L2"), appr("legal_L3")
    why = "finished Fill DD checklist before the Legal L2 approval needed {} people"

    def found(had: Any, now: Any, given: int = 0, at: Any = PAST, **kw: Any) -> Any:
        done = kw.pop("done", {STEP: [T0], l2: [T1] * given})
        return missing(asks(*had), asks(*now), done=done, at=at, **kw)

    three, two = [("legal_L2", why.format(3))], [("legal_L2", why.format(2))]
    assert found([one], [many(3, 3)], 1) == three
    assert found([one], [many(2, 3)], 1) == two
    assert found([many(2, 2)], [many(3, 3)], 2) == three
    assert found([many(2, 3)], [many(3, 3)], 2) == three
    assert found([many(2, 3)], [many(3, 3)], 3) == []  # the third came in as well
    assert found([many(3, 3)], [one], 3) == found([many(2, 2)], [many(2, 3)], 2) == []  # not more
    # it waits at the approval: the engine opens no more places there than it had
    here = {"legal": {l2}}
    assert found([many(2, 2)], [many(3, 3)], at=here) == three
    assert found([many(2, 2)], [many(3, 3)], 1, at=here) == three
    assert found([one], [many(3, 3)], at=here) == three
    assert found([many(2, 3)], [many(3, 3)], 1, at=here) == []  # its three places are open
    # before the approval, or refused: the new flow asks all of them
    assert found([one], [many(3, 3)], at={"legal": {STEP}}) == []
    assert found([one], [many(3, 3)], done={STEP: [T0], l2: [T1]}, said={l2: ["reject"]}) == []
    # a senior's counts as one of them, the added senior's own as ever
    both = {STEP: [T0], l2: [T1], l3: [T2]}
    assert found([one, by("legal", 3)], [many(2, 2), by("legal", 3)], done=both) == []
    # its condition: false, or to come
    big = {"when": above(1)}
    was, now = {**one, **big}, {**many(3, 3), **big}
    assert found([was], [now], 1, values={"ca_amount": 0}) == []
    [(_, late)] = found([was], [now], 1, values={}, due={"ca_amount"})
    assert late == f"{why.format(3)}, and whether it is needed can't be told yet"
    # renumbered on the way
    up = [(2, {("legal", 2): ("legal", 3)})]
    [(who, _)] = found([one], [many(3, 3, level=3)], 1, moves=up)
    assert who == "legal_L3"
    assert found([one], [by("legal", 3)], 1, moves=up) == []


def test_a_bigger_approval_says_how_many_it_had_and_needs() -> None:
    old, new = asks(by("legal", 2)), asks(by("legal", 2, mode="all", of=3))
    done = {STEP: [T0], appr("legal_L2"): [T1]}
    [found] = assess(SkippingOperaton(), old, new, done=done).rechecks
    assert (found.was, found.now) == ("1 approval", "3 approvals")


def test_a_bigger_approval_with_another_condition_is_read_both_ways() -> None:
    def found(then: int, now: int, *asked: str, **values: Any) -> list[tuple[str, str]]:
        """The approval above `then`, of three people above `now`, on a 12 lakh site."""
        old = asks(by("legal", 2, when=above(then)))
        new = asks(by("legal", 2, when=above(now), mode="all", of=3))
        done = {STEP: [T0], **{appr(k): [T1] for k in asked}}
        rec = {"values": {"ca_amount": 1_200_000, **values}, "done": done}
        return [(x.was, x.now) for x in assess(SkippingOperaton(), old, new, **rec).rechecks]

    assert found(1_000_000, 1_500_000, "legal_L2") == [("Asked", "Not asked")]
    assert found(1_000_000, 1_100_000, "legal_L2") == [("1 approval", "3 approvals")]
    assert found(1_500_000, 1_000_000) == [("Not asked", "Asked")]
    assert found(1_500_000, 1_400_000) == []
    # the same condition, false when the case passed it: it never had one approval
    assert found(1_000_000, 1_000_000) == [("Not asked", "Asked")]


def test_a_site_at_a_level_whose_number_a_new_senior_took_misses_the_senior() -> None:
    """The old L3 is L2 now and still holds the step: the new L3 would never be asked."""
    down, same = [(2, {("legal", 3): ("legal", 2)})], asks(by("legal", 3))
    here = {"legal": {appr("legal_L3")}}
    found = missing(same, same, done={STEP: [T0]}, at=here, moves=down)
    assert found == [("legal_L3", WHY.format("Legal L3"))]


def test_an_approval_given_on_an_earlier_release_still_covers_one() -> None:
    """v1 asked L3, who approved; v2 asks L2, v3 L1 too. The case is on v2."""
    old, new = asks(by("legal", 2)), asks(by("legal", 1), by("legal", 2))
    done = {STEP: [T0], appr("legal_L3"): [T1]}
    assert missing(old, new, done=done, runs=2) == []
    # v2 made that L3 an L1; v3 asks a new L2 on a step v2 asked nobody on
    down = [(2, {("legal", 3): ("legal", 1)})]
    assert missing(asks(), asks(by("legal", 1)), done=done, runs=2, moves=down) == []
    assert missing(asks(), asks(by("legal", 2)), done=done, runs=2, moves=down) != []


def test_in_a_for_each_every_item_done_needs_the_added_approval() -> None:
    def each(*chain: dict[str, Any]) -> dict[str, Any]:
        out = asks(*chain)
        steps = stage(out, "legal")["tasks"]
        steps[0:1] = [{"key": "each", "for_each": "shops", "steps": [steps[0]]}]
        return out

    new = each(by("legal", 2))
    done = {STEP: [T0]}
    assert missing(each(), new, done=done) != []
    assert missing(each(), new, done=done, at={"legal": {STEP}}) != []  # another item is at it
    assert missing(each(), new, at={"legal": {STEP}}) == []  # none is done
    two = {STEP: [T0, T1], appr("legal_L3"): [T1]}
    assert missing(each(by("legal", 3)), new, done=two) != []  # approved for one of two items
    two[appr("legal_L3")] = [T1, T2]
    assert missing(each(by("legal", 3)), new, done=two) == []
    # an item sent back takes no approval until it is sent again
    said = {appr("legal_L3"): ["send_back"]}
    once = {STEP: [T0], appr("legal_L3"): [T1]}
    at = {"legal": {STEP}}
    assert missing(each(by("legal", 3)), new, done=once, said=said, at=at) == []
    # each item needs all of them
    pair = each(by("legal", 3, mode="all", of=2))
    assert missing(each(by("legal", 3)), pair, done=two) != []
    two[appr("legal_L3")] = [T1, T1, T2, T2]
    assert missing(each(by("legal", 3)), pair, done=two) == []
    # nor does one whose button leads away
    old = each()
    for doc in (old, new):
        [block] = [x for x in stage(doc, "legal")["tasks"] if "for_each" in x]
        block["steps"][0]["outcomes"] = [
            {"id": "ok", "label": "OK", "to": None},
            {"id": "ask", "label": "Ask", "to": "legal_change_request"},
        ]
    both = {STEP: [T0, T1]}
    assert missing(old, new, done=both, said={STEP: ["ask", "ask"]}) == []
    assert missing(old, new, done=both, said={STEP: ["ask", "ok"]}) != []


# --- issue 844: what lacks it, each time the step was done ---


def lacking(old: dict[str, Any], new: dict[str, Any], *said: Any, **kw: Any) -> Any:
    """The verdict on the one approval `new` adds or changes. `said`: (step, item, time, outcome,
    release, answers) of each submission, the last ones optional."""
    log: dict[str, list[recheck.Sent]] = {}
    for step, item, at, *rest in said:
        outcome, on, values = (*rest, *(None, 1, None)[len(rest) :])
        log.setdefault(step, []).append(
            recheck.Sent(at, outcome, on, uuid.uuid5(uuid.NAMESPACE_X500, str(item)), item, values)
        )
    f = facts(**{"at": PAST, "marks": {"legal": "in progress"}, **kw.pop("facts", {})})
    f.sent, f.done = log, {k: [x.at for x in xs] for k, xs in log.items()}
    f.on = 1
    for name, value in kw.items():
        setattr(f, name, value)
    [rule] = [r for r in recheck.changed_rules(old, new, FLOW) if r.kind == "approval"]
    found = recheck.verdict(rule, f)
    return found.state, [(r.item, r.need, r.sure) for r in found.runs]


def each(over: str, *chain: dict[str, Any]) -> dict[str, Any]:
    """`asks`, with the step done for each item of the list `over`."""
    out = asks(*chain)
    steps = stage(out, "legal")["tasks"]
    steps[0:1] = [{"key": "each", "for_each": over, "steps": [steps[0]]}]
    return out


@pytest.mark.parametrize("over", ["shops", "vendors"])
def test_only_the_items_that_missed_the_approval_lack_it(over: str) -> None:
    old, new = each(over), each(over, by("legal", 2))
    l2 = appr("legal_L2")
    done = [(STEP, "a", T0), (STEP, "b", T0), (STEP, "c", T0)]
    assert lacking(old, new, *done) == ("missing", [(i, 1, True) for i in "abc"])
    # b was asked by the normal flow meanwhile, and c is at the approval, or at the step again
    given = (l2, "b", T1, "approve", 2)
    assert lacking(old, new, *done, given, busy={STEP: {"c"}}) == ("missing", [("a", 1, True)])
    # an item sent again lacks what was said of its earlier answers
    again = [*done[1:2], given, (STEP, "b", T2)]
    assert lacking(old, new, *again) == ("missing", [("b", 1, True)])
    # one that was refused goes back by itself
    refused = (l2, "b", T1, "send_back", 2)
    assert lacking(old, new, done[1], refused) == ("covered", [])
    # each needs as many as the release says
    two = each(over, by("legal", 2, mode="all", of=2))
    left = [("a", 2, True), ("b", 1, True)]
    assert lacking(old, two, done[0], done[1], given) == ("missing", left)


def test_an_items_own_answers_decide_whether_it_lacks_it() -> None:
    """The case's latest amount is the last item's."""
    old, new = each("shops"), each("shops", by("legal", 2, when=above(10)))
    sent = [(STEP, i, T0, None, 1, {"ca_amount": n}) for i, n in (("a", 50), ("b", 5))]
    here = {"facts": {"values": {"ca_amount": 5}}}
    assert lacking(old, new, *sent, **here) == ("missing", [("a", 1, True)])
    # so with a condition that changed: a was asked, b wasn't
    old = each("shops", by("legal", 2, when=above(10)))
    new = each("shops", by("legal", 2, when=above(1)))
    asked = (appr("legal_L2"), "a", T1, "approve", 1)
    assert lacking(old, new, *sent, asked, **here) == ("missing", [("b", 1, True)])


def test_an_approval_whose_condition_now_asks_it_is_missing_too() -> None:
    old, new = (asks(by("legal", 2, when=above(n))) for n in (2_000_000, 1_000_000))
    sent = (STEP, None, T0)
    assert lacking(old, new, sent) == ("missing", [(None, 1, True)])
    assert lacking(old, new, sent, facts={"values": {"ca_amount": 5}}) == ("no", [])
    late = {"facts": {"values": {}}, "due": {"ca_amount"}}
    assert lacking(old, new, sent, **late) == ("missing", [(None, 1, False)])
    given = (appr("legal_L2"), None, T1, "approve", 2)
    assert lacking(old, new, sent, given) == ("covered", [])


def test_a_decision_since_the_approval_was_added_is_for_its_own_step_only() -> None:
    old, new = asks(), asks(by("legal", 2))
    sent = (STEP, None, T0)
    for on, state in ((1, "covered"), (2, "missing")):  # v1's L3 is senior enough for L2
        senior = (appr("legal_L3"), None, T1, "approve", on)
        assert lacking(old, new, sent, senior)[0] == state
    # every kind of approver: its own step's decision counts
    for who in (
        {"role": "lead"},
        {"from_field": "city"},
        {"manager_of": "initiator"},
        {"relative": "initiator", "up": 1},
        {"department": "legal", "level": 2, "region_from": "city"},
    ):
        now = asks({"approver": who})
        now["org"]["roles"] = [{"key": "lead", "name": "Project lead"}]
        [rule] = [r for r in recheck.changed_rules(old, now, FLOW) if r.kind == "approval"]
        assert lacking(old, now, sent) == ("missing", [(None, 1, True)]), who
        own = (rule.id, None, T1, "approve", 2)
        assert lacking(old, now, sent, own) == ("covered", []), who


def test_the_flow_asks_it_itself_or_went_another_way() -> None:
    old, new = asks(by("legal", 1)), asks(by("legal", 1), by("legal", 2))
    sent, l1, l2 = (STEP, None, T0), appr("legal_L1"), appr("legal_L2")
    assert lacking(old, new)[0] == "before"
    assert lacking(old, new, sent, facts={"at": {"legal": {l1}}})[0] == "before"
    assert lacking(old, new, sent, facts={"at": {"legal": {l2}}}) == ("asked", [])
    assert lacking(old, new, sent, (l1, None, T1, "reject", 1))[0] == "away"
    # open for fewer people than it needs now: what it will lack is told already
    old, new = asks(by("legal", 2)), asks(by("legal", 2, mode="all", of=3))
    at = {"at": {"legal": {l2}}}
    assert lacking(old, new, sent, facts=at) == ("asked", [(None, 2, True)])


def test_an_approval_added_to_a_stage_done_before_the_import_is_its_own_question() -> None:
    old, new = asks(), asks(by("legal", 2))
    past = {"at": {}, "marks": {"legal": "done"}}
    assert lacking(old, new, facts=past)[0] == "before"
    assert lacking(old, new, facts=past, imported={"legal"}) == ("missing", [(None, 1, True)])
    # those given since count, or two people could never complete it
    both = asks(by("legal", 2, mode="all", of=2))
    given = [(appr("legal_L2"), None, t, "approve", 2) for t in (T0, T1)]
    for n, lacks in ((1, ("missing", [(None, 1, True)])), (2, ("covered", []))):
        assert lacking(old, both, *given[:n], facts=past, imported={"legal"}) == lacks
    # nor for a step done for each entry of a list: none of its entries is known here
    each = [copy.deepcopy(d) for d in (old, both)]
    for doc in each:
        steps = stage(doc, "legal")["tasks"]
        steps[0:1] = [{"key": "each", "for_each": "shops", "steps": [steps[0]]}]
    for n, lacks in enumerate((2, 1, 0)):
        want = ("missing", [(None, lacks, True)]) if lacks else ("covered", [])
        assert lacking(*each, *given[:n], facts=past, imported={"legal"}) == want
    f = facts(**past)
    f.imported = {"legal"}
    [rule] = [r for r in recheck.changed_rules(old, new, FLOW) if r.kind == "approval"]
    found = recheck.recheck(rule, f)
    assert found is not None and found.missing and found.imported
    # the step was done again since
    assert lacking(old, new, (STEP, None, T0), imported={"legal"})[0] == "missing"
    # the site was sent back to that stage
    back = {"at": {"legal": {STEP}}, "marks": {"legal": "done"}}
    assert lacking(old, new, facts=back, imported={"legal"})[0] == "before"


def test_the_impact_lists_a_missing_approval_with_its_reason() -> None:
    operaton = SkippingOperaton()
    new = asks(by("legal", 2))
    found = assess(operaton, asks(), new, done={STEP: [AT]})
    assert found.moves and [(x.rule, x.was, x.now, x.why) for x in found.rechecks] == [
        (appr("legal_L2"), "Not asked", "Asked", WHY.format("Legal L2"))
    ]
    out = migration._impact_out(migration.Impact(2, [migration.FromRelease(1, [found])]))
    assert out.releases[0].cases[0].rechecks[0].rule == appr("legal_L2")
    entry = migration.settled(new, [found], {"MX-1": "reopen"})["MX-1"]  # as stored
    assert (entry["stage"], migration.SettledOut(**entry).rechecks[0].now) == ("legal", "Asked")
    # a site not finished with the step moves
    assert assess(SkippingOperaton(), asks(), new).rechecks == []
    # approved by the same level before the levels were renumbered
    senior = {STEP: [AT], appr("legal_L2"): [T0]}
    renumbered = [(2, {("legal", 2): ("legal", 3)})]
    old, new = asks(by("legal", 2)), asks(by("legal", 3))
    assert assess(SkippingOperaton(), old, new, org=renumbered, done=senior).rechecks == []


class Late(SkippingOperaton):
    """What the deadlines of Legal's first run did, on release `on`."""

    def __init__(self, *fired: str, on: int = 1) -> None:
        super().__init__()
        self.fired, self.on = fired, f"{MAIN}__legal:{on}"

    async def history_instances(self, code: str) -> list[dict[str, Any]]:
        keys = {"m": MAIN, "s1": f"{MAIN}__legal", "s2": f"{MAIN}__finance"}
        return [{"id": i, "processDefinitionKey": k} for i, k in keys.items()]

    async def history_activities(self, run: str, kind: str = "") -> list[dict[str, Any]]:
        assert run in ("m", "s1"), "another stage's run is read"
        assert kind == "boundaryTimer"
        late = self.fired if run == "s1" else ()
        timer = {"endTime": T1.isoformat(), "processDefinitionId": self.on}
        return [{"activityId": f"{x}_breach", **timer} for x in late]


def test_a_step_or_an_approval_its_deadline_ended_leaves_no_submission() -> None:
    def doc(*chain: dict[str, Any], do: Any = None) -> dict[str, Any]:
        out = asks(*chain)
        [t] = [t for t in stage(out, "legal")["tasks"] if t["id"] == STEP]
        t["outcomes"] = [
            {"id": "ok", "label": "OK", "to": None},
            {"id": "ask", "label": "Ask", "to": "legal_change_request"},
        ]
        if do is not False:
            t["sla"] = {"due": "P1D", "on_breach": do or {"do": "outcome", "outcome": "ok"}}
        return out

    def found(operaton: Any, old: Any, new: Any, **rec: Any) -> list[str]:
        return [x.rule for x in assess(operaton, old, new, **rec).rechecks]

    l2 = by("legal", 2)
    assert found(Late(STEP), doc(), doc(l2)) == [appr("legal_L2")]
    assert found(Late(), doc(), doc(l2)) == []  # it isn't done
    ask = {"do": "outcome", "outcome": "ask"}
    assert found(Late(STEP), doc(do=ask), doc(l2, do=ask)) == []  # it led away

    def late(do: str) -> dict[str, Any]:
        return by("legal", 3, sla={"due": "P1D", "on_breach": {"do": do}})

    done, fired = {STEP: [T0]}, Late(appr("legal_L3"))
    for do, misses in (("reject", []), ("approve", [appr("legal_L2")])):  # nobody approved
        assert found(fired, asks(late(do)), asks(l2, late(do)), done=done) == misses

    # what it did is what the release it fired on says, whatever the next one says
    def fired_on(doc: dict[str, Any]) -> Any:
        async def read(definition: str) -> Any:
            assert definition == f"{MAIN}__legal:0"
            return release(0, doc)

        return read

    went_on, away = fired_on(doc()), fired_on(doc(do=ask))
    for do in (None, ask, False):  # on the case's release: the same, another way, no deadline
        now, new = doc(do=do), doc(l2, do=do)
        assert found(Late(STEP, on=0), now, new, earlier=went_on) == [appr("legal_L2")]
        assert found(Late(STEP, on=0), now, new, earlier=away) == []
    # a case that never came to the stage has no history to read
    old, new = doc(), doc(l2)
    changed, f = recheck.changed_rules(old, new, FLOW), facts(at={"bd_loi": set()}, marks={})
    v = release(1, old)
    asyncio.run(recheck.deadlines(None, v, {}, None, FLOW, "A-1", changed, f))  # type: ignore[arg-type]


def test_a_stage_is_reached_again_from_the_one_the_case_was_sent_back_to() -> None:
    doc = v1()
    ahead = migration._again(doc, FLOW, {"bd_loi"})
    assert {"legal", "finance", "design"} <= ahead
    assert not ahead & {"bd_loi", "bd_qualification"}
    assert "finance" not in migration._again(doc, FLOW, {"legal"})  # side by side
    # a sub-flow's stages come with its use, and not while the case is in it
    [flow] = [f for f in doc["flows"] if f["key"] == FLOW]
    inner = [{"key": "permits", "name": "Permits", "tasks": []}]
    doc["subflows"] = {"noc": {"name": "NOC", "stages": inner}}
    flow["stages"].append({"key": "fire", "use": "noc", "after": ["legal"]})
    [permits] = [s["key"] for s in tasks._flow(doc, FLOW)["stages"] if s.get("via") == "fire"]
    assert permits in migration._again(doc, FLOW, {"bd_loi"})
    assert permits not in migration._again(doc, FLOW, {"fire", permits})
    # one with a gate of its own starts by its marks alone
    stage(doc, "legal")["if_not_met"] = "start"
    assert "legal" not in migration._again(doc, FLOW, {"bd_loi"})


def test_a_condition_on_a_detail_the_case_will_be_asked_for_cant_be_told_yet() -> None:
    old, new = asks(), asks(by("legal", 2, when=above(1_000_000)))
    schema = {"properties": {"ca_amount": {"type": "number"}}, "required": ["ca_amount"]}

    def found(**values: Any) -> list[str]:
        rec = {
            "done": {STEP: [AT]},
            "values": values,
            "forms": {"fin_ca_entry": {"schema": schema}},
        }
        return [x.now for x in assess(SkippingOperaton(), old, new, **rec).rechecks]

    assert found() == ["Can't tell yet"]
    assert found(ca_amount=900_000) == []
    assert found(ca_amount=1_200_000) == ["Asked"]


def test_a_sub_flow_stage_is_judged_by_its_own_process() -> None:
    """Its mark is on the sub-flow's process while that runs."""

    class InSubflow(SkippingOperaton):
        async def variable(self, instance: str, name: str) -> Any:
            return "done" if (instance, name) == ("sub1", "m_legal") else None

    held = asyncio.run(migration._mark(InSubflow(), ["p1", "sub1"], "legal"))  # type: ignore[arg-type]
    assert held == "done"
    assert asyncio.run(migration._mark(InSubflow(), ["p1"], "legal")) is None  # type: ignore[arg-type]


def test_a_way_past_the_approvals_that_cant_be_read_makes_it_cant_tell_yet() -> None:
    def doc(when: Any, *chain: dict[str, Any]) -> dict[str, Any]:
        out = asks(*chain)
        [t] = [t for t in stage(out, "legal")["tasks"] if t["id"] == STEP]
        t["route"] = [{"when": when, "to": "legal_change_request", "label": "Past it"}]
        return out

    def found(way: Any, **link: Any) -> list[tuple[str, str]]:
        l2 = by("legal", 2, **link)
        return missing(doc(way), doc(way, l2), done={STEP: [T0]})

    unread, why = {"stage": "finance", "is": "rejected"}, WHY.format("Legal L2")
    late = f"{why}, and whether it is needed can't be told yet"
    assert found(unread) == [("legal_L2", late)]
    assert found(unread, when=above(1_500_000)) == []  # not needed either way
    assert found(above(1)) == []  # it went past
    assert found(above(1_500_000)) == [("legal_L2", why)]
