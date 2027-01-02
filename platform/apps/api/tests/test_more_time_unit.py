"""Issue 720 without an engine: where a step's dates belong, and who decides on more time. Every mix
of what its ending counts, from where, with a hold, an agreed date and a request that waits."""

import asyncio
import itertools
import uuid
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest

from zm_api import more_time, takeover, tasks
from zm_api.deadlines import Calendars, Plan
from zm_api.more_time import OUTAGE, Extension, Ladder, Step, Task, Timer, Who
from zm_api.pauses import Pause
from zm_api.workdays import WorkCalendar
from zm_schema.models import Sla

DAY = timedelta(days=1)
NOW = datetime(2027, 1, 6, 6, tzinfo=UTC)  # a Wednesday
OPENED = NOW - 2 * DAY
AGREED = datetime(2027, 1, 22, 18, 29, tzinfo=UTC)  # the end of a Friday
CAL = WorkCalendar(holidays=frozenset({date(2027, 1, 8)}))
CASE = tasks.Case(uuid.uuid4(), "MUM-014", "launch", 1, "p1", OPENED)

COUNTS = ("calendar", "working")
HOLDS: dict[str, list[Pause]] = {
    "none": [],
    "over": [Pause(NOW - 1.5 * DAY, NOW - 0.5 * DAY)],
    "now": [Pause(NOW - 0.5 * DAY, NOW)],
}


def row(state: Any, **more: Any) -> Extension:
    fields: dict[str, Any] = {
        "id": uuid.uuid4(), "case_id": CASE.id, "task_ids": ["t1"], "task_key": "papers",
        "step_name": "Papers", "item": None, "state": state, "first_due": NOW, "old_due": NOW,
        "new_due": AGREED, "days": 5, "skip_days_off": False, "ending_at": None,
        "asked_by": uuid.uuid4(), "asked_at": NOW - DAY, "reason": "x", "on_hold": False,
        "rung": 0, "rung_at": NOW - DAY, "answer_by": None, "raised": False, "waits": False,
        "told": [], "decided_by": None, "decided_at": None, "answer": None,
    }  # fmt: skip
    return Extension(**fields | more)


async def step(
    count: str = "calendar",
    counts: str = "calendar",
    since: str = "due",
    hold: str = "none",
    agreed: bool = False,
    asked: bool | None = None,
) -> Step:
    """Due 3 days from its opening, and ended 2 days after `since`. `asked`: a request, and whether
    the ending waits for it."""
    parts = {"from": since, "count": counts}
    sla = Sla.model_validate(
        {
            "due": "P3D",
            "count": count,
            "escalate": [
                {"after": "P1D", "from": "due", "count": counts, "to": "next_level"},
                {"after": "P1D", "from": "created", "count": counts, "to": "next_level"},
            ],
            "on_breach": {"after": "P2D", "do": "close_case", **parts},
        }
    )
    assert sla.on_breach is not None
    timers = {
        "papers_esc0": ("papers", sla.escalate[0]),
        "papers_esc1": ("papers", sla.escalate[1]),
    }
    plan = Plan(slas={"papers": sla}, timers={**timers, "papers_breach": ("papers", sla.on_breach)})
    cals = Calendars(None)  # type: ignore[arg-type]
    cals.days_off, cals.stood = [], {"p1": HOLDS[hold]}
    due = await cals.due(sla, OPENED, "p1", CAL)
    jobs = {}
    for key, (_, x) in plan.timers.items():
        at = await cals.timer(sla, x, OPENED, "p1", CAL)
        assert at is not None
        jobs[f"job_{key}"] = Timer(key, at, OPENED, False)
    found = Step(
        CASE, [Task("t1", "papers", "p1", "d1", OPENED, due, None, None, False)], jobs, plan, sla,
        CAL, cals, NOW, on_hold=hold == "now", stops=hold == "now",
    )  # fmt: skip
    if agreed:
        found.agreed = row("done", decided_at=NOW - DAY)
    if asked is not None:
        ending = await found.ending()
        found.asked = row("asked", ending_at=ending, asked_at=NOW, answer_by=NOW + DAY, waits=asked)
    return found


MIXES = list(
    itertools.product(COUNTS, COUNTS, ("due", "created"), HOLDS, (False, True), (None, False, True))
)


@pytest.mark.parametrize(("count", "counts", "since", "hold", "agreed", "asked"), MIXES)
def test_every_mix_keeps_the_rules(
    count: str, counts: str, since: str, hold: str, agreed: bool, asked: bool | None
) -> None:
    async def check() -> None:
        s = await step(count, counts, since, hold, agreed, asked)
        plain = await step(count, counts, since, hold, agreed)
        due, ending, at = await s.due(), await s.ending(), await s.times()
        assert due is not None and ending is not None
        # an agreed date is the day somebody chose, moved on by the time the case stood still only
        stood = {"none": 0.0, "over": 0.5, "now": 0.5}[hold]
        assert not agreed or due == AGREED + stood * DAY
        assert not agreed or ending >= due
        # what people are shown never has the request's wait in it
        assert ending == await plain.ending()
        # the engine waits for the answer, for an outage longer than any weekend
        if asked is not None:
            waits = at["job_papers_breach"]
            assert waits == (max(ending, NOW + (1 + stood) * DAY + OUTAGE) if asked else ending)
            assert waits - NOW < more_time.DORMANT
        # only what counts from the due date moves, and nothing at all without a row
        moved = {"job_papers_esc0", "job_papers_breach"} if agreed else set()
        assert at.keys() == moved | ({"job_papers_breach"} if asked is not None else set())
        # once the engine has them, nothing is left to do
        s.timers = {j: replace(t, due=at.get(j, t.due)) for j, t in s.timers.items()}
        s.tasks = [replace(t, due=due) for t in s.tasks]
        assert await s.timers_off() == {} and s.dues_off() == []

    asyncio.run(check())


@pytest.mark.parametrize(
    ("counts", "since", "expected"),
    [
        ("calendar", "due", AGREED + 2 * DAY),
        ("working", "due", AGREED + 3 * DAY),  # not the Sunday
        ("calendar", "created", AGREED),  # its own time is long before the agreed date
    ],
)
def test_an_ending_counts_its_own_days_from_the_agreed_date(
    counts: str, since: str, expected: datetime
) -> None:
    async def check() -> None:
        s = await step("working", counts, since, agreed=True)
        assert await s.ending() == expected

    asyncio.run(check())


def test_an_ending_its_release_has_but_the_engine_doesnt_show_is_missing() -> None:
    async def check() -> None:
        s = await step()
        assert not s.ending_missing() and s.does == "close_case"
        assert replace(s, timers={}).ending_missing() and replace(s, timers={}).does is None
        assert not replace(s, timers={}, plan=Plan()).ending_missing()

    asyncio.run(check())


# --- who decides ----------------------------------------------------------------------------------

LEVELS = [{"n": 1, "name": "One"}, {"n": 2, "name": "Two"}, {"n": 3, "name": "Three"}]


def person(admin: bool = False, **levels: int) -> Who:
    return Who(uuid.uuid4(), levels, set(), admin)


OMAR, MEENA, RAVI, DEV = person(legal=1), person(legal=2), person(legal=3), person(admin=True)
ASHA = person(design=3)
EVERYONE = {w.id: w for w in (OMAR, MEENA, RAVI, DEV, ASHA)}
RUNGS = [
    {"who": "level_above", "max_days": 3},
    {"who": "top_level", "max_days": 15},
    {"who": "client_admins"},
]


def ladder(extend: Any, held: Any = None, on_hold: bool = False, holder: Who = OMAR) -> Ladder:
    lv = [{**x, "sees": "department"} for x in LEVELS]
    workflow = {
        "org": {"departments": [{"key": k, "name": k, "levels": lv} for k in ("legal", "design")]},
        "flows": [
            {
                "key": "launch",
                "controls": {"hold": {"by": "client_admins", "extend_by": held}},
                **({"extend_by": extend} if extend else {}),
                "stages": [
                    {
                        "key": "papers_stage",
                        "department": "legal",
                        "tasks": [
                            {"id": "papers", "performer": {"department": "legal", "level": 1}}
                        ],
                    }
                ],
            }
        ],
    }
    open_ = Task("t1", "papers", "p1", "d1", OPENED, NOW, str(holder.id), None, False)
    found = more_time.ladder_of(
        None,
        workflow,
        CASE,
        [open_],
        on_hold,
        {holder.id: holder.levels},  # type: ignore[arg-type]
    )
    found.active, found.everyone = workflow, EVERYONE
    found.facts = dict.fromkeys(EVERYONE, takeover.NOTHING)
    return found


@pytest.mark.parametrize(
    ("days", "rung", "asked"),
    [
        (3, 0, {MEENA.id, RAVI.id}),
        (4, 1, {RAVI.id}),
        (15, 1, {RAVI.id}),
        (16, 2, {DEV.id}),
    ],
)
def test_the_size_decides_who_is_asked_first(days: int, rung: int, asked: set[uuid.UUID]) -> None:
    async def check() -> None:
        steps = ladder({"rungs": RUNGS})
        assert await steps.first(days) == (rung, asked)
        # never the one who asks, nor whoever was asked already: the next rung then
        assert (await steps.first(3, 1, {MEENA.id, RAVI.id})) == (2, {DEV.id})
        assert steps.most() is None

    asyncio.run(check())


def test_nobody_is_on_a_rung_for_a_step_they_hold() -> None:
    async def check() -> None:
        steps = ladder({"rungs": RUNGS}, holder=MEENA)
        assert await steps.of(MEENA) == []
        assert await steps.first(1) == (0, {RAVI.id})  # above the level of whoever holds it
        assert await steps.of(ASHA) == []  # another department

    asyncio.run(check())


def test_past_the_last_rung_the_client_admins_are_asked() -> None:
    async def check() -> None:
        steps = ladder({"rungs": RUNGS[:2]})
        assert await steps.first(99) == (2, {DEV.id}) and steps.most() == 15
        past = row("asked", rung=2)
        assert more_time.last_word(steps, DEV, past) and await more_time.decides(steps, DEV, past)
        assert not more_time.last_word(steps, DEV, replace(past, rung=1))
        assert not await more_time.decides(steps, DEV, replace(past, rung=1))
        assert not await more_time.decides(steps, RAVI, replace(past, asked_by=RAVI.id))

    asyncio.run(check())


def test_an_admin_asked_before_a_hold_has_no_say_during_it() -> None:
    """The worker asks the hold's own people within a minute; if it is down, much later."""

    async def check() -> None:
        before = row("asked", rung=2)
        assert more_time.last_word(ladder({"rungs": RUNGS[:2]}), DEV, before)
        held = ladder({"rungs": RUNGS[:2]}, held="top_level", on_hold=True)
        assert not more_time.last_word(held, DEV, before)
        assert not await more_time.decides(held, DEV, before)
        assert await more_time.decides(held, RAVI, before)
        # nobody else of the hold's people: the client admins (#720, point 4)
        nobody = ladder(None, held="top_level", on_hold=True, holder=RAVI)
        assert await nobody.first(5) == (1, {DEV.id})
        assert more_time.last_word(nobody, DEV, row("asked", rung=1, on_hold=True))

    asyncio.run(check())


def test_a_steps_own_exception_wins_over_its_stages_and_a_hold_over_both() -> None:
    top, above = {"rungs": [{"who": "top_level"}]}, {"rungs": [{"who": "level_above"}]}
    policy = {"rungs": RUNGS, "exceptions": [{"stage": "papers_stage", **above}]}
    assert ladder(policy).rungs == above["rungs"]
    policy["exceptions"].append({"step": "papers", **top})
    assert ladder(policy).rungs == top["rungs"]
    assert ladder(policy, on_hold=True).rungs == [more_time.ADMINS]
    assert ladder(policy, held="top_level", on_hold=True).rungs == [{"who": "top_level"}]
    assert ladder(None).rungs == [{"who": None}]  # whoever may reassign the step
