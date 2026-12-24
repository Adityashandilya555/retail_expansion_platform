"""Issue 521 without the stack: a resume moves the case's deadlines by the time held, once, and
before anything can fire; and what leaves the time on hold out. The engine itself is in
`apps/worker/tests/test_hold_clock_engine.py`."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from zm_api import case_controls, pauses, tasks
from zm_api.errors import Conflict
from zm_api.operaton import time_of

from .test_case_controls_unit import CASE, Engine, FakeDb, unlocked, workflow  # noqa: F401

DAY = timedelta(days=1)
T0 = datetime(2026, 12, 1, 9, tzinfo=UTC)
WHO = {"who": [{"initiator": True}]}
DEFINITIONS = {
    "esc": {"jobConfiguration": "DURATION: P2D"},
    "date": {"jobConfiguration": "DATE: ${inspection_date}"},
    "work": {"jobConfiguration": "DURATION: P3650DT0S"},
}


def stamp(at: datetime) -> str:
    return at.strftime("%Y-%m-%dT%H:%M:%S.000+0000")


class Clock(Engine):
    """A case with a calendar step, a working-day one and one due on a date field, in its main
    instance and a stage's, each with a timer."""

    def __init__(self, *, held: bool = True) -> None:
        super().__init__(held=held)
        self.fail_on = ""
        self.jobs = {
            k: {"id": k, "jobDefinitionId": k, "dueDate": stamp(T0 + 2 * DAY)} for k in DEFINITIONS
        }
        self.tasks = {
            k: {"id": k, "taskDefinitionKey": k, "due": stamp(T0 + 2 * DAY)}
            for k in ("plain", "worked", "dated")
        }

    def _say(self, *call: Any) -> None:
        if call[0] == self.fail_on:
            self.fail_on = ""
            raise RuntimeError("engine down")
        self.calls.append(call)

    async def all_jobs(self, query: dict[str, Any]) -> list[dict[str, Any]]:
        assert query == {"processInstanceIds": "pi-1,pi-2", "timers": "true"}
        return [dict(j) for j in self.jobs.values()]

    async def job_definition(self, key: str) -> dict[str, Any]:
        return DEFINITIONS[key]

    async def set_job_due(self, job: str, at: datetime) -> None:
        self._say("job", job)
        self.jobs[job]["dueDate"] = stamp(at)

    async def recalculate_due(self, job: str) -> None:
        self._say("recalculate", job)

    async def all_tasks(self, query: dict[str, Any]) -> list[dict[str, Any]]:
        assert query == {"processInstanceBusinessKey": CASE.code}
        return [dict(t) for t in self.tasks.values()]

    async def set_task_due(self, task: str, at: datetime) -> None:
        assert not any(i["suspended"] for i in self.instances)  # the engine refuses it
        self._say("task", task)
        self.tasks[task]["due"] = stamp(at)

    async def variable(self, instance: str, name: str) -> Any:
        assert (instance, name) == ("pi-1", "case_on_hold")
        return any(i["suspended"] for i in self.instances)


def world(
    clock: str | None = None, held: timedelta = 10 * DAY, moved: timedelta = 0 * DAY, **kw: Any
) -> Any:
    wf = workflow({"hold": WHO | ({"clock": clock} if clock else {})})
    slas = {
        "plain": {"due": "P2D"},
        "worked": {"due": "P2D", "count": "working"},
        "dated": {"due": {"field": "inspection_date"}},
    }
    steps = [{"id": k, "name": k, "sla": s} for k, s in slas.items()]
    wf["flows"][0]["stages"] = [{"key": "s", "tasks": steps}]
    db = FakeDb(wf)
    db.holds = [
        SimpleNamespace(
            code=CASE.code, id=7, action="hold", clock=clock, dues=None, held=held, moved=moved
        )
    ]
    return SimpleNamespace(db=db, operaton=Clock(**kw), client=SimpleNamespace(slug="acme"))


def resume(ctx: Any) -> Any:
    return asyncio.run(case_controls.resume_case(ctx, CASE, None, None))


def due(row: dict[str, Any], key: str = "due") -> datetime:
    return time_of(row[key])


def test_ten_days_held_move_the_timers_before_anything_wakes_then_the_due_dates() -> None:
    ctx = world()
    assert resume(ctx).status == "open"
    op = ctx.operaton
    kinds = [c[0] for c in op.calls]
    assert kinds == ["job", "recalculate", "recalculate", "vars", "suspend", "suspend"] + 2 * [
        "task"
    ]
    assert due(op.jobs["esc"], "dueDate") == due(op.tasks["plain"]) == T0 + 12 * DAY
    assert due(op.tasks["dated"]) == T0 + 2 * DAY  # a real date stays
    assert due(op.tasks["worked"]) > T0 + 3000 * DAY  # dormant: the worker sets it
    assert ctx.db.log == [("dues kept",), ("recorded", "resume")]  # recorded last


@pytest.mark.parametrize("clock", ["keep_running"])
def test_keep_running_moves_nothing(clock: str) -> None:
    ctx = world(clock)
    resume(ctx)
    assert [c[0] for c in ctx.operaton.calls] == ["vars", "suspend", "suspend"]
    assert ctx.db.log == [("recorded", "resume")]


def test_a_step_already_overdue_when_held_is_as_overdue_after() -> None:
    ctx = world()
    ctx.operaton.tasks["plain"]["due"] = stamp(T0 - DAY)
    resume(ctx)
    assert due(ctx.operaton.tasks["plain"]) == T0 + 9 * DAY


@pytest.mark.parametrize("fail_on", ["job", "recalculate", "task"])
def test_a_resume_that_fails_is_held_again_and_the_next_moves_nothing_twice(fail_on: str) -> None:
    ctx = world()
    op = ctx.operaton
    op.fail_on = fail_on
    with pytest.raises(RuntimeError):
        resume(ctx)
    assert all(i["suspended"] for i in op.instances) and ctx.db.writes == []
    ctx.db.holds[0].held = 11 * DAY  # a day later
    resume(ctx)
    assert due(op.jobs["esc"], "dueDate") == due(op.tasks["plain"]) == T0 + 13 * DAY


def test_a_second_resume_is_refused_and_moves_nothing() -> None:
    ctx = world()
    resume(ctx)
    ctx.db.holds = [SimpleNamespace(code=CASE.code, action="resume")]
    was = json.dumps([ctx.operaton.jobs, ctx.operaton.tasks])
    with pytest.raises(Conflict):
        resume(ctx)
    assert json.dumps([ctx.operaton.jobs, ctx.operaton.tasks]) == was


def test_the_worker_finishes_a_resume_whose_process_died(monkeypatch: pytest.MonkeyPatch) -> None:
    """Activated, its timers moved, its due dates not yet: `dues` still says what they were."""

    async def by_code(conn: Any, codes: Any) -> dict[str, tasks.Case]:
        return {CASE.code: CASE}

    monkeypatch.setattr(tasks, "_cases_by_code", by_code)
    ctx = world(held=timedelta(days=10, minutes=1))

    ctx.db.holds[0].dues = {"esc": stamp(T0 + 2 * DAY), "plain": stamp(T0 + 2 * DAY)}
    real = ctx.db.connect
    for i in ctx.operaton.instances:
        i["suspended"] = False
    pending = [True]

    class Unfinished:
        """The first query is `finish_resumes`' own; the rest go to the fake."""

        async def __aenter__(self) -> Any:
            return self

        async def __aexit__(self, *_: Any) -> None:
            return None

        async def execute(self, stmt: Any, params: Any = None) -> Any:
            assert "h.dues is not null" in str(stmt)
            return SimpleNamespace(all=lambda: [(CASE.code,)])

    ctx.db.connect = lambda: Unfinished() if pending and pending.pop() else real()
    assert asyncio.run(case_controls.finish_resumes(ctx)) == {"resumed": 1}
    assert due(ctx.operaton.tasks["plain"]) == T0 + timedelta(days=12, minutes=1)
    assert [w["a"] for w in ctx.db.writes] == ["resume"]


def test_a_hold_that_cant_be_recorded_is_undone() -> None:
    ctx = world(held=timedelta())
    ctx.operaton = Clock(held=False)

    async def refuse(*_: Any, **__: Any) -> None:
        raise RuntimeError("database down")

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(case_controls, "_record", refuse)
        with pytest.raises(RuntimeError):
            asyncio.run(case_controls.hold_case(ctx, CASE, None, None))
    assert not any(i["suspended"] for i in ctx.operaton.instances)


def test_a_withdraw_of_a_held_case_moves_its_timers_before_it_wakes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Else an overdue breach could close the case before the withdraw reaches it."""
    ctx = world()
    ctx.db.workflow["flows"][0]["controls"]["withdraw"] = WHO

    async def loaded(*_: Any) -> Any:
        return CASE, ctx.db.workflow

    monkeypatch.setattr(case_controls, "_load", loaded)
    asyncio.run(case_controls.withdraw(ctx, CASE.id, CASE.code, case_controls.WithdrawIn()))
    kinds = [c[0] for c in ctx.operaton.calls]
    assert kinds == ["job", "recalculate", "recalculate", "suspend", "suspend", "correlate"]


# --- what leaves the time on hold out ---------------------------------------------------------


def test_a_hold_and_an_archive_that_overlap_count_once() -> None:
    """Held on day 2, archived from day 3 to 5, resumed on day 6; archived again from day 9."""
    found = pauses._joined(
        [
            pauses.Pause(T0 + 9 * DAY, None),
            pauses.Pause(T0 + 3 * DAY, T0 + 5 * DAY),
            pauses.Pause(T0 + 2 * DAY, T0 + 6 * DAY),
        ]
    )
    assert found == [pauses.Pause(T0 + 2 * DAY, T0 + 6 * DAY), pauses.Pause(T0 + 9 * DAY, None)]
    assert pauses.paused(found, T0, T0 + 10 * DAY) == 5 * DAY
    away = [pauses.Pause(T0, None), pauses.Pause(T0 + DAY, T0 + 2 * DAY)]
    assert pauses._joined(away) == away[:1]


def test_a_held_case_that_was_archived_moves_only_by_what_its_restore_left() -> None:
    """Held for ten days, away for four of them: the restore moved the dates on by those four."""
    ctx = world(moved=4 * DAY)
    resume(ctx)
    op = ctx.operaton
    assert due(op.jobs["esc"], "dueDate") == due(op.tasks["plain"]) == T0 + 8 * DAY


def test_a_resume_that_failed_before_an_archive_still_counts_from_the_first_dates() -> None:
    """The dates were kept before the archive; what the restore did to them since is no matter."""
    ctx = world(moved=4 * DAY)
    kept = stamp(T0 + 2 * DAY)
    ctx.db.holds[0].dues = {"esc": kept, "plain": kept}
    resume(ctx)
    op = ctx.operaton
    assert due(op.jobs["esc"], "dueDate") == due(op.tasks["plain"]) == T0 + 12 * DAY
