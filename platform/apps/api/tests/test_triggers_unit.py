"""Issue 549: what a stage waits for, in words and as a case stands. The 4-and-5 example: Department
A has steps A1 to A4, and B starts once A1 and A2 are approved."""

from typing import Any

import pytest

from zm_api import cases, sandbox, triggers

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
