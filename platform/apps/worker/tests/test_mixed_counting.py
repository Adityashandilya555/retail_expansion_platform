"""Issue 518: a part of a deadline that counts other days than the deadline itself, against the mock
engine of test_working_days.py. On a real one: test_hold_clock_engine.py."""

import asyncio
import itertools
from collections import Counter
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from zm_api import deadlines, releases
from zm_schema.models import Reminder, Sla
from zm_schema.semantics import before_opening
from zm_worker import notify

from .test_new_holidays import MONDAY, TUESDAY, a_pass
from .test_working_days import (
    FRIDAY,
    Dated,
    Db,
    Engine,
    cal,
    from_due,
    ist,
    on_hold,
    release_of,
    stamp,
)

THREE_DAYS = FRIDAY + timedelta(days=3)
"""The breach's, which the engine times: three calendar days from the opening."""


def mixed(monkeypatch: pytest.MonkeyPatch, due: Any, count: str, after: str) -> None:
    """The step is due on `count` days; its escalation counts the other ones, from the due date."""
    wf = from_due(count, due)
    sla = wf["flows"][0]["stages"][0]["tasks"][0]["sla"]
    other = "calendar" if count == "working" else "working"
    sla["escalate"] = [{"after": after, "to": "next_level", "count": other}]
    sla["on_breach"]["count"] = "calendar"
    monkeypatch.setattr(releases, "release_for_task", release_of(wf))


def opened(engine: Engine, due: datetime | None = None) -> Engine:
    """As the engine opens the step: the breach, and a calendar due date, are its own."""
    engine.definitions["d_br"]["jobConfiguration"] = "DURATION: P3D"
    engine.jobs["j_breach"]["dueDate"] = stamp(THREE_DAYS)
    if due is not None:
        engine.tasks["t1"]["due"] = stamp(due)
    return engine


def times(engine: Engine) -> tuple[str, str]:
    assert engine.jobs["j_breach"]["dueDate"] == stamp(THREE_DAYS)  # never the worker's to move
    return engine.tasks["t1"]["due"], engine.jobs["j_esc"]["dueDate"]


SUNDAY = FRIDAY + timedelta(days=30)  # 10 January 2027


def test_thirty_calendar_days_with_working_day_reminders() -> None:
    sla = Sla.model_validate(
        {
            "due": "P30D",
            "remind": ["P5D", {"before": "P5D", "count": "working"}],
            "escalate": [{"after": "P2D", "to": "initiator", "count": "working"}],
        }
    )
    plain, worked = [deadlines.moment(sla, r, FRIDAY, SUNDAY, cal()) for r in sla.reminders]
    assert plain == ist(2027, 1, 5, 17, 0)
    assert worked == ist(2027, 1, 4, 17, 0)  # Friday to Monday, the 8th to the 4th
    assert deadlines.moment(sla, sla.escalate[0], FRIDAY, SUNDAY, cal()) == ist(2027, 1, 12, 17, 0)
    # two reminders, so two claims; one that counts as its deadline is named as before
    assert [deadlines.remind_key(sla, r) for r in sla.reminders] == ["432000", "432000:working"]
    same = Reminder.model_validate({"before": "P5D", "count": "calendar"})
    assert deadlines.remind_key(sla, same) == "432000"


def test_a_calendar_due_with_a_working_day_escalation(monkeypatch: pytest.MonkeyPatch) -> None:
    mixed(monkeypatch, "P30D", "calendar", "P2D")
    db, engine = Db(), opened(Engine(FRIDAY), SUNDAY)
    assert a_pass(db, engine) == Counter(timer_adjusted=1)
    assert times(engine) == (stamp(SUNDAY), stamp(ist(2027, 1, 12, 17, 0)))
    # the Monday after is made a holiday: only what counts working days moves
    db.holidays = [(date(2027, 1, 11), None)]
    assert a_pass(db, engine) == Counter(holiday_moved=1)
    assert times(engine) == (stamp(SUNDAY), stamp(ist(2027, 1, 13, 17, 0)))
    assert a_pass(db, engine) == Counter()


def test_a_working_day_due_with_a_calendar_escalation(monkeypatch: pytest.MonkeyPatch) -> None:
    mixed(monkeypatch, "P2D", "working", "P5D")
    db, engine = Db(), opened(Engine(FRIDAY))
    assert a_pass(db, engine) == Counter(timer_adjusted=1, due_adjusted=1)
    assert times(engine) == (stamp(ist(2026, 12, 15, 17, 0)), stamp(ist(2026, 12, 20, 17, 0)))
    # five days after a due date that moves, so it moves with it; the breach doesn't
    db.holidays = [(MONDAY, None)]
    assert a_pass(db, engine) == Counter(holiday_moved=2)
    assert times(engine) == (stamp(ist(2026, 12, 16, 17, 0)), stamp(ist(2026, 12, 21, 17, 0)))
    # a holiday between the due date and it is a day like any other
    db.holidays.append((date(2026, 12, 18), None))
    assert a_pass(db, engine) == Counter()


@pytest.mark.parametrize(
    ("due", "count", "after", "then"),
    [
        ("P30D", "calendar", "P2D", (SUNDAY + timedelta(days=3), ist(2027, 1, 15, 17, 0))),
        ("P2D", "working", "P5D", (ist(2026, 12, 18, 17, 0), ist(2026, 12, 23, 17, 0))),
    ],
)
def test_a_hold_moves_each_as_the_due_date_it_counts_from(
    monkeypatch: pytest.MonkeyPatch,
    due: str,
    count: str,
    after: str,
    then: tuple[datetime, datetime],
) -> None:
    """Held from Monday 17:00 to Thursday 17:00."""
    mixed(monkeypatch, due, count, after)
    held = (ist(2026, 12, 14, 17, 0), ist(2026, 12, 17, 17, 0))
    on_hold(monkeypatch, held)
    # the resume moved a calendar due date itself
    engine = opened(Engine(FRIDAY), then[0] if count == "calendar" else None)
    a_pass(Db(), engine, held[1])
    assert times(engine) == tuple(stamp(t) for t in then)


def test_a_calendar_date_with_a_working_day_escalation(monkeypatch: pytest.MonkeyPatch) -> None:
    """Due on Sunday the 13th, which stays: a working day later is Monday."""
    mixed(monkeypatch, {"field": "inspection_date"}, "calendar", "P1D")
    db, engine = Db(), opened(Dated(FRIDAY, "2026-12-13"))
    assert a_pass(db, engine) == Counter(timer_adjusted=1)
    assert times(engine) == (stamp(ist(2026, 12, 13, 23, 59)), stamp(ist(2026, 12, 14, 23, 59)))
    db.holidays = [(MONDAY, None)]
    assert a_pass(db, engine) == Counter(holiday_moved=1)
    assert times(engine) == (stamp(ist(2026, 12, 13, 23, 59)), stamp(ist(2026, 12, 15, 23, 59)))


def test_a_later_holiday_moves_a_working_day_part_of_a_calendar_date_gone_by(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The due date a restore or a hold left, not the one counted anew, is what it counts from."""
    mixed(monkeypatch, "P3D", "calendar", "P3D")
    db, engine = Db(), opened(Engine(FRIDAY), THREE_DAYS)  # Monday the 14th, 17:00
    a_pass(db, engine)
    assert times(engine)[1] == stamp(ist(2026, 12, 17, 17, 0))
    moved = stamp(ist(2026, 12, 15, 17, 0))
    engine.tasks["t1"]["due"] = moved
    engine.jobs["j_esc"]["dueDate"] = stamp(ist(2026, 12, 18, 17, 0))
    now = ist(2026, 12, 15, 18, 0)
    # Friday the 18th: off for the three days from the 15th, but not for those from the 14th
    db.holidays = [(date(2026, 12, 18), None)]
    assert a_pass(db, engine, now) == Counter(holiday_moved=1)
    assert times(engine) == (moved, stamp(ist(2026, 12, 21, 17, 0)))
    assert a_pass(db, engine, now) == Counter()


def test_a_calendar_part_of_a_working_day_due_that_stays_stays_too(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mixed(monkeypatch, "P2D", "working", "P5D")
    db, engine = Db([(MONDAY, None)]), opened(Engine(FRIDAY))
    a_pass(db, engine)
    stood = (stamp(ist(2026, 12, 16, 17, 0)), stamp(ist(2026, 12, 21, 17, 0)))
    assert times(engine) == stood
    now = ist(2026, 12, 15, 18, 0)  # without Monday's holiday it was due an hour ago: it stays
    for days_off in ([], [(date(2026, 12, 17), None)], [(date(2026, 12, 21), None)]):
        db.holidays = days_off
        assert a_pass(db, engine, now) == Counter()
        assert times(engine) == stood
    # due again after now, so counted anew: the escalation is five days from it still
    db.holidays = [(MONDAY, None), (TUESDAY, None)]
    assert a_pass(db, engine, now) == Counter(holiday_moved=2)
    assert times(engine) == (stamp(ist(2026, 12, 17, 17, 0)), stamp(ist(2026, 12, 22, 17, 0)))


@pytest.mark.parametrize(
    ("escalate", "first"),
    [  # a working day is a day at least, so the later listed comes first
        ([{"after": "P3D", "count": "working"}, {"after": "P2D"}], 1),
        # five working days or six others: the days off decide, so as listed
        ([{"after": "P6D"}, {"after": "P5D", "count": "working"}], 0),
        ([{"after": "P6D"}, {"after": "P5D"}], 1),
    ],
)
def test_which_of_two_escalations_to_one_person_came_first(
    escalate: list[dict[str, Any]], first: int
) -> None:
    fits = [{**e, "from": "due", "to": "initiator"} for e in escalate]

    class Conn:
        async def execute(self, *_: Any) -> Any:
            return SimpleNamespace(scalar_one=lambda: 0)  # none of them told of yet

    conn: Any = Conn()
    sla = {"due": "P10D", "escalate": fits}
    assert asyncio.run(notify._fired(conn, sla, fits, {"taskId": "t"})) is fits[first]


@pytest.mark.parametrize(
    ("count", "other"), list(itertools.product(["working", "calendar"], repeat=2))
)
@pytest.mark.parametrize(
    "off", [[], ["sun"], ["fri"], ["sat", "sun"], ["wed", "sun"], ["mon", "wed", "sat"]]
)
def test_the_draft_check_refuses_just_what_can_fall_before_the_opening(
    off: list[str], count: str, other: str
) -> None:
    """Every weekday and hour it may open on, as the worker counts it."""
    days = cal(weekly_off=off)
    openings = [ist(2026, 12, 14 + d, h, m) for d in range(7) for h in range(24) for m in (0, 59)]
    dues = ["PT4H", "P1D", "P1DT12H", "P3D", "P4DT12H", "P5D", "P5DT4H", "P6D", "P10D", "P15D"]
    befores = ["PT4H", *(f"P{n}D" for n in range(1, 24)), "P4DT6H", "P6DT12H"]
    for due, before in itertools.product(dues, befores):
        breach = {"before": before, "count": other, "do": "close_case"}
        sla = Sla.model_validate({"due": due, "count": count, "on_breach": breach})
        assert sla.on_breach is not None
        early = False
        for at in openings:
            is_due = deadlines._plus(at, due, count, days)
            when = deadlines.moment(sla, sla.on_breach, at, is_due, days)
            assert when is not None
            if when < at:
                early = True
                break
        assert before_opening(sla, sla.on_breach, set(off)) == early, (due, before)
