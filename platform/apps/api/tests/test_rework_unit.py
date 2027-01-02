"""Issue 550: what a reopened step means for the rest of the case, worked out without an engine."""

import asyncio
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from zm_api import approvals, draft_diff, repair, rework, tasks
from zm_api.errors import Conflict, UnprocessableContent
from zm_api.operaton import OperatonError

A1 = {"stage": "a", "step": "a1"}
CASE = tasks.Case(uuid.uuid4(), "T-1", "f", 1, "main", datetime.now(UTC))


def step(key: str) -> dict[str, Any]:
    return {"id": key, "name": key.upper(), "performer": {"department": "x", "level": 1}}


def stage(key: str, *after: Any, **more: Any) -> dict[str, Any]:
    return {
        "key": key,
        "name": key.upper(),
        "after": list(after),
        "tasks": [step(f"{key}1")],
    } | more


def redo(stages: list[Any], running: str = "", done: str = "", **held: str) -> rework.Redo:
    marks = {f"zm_ok_{k}" if k != "a" else "a_result": v for k, v in held.items()}
    return rework.redo(stages, 9, marks, {"a": {"a1"}}, set(), set(running), set(done))


def how(found: rework.Redo) -> dict[str, str]:
    return {e.stage: e.how for e in found.effects}


def test_each_stage_started_on_the_step_follows_its_own_trigger() -> None:
    stages = [
        stage("a"),
        stage("b", A1),
        stage("c", A1 | {"if_reopened": "pause"}),
        stage("d", A1 | {"if_reopened": "restart"}),
        stage("e", A1 | {"if_reopened": "restart"}),
        stage("g", A1 | {"if_reopened": "pause"}),
        stage("h", {"stage": "a", "step": "other"}),
    ]
    found = redo(stages, running="bcdh", done="g", a1="true", other="true")
    assert how(found) == {
        "b": "keep_going",
        "c": "pause",
        "d": "restart",
        "e": "waits",
        "g": "done",
    }
    # the step's mark goes, and those of the stage that starts again; another step's stays
    assert "zm_ok_a1" in found.marks and "m_d" in found.marks
    assert not {"zm_ok_other", "m_b", "m_c"} & set(found.marks)
    words = {e.stage: e.words for e in found.effects}
    assert words["b"] == "B has already started and keeps going"
    assert "can't be submitted until A1 in A is done again" in words["c"]


def test_enough_of_several_triggers_still_met_changes_nothing() -> None:
    """Issue 547: with two of three done, one is enough without the reopened step."""
    group = {"any": [A1 | {"if_reopened": "pause"}, {"stage": "z", "step": "z1"}]}
    assert how(redo([stage("a"), stage("z"), stage("b", group)], "b", a1="true", z1="true")) == {}
    assert how(redo([stage("a"), stage("z"), stage("b", group)], "b", a1="true")) == {"b": "pause"}


def test_a_stage_that_restarts_asks_those_started_on_it_too() -> None:
    stages = [
        stage("a"),
        stage("b", A1 | {"if_reopened": "restart"}),
        stage("c", {"stage": "b", "step": "b1", "if_reopened": "pause"}),
    ]
    assert how(redo(stages, "bc", a1="true", b1="true")) == {"b": "restart", "c": "pause"}


def test_a_step_that_cannot_be_reopened_alone_is_refused_with_why() -> None:
    each = {"key": "e", "for_each": "shops", "steps": [step("in_each")]}
    a = {"tasks": [step("one"), step("two"), each]}

    def tree(*at: str) -> dict[str, Any]:
        return {"childActivityInstances": [{"id": f"{k}:1", "activityId": k} for k in at]}

    for key, at, why in (
        ("in_each", "two", "once for each item"),
        ("two", "two", "open already"),
        ("two", "one", "isn't past that step"),
        ("gone", "two", "isn't a step"),
    ):
        with pytest.raises(Conflict, match=why):
            rework.plan_step(a, key, tree(at))
    plan = rework.plan_step(a, "one", tree("two"))
    assert plan.instructions == [
        {"type": "startBeforeActivity", "activityId": "one"},
        {"type": "cancel", "activityInstanceId": "two:1"},
    ]


def test_a_step_is_reopened_while_a_later_rule_step_asks_someone() -> None:
    """Issue 498: no row matched, so the case waits at the rule step's own task."""
    a = {"tasks": [step("one"), {"id": "pick", "name": "Pick", "rule": "matrix"}]}
    at = {"childActivityInstances": [{"id": "pick:1", "activityId": "pick__ask"}]}
    assert rework.plan_step(a, "one", at).instructions == [
        {"type": "startBeforeActivity", "activityId": "one"},
        {"type": "cancel", "activityInstanceId": "pick:1"},
    ]


@pytest.mark.parametrize(
    "asks", ["two__ask0_amount", "two__appr_x_L1", "two__ask2_amount", "size__ask0_1_amount"]
)
def test_a_step_is_reopened_while_a_later_rule_asks_for_an_empty_field(asks: str) -> None:
    """Issue 492: the case waits for a value a later step's or decision's rule reads."""
    size = {"key": "size", "name": "Size", "branches": [], "otherwise": [step("small")]}
    two = step("two") | {"approval": {"chain": [{"approver": {"department": "x", "level": 1}}]}}
    a = {"tasks": [step("one"), two, size]}
    at = {"childActivityInstances": [{"id": "asks:1", "activityId": asks}]}
    plan = rework.plan_step(a, "one", at)
    assert plan.instructions[1:] == [{"type": "cancel", "activityInstanceId": "asks:1"}]
    assert asks in plan.cancelled  # so the preview says whose work goes


def test_a_waiting_step_whose_rule_asks_for_a_value_has_started(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Issues 492 and 548: past its trigger, at the step that fills what its skip rule reads."""
    b = stage("b", tasks=[step("b1") | {"after": [A1]}])
    wf = {"schema_version": 9, "flows": [{"key": "f", "stages": [stage("a"), b]}]}
    asking = {"id": "t", "taskDefinitionKey": "b1__ask0_amount"}

    async def processes(*_: Any) -> list[str]:
        return ["pi-b"]

    async def gates(*_: Any) -> list[Any]:
        return [{"activityId": "b1__after", "endTime": "x"}]

    async def open_now(*_: Any) -> list[Any]:
        return [asking]

    monkeypatch.setattr(repair, "_processes", processes)
    engine = SimpleNamespace(history_activities=gates, all_tasks=open_now)
    found = asyncio.run(
        repair._redo_steps(
            SimpleNamespace(operaton=engine), CASE, wf, rework.Redo([], ["zm_ok_a1"]),  # type: ignore[arg-type]
            {"zm_ok_a1": "true"}, {"a": {"a1"}}, set(), {"b"}, set(),
        )
    )  # fmt: skip
    assert how(found) == {"b": "keep_going"}
    told = repair._what(found, {"b": [asking]}, [])["tell"]
    assert [t for t, _ in told] == [asking]


# --- paused --------------------------------------------------------------------------------------


def ctx(effects: list[tuple[str, dict[str, Any]]], **marks: str) -> Any:
    rows = [
        SimpleNamespace(action=a, stage="b", reason="Wrong rent", effects=e) for a, e in effects
    ]

    class Db:
        @asynccontextmanager
        async def connect(self) -> Any:
            yield self

        async def execute(self, *_: Any) -> Any:
            return SimpleNamespace(all=lambda: rows)

    async def values(_: str) -> dict[str, Any]:
        return marks

    return SimpleNamespace(db=Db(), operaton=SimpleNamespace(values=values))


PAUSE = A1 | {"if_reopened": "pause"}
PAUSED = {"paused": [{"stage": "b", "after": [PAUSE]}]}


def paused(effects: list[Any], unmet: str = "skip", **marks: str) -> str | None:
    stages = [stage("a"), stage("b", PAUSE, if_not_met=unmet)]
    wf = {"schema_version": 9, "flows": [{"key": "f", "stages": stages}]}
    return asyncio.run(rework.paused(ctx(effects, **marks), CASE, wf, "b1"))


@pytest.mark.usefixtures("real_reworks")
def test_a_paused_step_waits_until_its_trigger_is_met_again() -> None:
    assert paused([("step", PAUSED)]) == "Paused until A1 in A is done again: Wrong rent"
    assert paused([("step", PAUSED)], zm_ok_a1="true") is None
    assert paused([("step", {})]) is None  # a repair recorded before 0071
    assert paused([("step", PAUSED), ("step", {"started": ["b"]})]) is None  # it started anew
    failed = {"zm_ms_a1": "true", "m_a": "done"}
    said = paused([("step", PAUSED)], **failed)
    assert said is not None and "didn't succeed again" in said
    assert paused([("step", PAUSED)], unmet="start", **failed) is None


@pytest.mark.usefixtures("real_reworks")
def test_submitting_a_paused_step_is_refused() -> None:
    stages = [stage("a"), stage("b", PAUSE)]
    wf = {"schema_version": 9, "flows": [{"key": "f", "stages": stages}]}
    with pytest.raises(Conflict, match="Paused until A1 in A is done again: Wrong rent"):
        asyncio.run(rework.refuse_if_paused(ctx([("step", PAUSED)]), CASE, wf, "b1"))


# --- the marks taken back ------------------------------------------------------------------------


def test_the_marks_are_deleted_on_every_running_instance() -> None:
    """A stage's process copies its variables back as it ends, so its copy goes too."""
    held = {"main": {"zm_ok_a1": 1, "rent": 5}, "child": {"zm_ok_a1": 1}, "other": {"rent": 5}}
    gone: list[tuple[str, list[str]]] = []

    async def find(_: Any) -> list[Any]:
        return [{"id": "child"}, {"id": "other"}]

    async def values(i: str) -> Any:
        return held[i]

    async def delete(i: str, names: list[str]) -> None:
        gone.append((i, names))

    engine = SimpleNamespace(find_instances=find, values=values, delete_variables=delete)
    case: dict[str, Any] = {}
    asyncio.run(repair._take_back(SimpleNamespace(operaton=engine), CASE, ["zm_ok_a1"], case))  # type: ignore[arg-type]
    assert sorted(gone) == [("child", ["zm_ok_a1"]), ("main", ["zm_ok_a1"])]
    assert case == {"main": {"zm_ok_a1": 1}, "child": {"zm_ok_a1": 1}}  # to put back on a refusal


def test_marks_come_back_when_taking_them_back_fails_halfway(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Greptile on PR 638: one stage's process ends before it is read, or a delete gets no answer;
    the others get theirs again, also when one can't."""
    lost = OperatonError("values", 500, "NullValueException")

    async def nothing(*_: Any, **__: Any) -> Any:
        return SimpleNamespace(redo=rework.Redo([], ["zm_ok_a1"]), action="step")

    async def the_case(*_: Any) -> Any:
        return CASE

    async def by_code(*_: Any) -> Any:
        return {CASE.code: CASE}

    monkeypatch.setattr(repair, "plan", nothing)
    monkeypatch.setattr(repair, "_case_for", the_case)
    monkeypatch.setattr(tasks, "_cases_by_code", by_code)
    main = CASE.process_instance_id

    for fails in ("read", "delete"):
        held = {i: {"zm_ok_a1": "true"} for i in (main, "child", "gone")}
        tries: list[str] = []

        async def find(_: Any) -> list[Any]:
            return [{"id": "child"}, {"id": "gone"}]

        async def values(i: str, held: Any = held, fails: str = fails) -> Any:
            if fails == "read" and i == "gone":
                raise lost
            return dict(held[i])

        async def delete(i: str, names: list[str], held: Any = held, fails: str = fails) -> None:
            for n in names:
                del held[i][n]
            if fails == "delete" and i == "gone":
                raise lost

        async def put(i: str, back: Any, held: Any = held, tries: Any = tries) -> None:
            tries.append(i)
            if i == "gone":
                raise lost
            held[i] |= back

        engine = SimpleNamespace(
            find_instances=find, values=values, delete_variables=delete, set_variables=put
        )

        class Db:
            @asynccontextmanager
            async def begin(self) -> Any:
                yield self

            async def execute(self, *_: Any) -> None: ...

        body = repair.RepairIn(action="step", stage="a", step="a1", reason="Wrong rent")
        with pytest.raises(UnprocessableContent, match="refused the repair"):
            asyncio.run(
                repair.repair(
                    SimpleNamespace(db=Db(), operaton=engine),  # type: ignore[arg-type]
                    uuid.uuid4(),
                    "owner",
                    CASE.code,
                    body,
                )
            )
        assert held[main] == held["child"] == {"zm_ok_a1": "true"}
        assert tries.count("gone") == (3 if fails == "delete" else 0)


def test_an_approval_that_was_kept_once_is_kept_again() -> None:
    """Greptile on PR 638: the step sent again, its approval kept, ends after that approval."""
    t = {"id": "a1", "approval": {"if_reopened": "keep", "chain": [{"approver": {
        "department": "legal", "level": 1}}]}}  # fmt: skip
    [appr] = approvals.step_ids(t)
    ran = [{"activityId": k, "endTime": "x"} for k in ("a1", appr, "a1")]
    yes = {f"{appr}_outcome": "approve"}
    assert rework.kept([t], ran[:2], [], yes, {}) == ["a1"]
    assert rework.kept([t], ran, [], yes, {}) == []
    assert rework.kept([t], ran, [], yes | {"zm_keep_a1": "kept"}, {}) == ["a1"]
    assert rework.kept([t], ran, [], yes | {"zm_keep_a1": "false"}, {}) == []


def test_an_approval_asked_for_after_the_step_is_kept_once_it_is_given() -> None:
    """Issue 844: the step was done before a release asked Legal L2 (and L1) of it."""
    chain = [{"approver": {"department": "legal", "level": n}} for n in (1, 2)]
    t = {"id": "a1", "approval": {"if_reopened": "keep", "chain": chain[1:]}}
    ran = [{"activityId": "a1", "endTime": "x"}]
    assert rework.kept([t], ran, [], {}, {"a1": True}) == ["a1"]
    assert rework.kept([t], ran, [], {}, {"a1": False}) == []  # still asked: the flow asks it
    # the first approver had approved it in the flow, the second is still asked apart
    both = {"id": "a1", "approval": {"if_reopened": "keep", "chain": chain}}
    first, _ = approvals.step_ids(both)
    ran = [*ran, {"activityId": first, "endTime": "x"}]
    yes = {f"{first}_outcome": "approve"}
    assert rework.kept([both], ran, [], yes, {"a1": False}) == []
    assert rework.kept([both], ran, [], yes, {"a1": True}) == ["a1"]


def test_the_diff_says_what_reopening_does() -> None:
    from zm_schema.models import StepRef

    ref = StepRef.model_validate(PAUSE)
    assert "if that is reopened" in draft_diff._reopened(ref)
