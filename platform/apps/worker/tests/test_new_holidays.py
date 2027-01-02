"""Issue 522: a holiday added or removed after a working-day deadline was set moves it, against the
mock engine of test_working_days.py. On a real one: test_hold_clock_engine.py."""

import asyncio
import copy
from collections import Counter
from datetime import date, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from zm_api import more_time, releases
from zm_worker import working_days as wd

from . import test_working_days as base
from .test_working_days import FRIDAY, Dated, Db, Engine, from_due, ist, on_hold, release_of, stamp

MONDAY, TUESDAY = date(2026, 12, 14), date(2026, 12, 15)


@pytest.fixture(autouse=True)
def release(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(releases, "release_for_task", release_of(base.WORKFLOW))


def a_pass(db: Db, engine: Engine, now: datetime = FRIDAY) -> Counter[str]:
    """The worker's three deadline passes, in the reconciler's order."""
    ctx: Any = SimpleNamespace(db=db, operaton=engine, client=SimpleNamespace(slug="p"))

    async def go() -> Counter[str]:
        out = await wd.follow_dates(ctx) + await wd.adjust(ctx, now=now)
        return out + await wd.follow_holidays(ctx, now=now)

    return asyncio.run(go())


def dues(engine: Engine) -> tuple[str, str, str]:
    """The step's due date, its escalation's and its breach's."""
    jobs = engine.jobs
    return engine.tasks["t1"]["due"], jobs["j_esc"]["dueDate"], jobs["j_breach"]["dueDate"]


def test_a_holiday_moves_the_due_date_and_every_timer_of_the_step_once() -> None:
    db, engine = Db(), Engine(FRIDAY)
    a_pass(db, engine)
    before = tuple(stamp(ist(2026, 12, d, 17, 0)) for d in (15, 14, 16))
    assert dues(engine) == before
    db.holidays = [(MONDAY, None)]
    assert a_pass(db, engine) == Counter(holiday_moved=3)
    assert dues(engine) == tuple(stamp(ist(2026, 12, d, 17, 0)) for d in (16, 15, 17))
    assert a_pass(db, engine) == Counter()  # once, also after a restart: nothing is in memory
    db.holidays = []  # taken back while everything is still ahead
    assert a_pass(db, engine) == Counter(holiday_moved=3)
    assert dues(engine) == before


def test_a_holiday_outside_the_deadline_changes_nothing() -> None:
    db, engine = Db(), Engine(FRIDAY)
    a_pass(db, engine)
    db.holidays = [(date(2027, 1, 26), None)]
    assert a_pass(db, engine) == Counter()


def test_a_date_moved_by_something_else_stays_when_the_holiday_doesnt_count() -> None:
    """A restore or a release change put it there: only what a holiday changes is set anew."""
    db, engine = Db(), Engine(FRIDAY)
    a_pass(db, engine)
    there = stamp(ist(2026, 12, 23, 9, 0))
    engine.tasks["t1"]["due"] = engine.jobs["j_breach"]["dueDate"] = there
    db.holidays = [(date(2027, 1, 26), None)]
    a_pass(db, engine)
    assert (dues(engine)[0], dues(engine)[2]) == (there, there)


def test_a_regional_holiday_moves_only_its_regions_cases(monkeypatch: pytest.MonkeyPatch) -> None:
    wf = copy.deepcopy(base.WORKFLOW)
    wf["org"]["regions"] = [{"key": "ka", "name": "Karnataka"}, {"key": "mh", "name": "MH"}]
    wf["org"]["calendar"]["region_field"] = "state"
    options = [{"id": "ka", "label": "Karnataka"}, {"id": "mh", "label": "MH"}]
    wf["fields"]["state"] = {"type": "select", "label": "State", "options": options}
    wf["forms"]["start"]["sections"][0]["rows"].append([{"field": "state"}])
    monkeypatch.setattr(releases, "release_for_task", release_of(wf))
    for region, moved in (("mh", {}), ("ka", {"holiday_moved": 3})):
        db, engine = Db(), Engine(FRIDAY, region=region)
        a_pass(db, engine)
        db.holidays = [(MONDAY, "ka")]
        assert a_pass(db, engine) == Counter(moved), region


def test_a_calendar_deadline_doesnt_move(monkeypatch: pytest.MonkeyPatch) -> None:
    db, engine = Db(), Engine(FRIDAY)
    a_pass(db, engine)
    before = dues(engine)
    # moved to a release that counts every day
    monkeypatch.setattr(releases, "release_for_task", release_of(from_due("calendar")))
    db.holidays = [(MONDAY, None)]
    assert a_pass(db, engine) == Counter() and dues(engine) == before


def test_the_one_breach_of_an_approval_by_several_people_moves_too() -> None:
    """Its timer hangs on the step, not on one person's task."""
    db, engine = Db(), Engine(FRIDAY)
    engine.tasks["t2"] = engine.tasks["t1"] | {"id": "t2", "executionId": "e2"}
    engine.jobs["j_breach"]["executionId"] = "the step's"
    a_pass(db, engine)
    db.holidays = [(MONDAY, None)]
    assert a_pass(db, engine) == Counter(holiday_moved=4)
    assert engine.jobs["j_breach"]["dueDate"] == stamp(ist(2026, 12, 17, 17, 0))
    assert a_pass(db, engine) == Counter()


def test_a_deadline_already_past_isnt_reopened_and_a_fired_timer_stays_fired(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On Wednesday morning, Monday is made a holiday: due Tuesday, its escalation is for later."""
    wf = from_due("working")
    wf["flows"][0]["stages"][0]["tasks"][0]["sla"]["on_breach"]["after"] = "P1D"
    monkeypatch.setattr(releases, "release_for_task", release_of(wf))
    db, engine = Db(), Engine(FRIDAY)
    a_pass(db, engine)
    due, escalation, _ = dues(engine)
    assert due == stamp(ist(2026, 12, 15, 17, 0)) and escalation == stamp(ist(2026, 12, 16, 17, 0))
    del engine.jobs["j_breach"]  # fired on Monday
    now = ist(2026, 12, 16, 9, 0)
    db.holidays = [(MONDAY, None)]
    assert a_pass(db, engine, now) == Counter()
    assert engine.tasks["t1"]["due"] == due
    assert engine.jobs["j_esc"]["dueDate"] == escalation  # a day after the due date that stands
    # today itself becomes one: what is still to come moves, the due date behind it doesn't
    db.holidays.append((date(2026, 12, 16), None))
    assert a_pass(db, engine, now) == Counter(holiday_moved=1)
    assert engine.tasks["t1"]["due"] == due
    assert engine.jobs["j_esc"]["dueDate"] == stamp(ist(2026, 12, 17, 17, 0))


def test_a_holiday_removed_too_late_makes_nothing_fire_at_once() -> None:
    db, engine = Db([(MONDAY, None)]), Engine(FRIDAY)
    a_pass(db, engine)
    due, escalation, breach = dues(engine)  # Wednesday, Tuesday, Thursday
    db.holidays = []
    now = ist(2026, 12, 15, 18, 0)  # Tuesday evening: without the holiday it was due at 17:00
    del engine.jobs["j_esc"]
    assert a_pass(db, engine, now) == Counter(holiday_moved=1)
    assert engine.tasks["t1"]["due"] == due
    assert engine.jobs["j_breach"]["dueDate"] == stamp(ist(2026, 12, 16, 17, 0)) < breach
    assert escalation < stamp(now)


def test_a_later_holiday_moves_what_counts_from_a_due_date_that_stayed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(releases, "release_for_task", release_of(from_due("working")))
    db, engine = Db([(MONDAY, None)]), Engine(FRIDAY)
    a_pass(db, engine)
    due, escalation, _ = dues(engine)
    assert (due, escalation) == tuple(stamp(ist(2026, 12, d, 17, 0)) for d in (16, 17))
    now = ist(2026, 12, 15, 18, 0)  # without Monday's holiday it was due an hour ago: it stays
    db.holidays = []
    a_pass(db, engine, now)
    assert dues(engine)[:2] == (due, escalation)
    db.holidays = [(date(2026, 12, 17), None)]
    a_pass(db, engine, now)
    assert dues(engine)[:2] == (due, stamp(ist(2026, 12, 18, 17, 0)))
    assert a_pass(db, engine, now) == Counter()


def test_a_failure_part_way_is_finished_by_the_next_pass() -> None:
    db, engine = Db(), Engine(FRIDAY)
    a_pass(db, engine)
    db.holidays, engine.fail = [(MONDAY, None)], 1
    assert a_pass(db, engine)["holiday_failed"] == 1
    a_pass(db, engine)
    assert dues(engine) == tuple(stamp(ist(2026, 12, d, 17, 0)) for d in (16, 15, 17))
    assert a_pass(db, engine) == Counter()


def test_a_deadline_from_before_the_holidays_were_kept_starts_from_todays() -> None:
    db, engine = Db(), Engine(FRIDAY)
    a_pass(db, engine)
    before = dues(engine)
    for row in db.rows.values():
        row.holidays = None
    db.holidays = [(MONDAY, None)]
    assert a_pass(db, engine) == Counter() and dues(engine) == before
    db.holidays = [(MONDAY, None), (TUESDAY, None)]
    assert a_pass(db, engine) == Counter(holiday_moved=3)


# ── with a hold (issue 521) ──


def test_a_paused_case_waits_and_then_counts_both(monkeypatch: pytest.MonkeyPatch) -> None:
    db, engine = Db(), Engine(FRIDAY)
    a_pass(db, engine)
    before = dues(engine)
    db.holidays = [(MONDAY, None)]
    with monkeypatch.context() as held:
        on_hold(held, (ist(2026, 12, 11, 18, 0), None))
        assert a_pass(db, engine) == Counter() and dues(engine) == before
    # a restore put its dates back without making them dormant: Tuesday was away, one working day
    on_hold(monkeypatch, (ist(2026, 12, 15), ist(2026, 12, 16)))
    assert a_pass(db, engine, ist(2026, 12, 14, 9, 0)) == Counter(holiday_moved=3)
    assert engine.tasks["t1"]["due"] == stamp(ist(2026, 12, 17, 17, 0))


def test_a_held_case_whose_clock_runs_gets_its_due_date_on_the_resume() -> None:
    """The engine refuses to change a suspended task, but not its timers."""
    db, engine = Db(), Engine(FRIDAY)
    a_pass(db, engine)
    db.holidays = [(MONDAY, None)]
    engine.tasks["t1"]["suspended"] = True
    assert a_pass(db, engine) == Counter(holiday_moved=2)
    assert engine.tasks["t1"]["due"] == stamp(ist(2026, 12, 15, 17, 0))
    assert a_pass(db, engine) == Counter()
    engine.tasks["t1"]["suspended"] = False
    assert a_pass(db, engine) == Counter(holiday_moved=1)
    assert engine.tasks["t1"]["due"] == stamp(ist(2026, 12, 16, 17, 0))


# ── due on a date field (issues 514 and 515) ──


@pytest.fixture
def on_monday(monkeypatch: pytest.MonkeyPatch) -> tuple[Db, Dated]:
    wf = from_due("working", {"field": "inspection_date"})
    monkeypatch.setattr(releases, "release_for_task", release_of(wf))

    async def never(*_: Any) -> None:
        raise AssertionError("a holiday sends no reminder again")

    db, engine = Db(), Dated(FRIDAY, "2026-12-14")
    a_pass(db, engine)
    monkeypatch.setattr(more_time, "forget_sent", never)
    return db, engine


def test_a_date_that_becomes_a_holiday_moves_with_its_timers(on_monday: tuple[Db, Dated]) -> None:
    db, engine = on_monday
    assert dues(engine)[:2] == (stamp(ist(2026, 12, 14, 23, 59)), stamp(ist(2026, 12, 15, 23, 59)))
    db.holidays = [(MONDAY, None)]
    assert a_pass(db, engine) == Counter(holiday_moved=3)
    assert dues(engine)[:2] == (stamp(ist(2026, 12, 15, 23, 59)), stamp(ist(2026, 12, 16, 23, 59)))
    assert a_pass(db, engine) == Counter()
    # the day after it: only what counts from the date
    db.holidays = [(TUESDAY, None)]
    a_pass(db, engine)
    assert dues(engine)[:2] == (stamp(ist(2026, 12, 14, 23, 59)), stamp(ist(2026, 12, 16, 23, 59)))


def test_a_date_already_past_stays_when_its_day_becomes_a_holiday(
    on_monday: tuple[Db, Dated], monkeypatch: pytest.MonkeyPatch
) -> None:
    db, engine = on_monday
    now, due = ist(2026, 12, 15, 9, 0), engine.tasks["t1"]["due"]
    db.holidays = [(MONDAY, None)]
    a_pass(db, engine, now)
    assert engine.tasks["t1"]["due"] == due
    assert engine.jobs["j_esc"]["dueDate"] == stamp(ist(2026, 12, 15, 23, 59))
    assert a_pass(db, engine, now) == Counter() and engine.tasks["t1"]["due"] == due
    # corrected, it is followed as before

    async def forget(*_: Any) -> None:
        return None

    monkeypatch.setattr(more_time, "forget_sent", forget)
    engine.day = "2026-12-17"
    assert a_pass(db, engine, now)["date_followed"] == 1
    assert engine.tasks["t1"]["due"] == stamp(ist(2026, 12, 17, 23, 59))


def test_a_past_date_corrected_to_where_the_holiday_would_put_it_is_followed(
    on_monday: tuple[Db, Dated], monkeypatch: pytest.MonkeyPatch
) -> None:
    db, engine = on_monday
    now, forgot = ist(2026, 12, 15, 9, 0), list[str]()

    async def forget(_: Any, task_id: str, __: Any) -> None:
        forgot.append(task_id)

    monkeypatch.setattr(more_time, "forget_sent", forget)
    db.holidays = [(MONDAY, None)]
    for _ in range(2):  # Monday's stays overdue, however many passes see it
        a_pass(db, engine, now)
        assert engine.tasks["t1"]["due"] == stamp(ist(2026, 12, 14, 23, 59)) and not forgot
    engine.day = "2026-12-15"
    assert a_pass(db, engine, now)["date_followed"] == 1 and forgot == ["t1"]
    assert dues(engine)[:2] == (stamp(ist(2026, 12, 15, 23, 59)), stamp(ist(2026, 12, 16, 23, 59)))
    assert a_pass(db, engine, now) == Counter()


def test_a_date_moved_back_into_the_past_by_a_holiday_stays(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`date_on_day_off: previous`: Monday is made a holiday on Sunday; Friday is over."""
    wf = from_due("working", {"field": "inspection_date"})
    wf["org"]["calendar"]["date_on_day_off"] = "previous"
    monkeypatch.setattr(releases, "release_for_task", release_of(wf))
    db, engine = Db(), Dated(FRIDAY, "2026-12-14")
    a_pass(db, engine)
    db.holidays = [(MONDAY, None)]
    a_pass(db, engine, ist(2026, 12, 13, 9, 0))
    assert engine.tasks["t1"]["due"] == stamp(ist(2026, 12, 14, 23, 59))
    assert engine.jobs["j_esc"]["dueDate"] == stamp(ist(2026, 12, 15, 23, 59))


def test_a_date_cleared_and_filled_in_again_is_followed(monkeypatch: pytest.MonkeyPatch) -> None:
    wf = from_due("working", {"field": "inspection_date"})
    monkeypatch.setattr(releases, "release_for_task", release_of(wf))
    db, engine = Db(), Dated(FRIDAY, "2026-12-17")
    a_pass(db, engine)
    engine.day = None
    assert a_pass(db, engine)["date_followed"] == 1 and engine.tasks["t1"]["due"] is None
    engine.day = "2026-12-17"
    assert a_pass(db, engine)["date_followed"] == 1
    assert engine.tasks["t1"]["due"] == stamp(ist(2026, 12, 17, 23, 59))
