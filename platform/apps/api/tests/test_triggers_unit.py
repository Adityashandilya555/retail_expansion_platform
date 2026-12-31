"""Issue 549: what a stage waits for, in words and as a case stands. The 4-and-5 example: Department
A has steps A1 to A4, and B starts once A1 and A2 are approved."""

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from zm_api import cases, sandbox, step_gates, triggers
from zm_schema import flat_stages

A1, A2 = ({"stage": "a", "step": k} for k in ("a1", "a2"))
BD = {"department": "bd", "level": 1}


def step(key: str, **more: Any) -> dict[str, Any]:
    return {"id": key, "name": key.upper(), "performer": BD, **more}


def workflow(*after: Any, how: Any = None) -> dict[str, Any]:
    approval = {"chain": [{"approver": BD}]}
    a = [step("a1", approval=approval), step("a2", approval=approval), step("a3"), step("a4")]
    a[2]["outcomes"] = [{"id": "ok", "label": "Fine"}]
    b = {"key": "b", "name": "B1", "department": "bd", "after": list(after), "tasks": [step("b1")]}
    if how is not None:
        b["if_not_met"] = how
    stage = {"key": "a", "name": "A", "department": "bd", "tasks": a}
    flow = {"key": "f", "name": "F", "start": {"performers": [BD]}, "stages": [stage, b]}
    org = {"departments": [{"key": "bd", "name": "BD"}]}
    return {"schema_version": 9, "org": org, "flows": [flow]}


@pytest.mark.parametrize(
    ("after", "how", "said"),
    [
        (
            [A1, A2],
            "skip",
            "B1 starts when A1 and A2 are approved. If either can't be, B1 is skipped.",
        ),
        ([A1], "start", "B1 starts when A1 is approved. If it can't be, B1 starts anyway."),
        (["a"], None, "B1 starts when A is completed."),
        ([{"stage": "a", "needs": "ended"}], None, "B1 starts when A is over, however it ends."),
        (
            [{"stage": "a", "step": "a3", "outcome": "ok"}],
            {"reason": "Not cleared"},
            'B1 starts when A3 is answered "Fine". If it can\'t be, the case is rejected,'
            ' "Not cleared".',
        ),
        (
            ["a", {"any": [A1, A2, {"stage": "a", "step": "a4"}], "at_least": 2}],
            "wait",
            "B1 starts when A is completed and at least 2 of (A1 is approved, A2 is approved, A4 is"
            " done). If that can't happen, B1 waits until someone starts it.",
        ),
    ],
)
def test_explain_says_when_a_stage_starts(after: list[Any], how: Any, said: str) -> None:
    lines = sandbox.explain(workflow(*after, how=how), "f").splitlines()
    assert lines[lines.index("Stage B1 (BD):") + 1] == f"  {said}"


def test_a_sub_flow_waits_for_what_its_use_waits_for() -> None:
    wf = workflow()
    wf["subflows"] = {"kyc": {"name": "KYC", "stages": [wf["flows"][0]["stages"].pop()]}}
    wf["flows"][0]["stages"].append(
        {"use": "kyc", "key": "vendor", "after": [A1], "if_not_met": "skip"}
    )
    text = sandbox.explain(wf, "f")
    assert "\n  B1 starts when A1 is approved. If it can't be, B1 is skipped.\n" in text


def stage(key: str, state: Any, via: str | None = None) -> cases.Stage:
    return cases.Stage(key=key, name=key, department="bd", state=state, via=via)


def test_an_open_case_marks_what_is_met_and_what_is_left() -> None:
    wf = workflow(A1, A2)
    flow = wf["flows"][0]
    assert triggers.marks(wf, flow) == {"m_a", "a_result", "zm_ok_a1", "zm_ok_a2"}
    held = {"m_a": "in progress", "zm_ok_a1": "true"}
    now = [stage("a", "open"), stage("b", "queued")]
    [a, b] = cases.with_triggers(now, held, wf, flow)
    assert a.triggers == []
    assert [(t.waits_for, t.state) for t in b.triggers or []] == [
        ("A1 in A", "met"),
        ("A2 in A", "open"),
    ]
    # A is over without A2: it can't be met any more
    [_, b] = cases.with_triggers(now, held | {"m_a": "done"}, wf, flow)
    assert [t.state for t in b.triggers or []] == ["met", "failed"]


@pytest.mark.parametrize(
    ("state", "found"),
    [("done", "met"), ("open", "open"), ("skipped", "failed"), ("rejected", "failed")],
)
def test_a_sub_flows_own_triggers_read_its_stages_states(state: Any, found: str) -> None:
    """Its marks are held by its own instance, not the case's."""
    wf = workflow("a")
    wf["subflows"] = {"kyc": {"name": "KYC", "stages": wf["flows"][0]["stages"]}}
    wf["flows"][0]["stages"] = [{"use": "kyc", "key": "vendor"}]
    now = [stage("a", state, "vendor"), stage("b", "queued", "vendor")]
    [_, b] = cases.with_triggers(now, {"m_vendor": "in progress"}, wf, wf["flows"][0])
    assert [t.state for t in b.triggers or []] == [found]


VENDOR = {"use": "kyc", "key": "vendor"}


@pytest.mark.parametrize(
    ("run", "held", "found"),
    [
        ({"endTime": "t"}, {}, "met"),
        ({}, {}, "open"),
        ({"endTime": "t", "canceled": True}, {}, "open"),
        ({"endTime": "t"}, {"m_vendor": "skipped"}, "failed"),  # its mark says more than the call
        (None, {}, "open"),
    ],
)
def test_a_finished_sub_flow_is_met_without_a_mark(run: Any, held: Any, found: str) -> None:
    """The compiler gives a use a mark only where a gate waits for it (PR 629's review)."""
    wf = workflow("vendor")
    [a, b] = wf["flows"][0]["stages"]
    wf["subflows"] = {"kyc": {"name": "KYC", "stages": [a]}}
    flow = wf["flows"][0] | {"stages": [VENDOR, b]}
    calls = [] if run is None else [{"activityId": "call_vendor", **run}]
    now = asyncio.run(cases.with_sub_flow_marks(SimpleNamespace(), held, calls, wf, flow))  # type: ignore
    [_, last] = cases.with_triggers(
        [stage("a", "open", "vendor"), stage("b", "queued")], now, wf, flow
    )
    assert [t.state for t in last.triggers or []] == [found]


def test_a_running_sub_flows_marks_come_from_its_own_instance() -> None:
    wf = workflow("a")
    wf["subflows"] = {"kyc": {"name": "KYC", "stages": wf["flows"][0]["stages"]}}
    flow = wf["flows"][0] | {"stages": [VENDOR]}
    asked: list[Any] = []

    async def history_variables(ids: list[str], names: list[str]) -> list[dict[str, Any]]:
        asked.append((ids, names))
        return [{"name": "m_a", "value": "skipped"}]

    ctx: Any = SimpleNamespace(operaton=SimpleNamespace(history_variables=history_variables))
    calls = [{"activityId": "call_vendor", "calledProcessInstanceId": "k", "endTime": None}]
    held = asyncio.run(cases.with_sub_flow_marks(ctx, {}, calls, wf, flow))
    assert asked == [(["k"], ["a_result", "b_result", "m_a", "m_b"])]
    now = cases.stage_states(flat_stages(wf, flow), held, calls)
    assert [s.state for s in now] == ["skipped", "queued"]
    [_, b] = cases.with_triggers(now, held, wf, flow)
    assert [t.state for t in b.triggers or []] == ["failed"]


def test_a_trigger_in_full_says_where_and_what_it_needs() -> None:
    some = {"any": [A1, {"stage": "a", "step": "a3", "outcome": "ok", "needs": "ended"}, "a"]}
    wf = workflow(A1, "a", {"stage": "a", "needs": "ended"}, some)
    [one, whole, late, of] = triggers.of_flow(wf, wf["flows"][0])["b"]
    assert [one.full, whole.full, late.full, of.full] == [
        "A1 in A approved",
        "A completed",
        "A over, however it ends",
        "any of 3",
    ]
    assert of.any[1].full == 'A3 in A answered "Fine", or A over'


def test_a_flow_without_waiting_steps_costs_the_engine_nothing() -> None:
    doc = workflow(A1)
    found = step_gates.still_waiting(None, doc, doc["flows"][0], "k", "m", {})  # type: ignore[arg-type]
    assert asyncio.run(found) == []


def test_a_steps_own_triggers_read_the_steps_beside_it_too() -> None:
    doc = workflow(A1)
    flow = doc["flows"][0]
    waits = step("b2", after=[A2, {"stage": "b", "step": "b1"}])
    flow["stages"][1]["tasks"].append(waits)
    found = triggers.of_step(doc, flow, waits, {}, {"b1": False})
    assert [(t.waits_for, t.state) for t in found] == [("A2 in A", "open"), ("B1 in B1", "open")]
    found = triggers.of_step(doc, flow, waits, {}, {"b1": True})  # over without its mark: skipped
    assert found[1].state == "failed"
