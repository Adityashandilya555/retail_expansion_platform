"""Issue 720 on the engine and a client's vault (`-m integration`): one open step is given more
time, asked about, refused, held, and ended too early."""

import asyncio
import copy
import json
import uuid
from collections import Counter
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from typing import Any
from uuid import UUID
from zoneinfo import ZoneInfo

import httpx
import pytest
from sqlalchemy import event

from zm_api import (
    archives,
    case_controls,
    cases,
    cases_routes,
    more_time,
    my_attention,
    reassign,
    scope,
    tasks,
    team,
    workdays,
)
from zm_api import more_time_routes as routes
from zm_api.deadlines import Calendars
from zm_api.errors import Conflict, Forbidden, NotFound, UnprocessableContent
from zm_api.more_time import Answer, Ask
from zm_api.operaton import OperatonError
from zm_compiler import compile
from zm_schema import WorkflowV1
from zm_worker import notify
from zm_worker import working_days as wd

from .test_hold_clock_engine import AUTH, DAY, L1, REST, World, _with_case, workflow
from .test_working_days import doc
from .test_working_days_engine import _at

pytestmark = pytest.mark.integration
SAME = timedelta(minutes=2)
WHY = "the landlord is travelling"


class People:
    """Meena (L2), Ravi (L3), Omar (L1) and an admin with no department; the steps are L1's."""

    def __init__(self, w: World) -> None:
        self.w, self.ids = w, dict[str, UUID]()
        for name, level in (("meena", 2), ("ravi", 3), ("omar", 1), ("admin", None)):
            (uid,) = w.vault.execute(
                "insert into app.users (email, name, status, is_client_admin)"
                " values (%s, %s, 'active', %s) returning id",
                [f"{name}-{uuid.uuid4().hex[:8]}@example.test", name.title(), level is None],
            ).fetchone()
            self.ids[name] = uid
            if level:
                w.vault.execute(
                    "insert into app.memberships (user_id, department, level)"
                    " values (%s, 'bd', %s)",
                    [uid, level],
                )

    def __getattr__(self, name: str) -> UUID:
        return self.ids[name]


def flow(
    clock: str | None = None, extend: Any = None, held: Any = None, **slas: Any
) -> dict[str, Any]:
    raw = workflow(clock)
    raw["org"]["departments"][0]["levels"].append({"n": 3, "name": "Head"})
    f = raw["flows"][0]
    if extend is not None:
        f["extend_by"] = extend
    if held is not None:
        f["controls"]["hold"]["extend_by"] = held
    for (step,) in f["stages"][0]["tasks"][0]["lanes"]:
        if step["id"] in slas:
            step["sla"] = slas[step["id"]]
    return raw


LIMITS = {
    "rungs": [
        {"who": "level_above", "max_days": 3},
        {"who": "top_level", "max_days": 15},
        {"who": "client_admins"},
    ]
}


def run(
    raw: dict[str, Any], check: Callable[[World, People], Awaitable[None]], **more: Any
) -> None:
    async def with_people(w: World) -> None:
        people, everyone = People(w), reassign.people

        async def ours(ctx: Any) -> Any:  # not those other suites left in the vault
            mine = set(people.ids.values())
            return {u: x for u, x in (await everyone(ctx)).items() if u in mine}

        try:
            with pytest.MonkeyPatch.context() as patch:
                patch.setattr(reassign, "people", ours)
                await check(w, people)
        finally:
            w.vault.execute("delete from app.users where id = any(%s)", [list(people.ids.values())])

    asyncio.run(_with_case(raw, with_people, **more))


async def task(w: World, key: str) -> dict[str, Any]:
    found = await w.op.all_tasks({"processInstanceBusinessKey": w.case.code})
    return next(t for t in found if t["taskDefinitionKey"] == key)


def ends(day: date, w: World) -> datetime:
    """The end of that day for the client."""
    return workdays.date_due(day, "calendar", workdays.WorkCalendar.of(doc(flow()).org.calendar))


def today() -> date:
    return datetime.now(workdays.WorkCalendar.of(doc(flow()).org.calendar).tz).date()


@contextmanager
def holiday(w: World, day: date) -> Iterator[None]:
    w.vault.execute("insert into app.holidays (date, name) values (%s, 'Bandh')", [day])
    try:
        yield
    finally:
        w.vault.execute("delete from app.holidays where date = %s", [day])


def told(w: World, kind: str) -> list[set[str]]:
    found = w.vault.execute(
        "select payload from app.events where case_id = %s and kind = %s order by id",
        [w.case.id, kind],
    )
    return [set(p["tell"]) for (p,) in found]


def test_an_agreed_date_moves_the_due_date_and_what_counts_from_it_and_stays() -> None:
    sla = {
        "due": "P2D",
        "remind": ["P1D"],
        "escalate": [
            {"after": "P1D", "from": "due", "to": "next_level"},
            {"after": "P4D", "from": "created", "to": "next_level"},
        ],
        "on_breach": {"after": "P3D", "from": "due", "do": "close_case"},
    }

    async def check(w: World, p: People) -> None:
        t, before = await task(w, "plain"), await w.dues()
        seen = await more_time.look(w.ctx, p.meena, t["id"])
        ask = Ask(False, days=10)
        chosen = await more_time.choose(seen, ask)
        assert chosen.gives and chosen.new.days == 8  # from the day it is due now
        row, given = await more_time.give(w.ctx, p.meena, t["id"], ask, WHY)
        assert given and row.state == "done" and row.new_due == chosen.new.due
        due = ends(today() + 10 * DAY, w)
        assert row.new_due == due and abs(chosen.new.ending - due - 3 * DAY) < SAME
        after = await w.dues()
        want = {"plain": due, "plain_breach/DURATION": due + 3 * DAY}
        for name, at in want.items():
            assert abs(after[name] - at) < SAME, (name, after[name], at)
        timers = [_at(j["dueDate"]) for j in await w.jobs()]
        assert any(abs(at - due - DAY) < SAME for at in timers)  # counts from the due date
        opened = _at(t["created"])
        assert any(abs(at - opened - 4 * DAY) < SAME for at in timers)  # from the opening
        for name in before.keys() - {"plain", "plain_breach/DURATION", "plain/DURATION"}:
            assert after[name] == before[name]  # the other steps
        # nothing of it follows a holiday, or any other pass
        with holiday(w, today() + 3 * DAY):
            for _ in range(2):
                await wd.follow_dates(w.ctx)
                await wd.adjust(w.ctx)
                await wd.follow_holidays(w.ctx)
                assert await more_time.follow(w.ctx) == {}
            again = await w.dues()
            assert {k: again[k] for k in want} == {k: after[k] for k in want}
        # something else moved them: the next pass puts them back
        for j in await w.jobs():
            if abs(_at(j["dueDate"]) - due - 3 * DAY) < SAME:
                await w.op.set_job_due(j["id"], opened + 5 * DAY)
        await w.op.set_task_due(t["id"], opened + 2 * DAY)
        assert await more_time.follow(w.ctx) == {"time_set": 1}
        again = await w.dues()
        assert all(abs(again[k] - at) < SAME for k, at in want.items())
        # a second one counts from there, and keeps the first date
        row, _ = await more_time.give(w.ctx, p.meena, t["id"], Ask(False, days=12), "again")
        assert row.days == 2 and row.old_due == due and abs(row.first_due - opened - 2 * DAY) < SAME

    run(flow(plain=sla), check)


def test_days_off_are_skipped_only_when_asked_for() -> None:
    async def check(w: World, p: People) -> None:
        cal = workdays.WorkCalendar.of(doc(flow()).org.calendar)
        t = await task(w, "worked")
        with holiday(w, wd_next(cal)):
            seen = await more_time.look(w.ctx, p.meena, t["id"])
            here = seen.step.cal
            plain = await more_time.new_date(seen.step, Ask(False, days=9))
            skips = await more_time.new_date(seen.step, Ask(True, days=9))
        assert plain.due == ends(today() + 9 * DAY, w)
        day = today()
        for _ in range(9):
            day += DAY
            while not here.working(day):
                day += DAY
        assert skips.due == ends(day, w) and day > today() + 9 * DAY

    run(flow(), check)


def wd_next(cal: workdays.WorkCalendar) -> date:
    day = today() + DAY
    while not cal.working(day):
        day += DAY
    return day


def test_an_ending_never_comes_before_the_agreed_date() -> None:
    """One counted from the opening, in calendar days, and one in working days."""
    end = {"after": "P3D", "from": "created", "do": "close_case"}
    plain = {"due": "P2D", "on_breach": end}
    worked = {"due": "P2D", "count": "working", "on_breach": end}

    async def check(w: World, p: People) -> None:
        before = await w.dues()
        for key in ("plain", "worked"):
            t = await task(w, key)
            row, _ = await more_time.give(w.ctx, p.meena, t["id"], Ask(False, days=20), WHY)
            assert row.state == "done"
            assert abs((await w.dues())[f"{key}_breach/DURATION"] - row.new_due) < SAME
        assert before.keys() == (await w.dues()).keys()

    run(flow(plain=plain, worked=worked), check)


def test_what_cant_be_extended_says_why() -> None:
    async def check(w: World, p: People) -> None:
        dated, t = await task(w, "dated"), await task(w, "plain")
        with pytest.raises(Conflict, match="Inspection"):
            await more_time.give(w.ctx, p.meena, dated["id"], Ask(False, days=9), WHY)
        with pytest.raises(UnprocessableContent, match="after the one"):
            await more_time.give(w.ctx, p.meena, t["id"], Ask(False, days=1), WHY)
        with pytest.raises(UnprocessableContent, match="still to come"):
            await more_time.give(w.ctx, p.meena, t["id"], Ask(False, day=today() - DAY), WHY)
        with pytest.raises(NotFound):
            await more_time.look(w.ctx, p.meena, str(uuid.uuid4()))
        worked = await task(w, "worked")  # no due date
        seen = await more_time.look(w.ctx, p.meena, worked["id"])
        assert seen.due is None and seen.why_not == more_time.NO_DUE
        assert not w.vault.execute(
            "select 1 from app.deadline_extensions where case_id = %s", [w.case.id]
        ).fetchall()

    run(flow(worked={"escalate": [{"after": "P1D", "from": "created", "to": "next_level"}]}), check)


def test_the_size_decides_who_gives_it() -> None:
    """Limits 3, 15 and none: all the extensions of a step together; never to one's own step."""
    sla = {"due": "P1D", "on_breach": {"after": "P2D", "from": "due", "do": "close_case"}}

    async def check(w: World, p: People) -> None:
        t = await task(w, "plain")

        async def rung(who: UUID, days: int) -> tuple[bool, int, set[UUID]]:
            chosen = await more_time.choose(
                await more_time.look(w.ctx, who, t["id"]), Ask(False, days=days)
            )
            return chosen.gives, chosen.rung, chosen.deciders

        # due tomorrow: 3 days from today are 2 more
        assert await rung(p.omar, 3) == (False, 0, {p.meena, p.ravi})
        assert await rung(p.omar, 6) == (False, 1, {p.ravi})
        assert await rung(p.omar, 21) == (False, 2, {p.admin})
        assert (await rung(p.meena, 3))[0] and not (await rung(p.meena, 6))[0]
        assert (await rung(p.admin, 21))[0]
        row, given = await more_time.give(w.ctx, p.meena, t["id"], Ask(False, days=3), WHY)
        assert given and row.days == 2
        assert await rung(p.omar, 5) == (False, 1, {p.ravi})  # 2 more after 2 are 4
        # whoever holds it gives it nothing, and a rung with nobody else is passed over
        await w.op.set_assignee(t["id"], str(p.ravi))
        assert await rung(p.ravi, 6) == (False, 2, {p.admin})
        w.vault.execute("update app.users set is_client_admin = false where id = %s", [p.admin])
        with pytest.raises(Conflict, match="Nobody else"):
            await rung(p.ravi, 6)

    run(flow(extend=LIMITS, plain=sla), check)


def test_no_more_than_the_last_limit() -> None:
    limits = {"rungs": [{"who": "level_above", "max_days": 3}]}

    async def check(w: World, p: People) -> None:
        t = await task(w, "plain")
        with pytest.raises(UnprocessableContent, match="At most 3 more days"):
            await more_time.give(w.ctx, p.meena, t["id"], Ask(False, days=9), WHY)

    run(flow(extend=limits), check)


def test_a_request_holds_the_ending_back_until_it_is_answered() -> None:
    sla = {"due": "P1D", "on_breach": {"after": "PT1H", "from": "due", "do": "close_case"}}

    async def check(w: World, p: People) -> None:
        t = await task(w, "plain")
        ending = (await w.dues())["plain_breach/DURATION"]
        row, given = await more_time.give(w.ctx, p.omar, t["id"], Ask(False, days=3), WHY)
        assert (
            not given
            and row.state == "asked"
            and told(w, "more_time_asked") == [{str(p.meena), str(p.ravi)}]
        )
        waits = (await w.dues())["plain_breach/DURATION"]
        assert abs(waits - max(ending, row.answer_by + more_time.OUTAGE)) < SAME
        assert abs((await w.dues())["plain"] - _at(t["due"])) < SAME  # the due date stands
        with pytest.raises(Conflict, match="already"):
            await more_time.give(w.ctx, p.meena, t["id"], Ask(False, days=3), WHY)
        with pytest.raises(Forbidden):
            await more_time.answer(w.ctx, p.omar, row.id, Answer(True))
        with pytest.raises(UnprocessableContent):
            await more_time.answer(w.ctx, p.meena, row.id, Answer(False))
        no = await more_time.answer(w.ctx, p.meena, row.id, Answer(False, note="not this time"))
        assert no.state == "refused" and told(w, "more_time_refused") == [{str(p.omar)}]
        assert abs((await w.dues())["plain_breach/DURATION"] - ending) < SAME
        with pytest.raises(Conflict, match="answered already"):
            await more_time.answer(w.ctx, p.ravi, row.id, Answer(True))
        # asked again, fewer days are given, by someone higher up
        row, _ = await more_time.give(w.ctx, p.omar, t["id"], Ask(False, days=4), WHY)
        yes = await more_time.answer(
            w.ctx, p.ravi, row.id, Answer(True, Ask(False, days=2), "two will do")
        )
        assert yes.state == "done" and yes.new_due == ends(today() + 2 * DAY, w) and yes.days == 1
        assert abs((await w.dues())["plain_breach/DURATION"] - yes.new_due - DAY / 24) < SAME
        assert told(w, "more_time_given") == [{str(p.omar), str(p.meena), str(p.ravi)}]

    run(flow(extend=LIMITS, plain=sla), check)


def test_no_answer_goes_up_once_and_then_the_step_ends() -> None:
    sla = {"due": "P1D", "on_breach": {"after": "PT1H", "from": "due", "do": "close_case"}}

    async def check(w: World, p: People) -> None:
        t = await task(w, "plain")
        ending = (await w.dues())["plain_breach/DURATION"]
        row, _ = await more_time.give(w.ctx, p.omar, t["id"], Ask(False, days=3), WHY)
        silent = "update app.deadline_extensions set answer_by = now() - interval '1 second'"
        await tell(w)
        assert (await more_time.follow(w.ctx))["time_asked_on"] == 0
        # the last moment to answer goes by, and the engine's own clock with it
        away = request(w, row.id)[1] - datetime.now(UTC) + timedelta(seconds=1)
        days_pass(w, away)
        ending -= away
        await asyncio.sleep(3)  # the worker comes round a little later
        assert (await more_time.follow(w.ctx))["time_asked_on"] == 1
        assert told(w, "more_time_asked")[1] == {str(p.admin)}  # Ravi was asked with Meena
        (rung, by) = w.vault.execute(
            "select rung, answer_by from app.deadline_extensions where id = %s", [row.id]
        ).fetchone()
        waits = (await w.dues())["plain_breach/DURATION"]
        assert rung == 2 and abs(waits - max(ending, by + more_time.OUTAGE)) < SAME
        await tell(w)
        w.vault.execute(f"{silent} where id = %s", [row.id])
        await more_time.follow(w.ctx)
        if (left := ending - datetime.now(UTC)) > timedelta(0):
            assert abs((await w.dues())["plain_breach/DURATION"] - ending) < SAME
            days_pass(w, left)
        assert len(told(w, "more_time_asked")) == 2
        # the ending's time comes: it wins, and the asker is told
        for _ in range(60):
            if await cases.status_of(w.ctx, w.case) == "closed":
                break
            await asyncio.sleep(0.5)
        assert (await more_time.follow(w.ctx))["time_too_late"] == 1
        assert told(w, "more_time_too_late") == [{str(p.omar)}]

    limits = {
        "rungs": [
            {"who": "level_above", "max_days": 3},
            {"who": "top_level", "max_days": 15},
            {"who": "client_admins"},
        ]
    }
    run(flow(extend=limits, plain=sla), check)


def test_the_ending_fires_at_the_same_moment() -> None:
    """One wins, and the row says which."""
    sla = {"due": "P1D", "on_breach": {"after": "PT1H", "from": "due", "do": "close_case"}}

    async def check(w: World, p: People) -> None:
        t = await task(w, "plain")
        ending = (await w.dues())["plain_breach/DURATION"]
        job = next(j for j in await w.jobs() if abs(_at(j["dueDate"]) - ending) < SAME)
        await w.op.set_job_due(job["id"], datetime.now(UTC) + timedelta(seconds=1))
        row, given = await more_time.give(w.ctx, p.meena, t["id"], Ask(False, days=3), WHY)
        assert given and row.state in ("agreed", "too_late")  # never sure so near to it
        await asyncio.sleep(8)
        gone = await cases.status_of(w.ctx, w.case) == "closed"
        w.vault.execute(
            "update app.deadline_extensions set decided_at = decided_at - interval '1 minute'"
            " where id = %s",
            [row.id],
        )
        await more_time.follow(w.ctx)
        (state,) = w.vault.execute(
            "select state from app.deadline_extensions where id = %s", [row.id]
        ).fetchone()
        assert state == ("too_late" if gone else "done")
        assert told(w, "more_time_too_late") == ([{str(p.meena)}] if gone else [])

    run(flow(plain=sla), check)


@pytest.mark.parametrize("clock", [None, "keep_running"])
def test_time_given_on_hold_is_right_once_the_site_resumes(clock: str | None) -> None:
    sla = {"due": "P2D", "on_breach": {"after": "P3D", "from": "due", "do": "close_case"}}
    worked = {**sla, "count": "working"}

    async def check(w: World, p: People) -> None:
        early = await task(w, "worked")  # agreed before the hold
        first, _ = await more_time.give(w.ctx, p.meena, early["id"], Ask(False, days=20), WHY)
        await case_controls.hold_case(w.ctx, w.case, "landlord", None)
        w.vault.execute(
            "update app.case_controls set at = at - interval '10 days' where case_id = %s",
            [w.case.id],
        )
        t = await task(w, "plain")
        assert not (await more_time.look(w.ctx, p.meena, t["id"])).rungs  # the usual one
        row, given = await more_time.give(w.ctx, p.ravi, t["id"], Ask(False, days=30), WHY)
        assert given and row.state == "done"  # nothing of a held case fires
        agreed = ends(today() + 30 * DAY, w)
        assert row.new_due == agreed
        shown = {i.name: i.due for i in await w.inbox()}
        assert abs(shown["plain"] - agreed) < SAME
        # as if it had been given six days into the hold
        w.vault.execute(
            "update app.deadline_extensions set decided_at = decided_at - interval '4 days'"
            " where id = %s",
            [row.id],
        )
        await case_controls.resume_case(w.ctx, w.case, None, None)
        rest = 4 * DAY if clock is None else 0 * DAY  # the hold's rest moves it
        dues = await w.dues()
        assert abs(dues["plain"] - agreed - rest) < SAME
        assert abs(dues["plain_breach/DURATION"] - agreed - rest - 3 * DAY) < SAME
        before = dues["worked"]
        await wd.follow_dates(w.ctx)
        await wd.adjust(w.ctx)
        await wd.follow_holidays(w.ctx)
        await more_time.follow(w.ctx)
        again = await w.dues()
        assert abs(again["worked"] - before) < SAME and abs(again["plain"] - dues["plain"]) < SAME
        assert abs(again["worked"] - first.new_due) < SAME
        assert await cases.status_of(w.ctx, w.case) == "open"

    held = [{"department": "bd", "level": 3}]
    run(flow(clock, held=held, plain=sla, worked=worked), check)


def test_on_hold_the_client_admin_decides_when_nobody_is_set() -> None:
    async def check(w: World, p: People) -> None:
        t = await task(w, "plain")
        row, _ = await more_time.give(w.ctx, p.omar, t["id"], Ask(False, days=3), WHY)
        await case_controls.hold_case(w.ctx, w.case, "landlord", None)
        # a request still waiting goes to whoever decides now
        assert (await more_time.follow(w.ctx))["time_asked_on"] == 1
        assert told(w, "more_time_asked")[-1] == {str(p.admin)}
        with pytest.raises(Forbidden):
            await more_time.answer(w.ctx, p.ravi, row.id, Answer(True))
        done = await more_time.answer(w.ctx, p.admin, row.id, Answer(True))
        assert done.state == "done"

    run(flow(extend=LIMITS), check)


def test_a_restore_keeps_an_agreed_date_as_far_away_as_it_was() -> None:
    sla = {"due": "P2D", "on_breach": {"after": "P3D", "from": "due", "do": "close_case"}}

    async def check(w: World, p: People) -> None:
        t = await task(w, "plain")
        row, _ = await more_time.give(w.ctx, p.meena, t["id"], Ask(False, days=9), WHY)
        code = w.case.code
        with pytest.MonkeyPatch.context() as patch:

            async def may(*_: Any, **__: Any) -> dict[str, Any]:
                return {"open": True}

            patch.setattr(archives, "allowed", may)
            await archives.archive_case(w.ctx, code, "on ice", by=uuid.uuid4())
            w.vault.execute(
                "update app.cases set archived_at = archived_at - interval '4 days'"
                " where code = %s",
                [code],
            )
            w.vault.execute(
                "update app.deadline_extensions set decided_at = decided_at - interval '5 days'"
                " where id = %s",
                [row.id],
            )
            await archives.restore_case(w.ctx, code, None, by=None)
        dues = await w.dues()
        assert abs(dues["plain"] - row.new_due - 4 * DAY) < SAME
        assert abs(dues["plain_breach/DURATION"] - row.new_due - 7 * DAY) < SAME
        assert await more_time.follow(w.ctx) == {}

    run(flow(plain=sla), check)


def test_an_approval_by_two_people_moves_for_both() -> None:
    raw = flow()
    (step,) = raw["flows"][0]["stages"][0]["tasks"][0]["lanes"][1]
    step["approval"] = {
        "chain": [{"approver": L1, "mode": "all", "of": 2}],
        "sla": {"due": "P2D", "on_breach": {"after": "P1D", "from": "due", "do": "reject"}},
    }

    async def check(w: World, p: People) -> None:
        await w.op.complete((await task(w, "worked"))["id"], {})
        mine = {"processInstanceBusinessKey": w.case.code}

        async def step() -> list[dict[str, Any]]:
            return await w.op.all_tasks({**mine, "taskDefinitionKeyLike": "worked__appr%"})

        one, other = await step()
        await w.op.set_assignee(other["id"], str(p.meena))  # she holds the other half
        assert not (await more_time.look(w.ctx, p.meena, one["id"])).rungs
        row, _ = await more_time.give(w.ctx, p.ravi, one["id"], Ask(False, days=9), WHY)
        assert row.task_ids == sorted([one["id"], other["id"]]) and row.state == "done"
        assert all(abs(_at(t["due"]) - row.new_due) < SAME for t in await step())
        (breach,) = [v for k, v in (await w.dues()).items() if "_breach/" in k and "appr" in k]
        assert abs(breach - row.new_due - DAY) < SAME
        both = await more_time.endings_by(w.ctx, row.task_ids, breach + DAY)
        assert both.keys() == {one["id"], other["id"]}
        await w.op.complete(one["id"], {f"{one['taskDefinitionKey']}_outcome": "approve"})
        assert await more_time.follow(w.ctx) == {}  # the other half still has it

    run(raw, check)


def test_only_the_chosen_item_of_a_repeated_step_moves() -> None:
    raw = flow()
    sla = {"due": "P2D", "on_breach": {"after": "P1D", "from": "due", "do": "close_case"}}
    raw["fields"]["shops"] = {
        "type": "multi_select",
        "label": "Shops",
        "options": [{"id": "a", "label": "A"}, {"id": "b", "label": "B"}],
    }
    raw["forms"]["start"]["sections"][0]["rows"].append([{"field": "shops"}])
    stage = raw["flows"][0]["stages"][0]
    visit = {"id": "visit", "name": "Visit", "performer": L1, "sla": sla}
    stage["tasks"] = [{"key": "each", "for_each": "shops", "steps": [visit]}]

    async def check(w: World, p: People) -> None:
        found = await w.op.all_tasks({"processInstanceBusinessKey": w.case.code})
        one, other = [t for t in found if t["taskDefinitionKey"] == "visit"]
        row, _ = await more_time.give(w.ctx, p.meena, one["id"], Ask(False, days=9), WHY)
        assert row.task_ids == [one["id"]] and row.state == "done"
        now = {
            t["id"]: _at(t["due"])
            for t in await w.op.all_tasks({"processInstanceBusinessKey": w.case.code})
        }
        assert abs(now[one["id"]] - row.new_due) < SAME and now[other["id"]] == _at(other["due"])
        breaches = sorted(_at(j["dueDate"]) for j in await w.jobs())
        assert abs(breaches[-1] - row.new_due - DAY) < SAME
        assert abs(breaches[0] - _at(other["due"]) - DAY) < SAME

    run(raw, check, steps=2, shops_count="2")


def test_given_as_someone_reassigns_it_both_stand() -> None:
    async def check(w: World, p: People) -> None:
        t = await task(w, "plain")

        async def hand_over() -> None:
            async with reassign.moving(w.ctx, w.case.id):
                await asyncio.sleep(0.3)
                await w.op.set_assignee(t["id"], str(p.omar))

        (row, _), _ = await asyncio.gather(
            more_time.give(w.ctx, p.meena, t["id"], Ask(False, days=9), WHY), hand_over()
        )
        now = await task(w, "plain")
        assert now["assignee"] == str(p.omar) and abs(_at(now["due"]) - row.new_due) < SAME

    run(flow(), check)


@pytest.mark.parametrize("by", ["every form", "the start form"])
def test_who_asked_isnt_told_when_a_hidden_field_says_who_holds_the_step(by: str) -> None:
    """The step's own dialog and Needs attention, also to who decides on the time but may not hand
    the step on; the activity: `test_taken_unit`."""
    raw = flow(plain={"due": "P2D"}, extend=LIMITS)
    raw["fields"]["payer"] = {"type": "user", "label": "Payer", "required": True}
    raw["forms"]["start"]["sections"].append(
        {
            "key": "who",
            "title": "Who",
            "rows": [[{"field": "payer"}]],
            "hidden_below_level": {"department": "bd", "level": 2},
        }
    )
    (plain,) = [
        s for (s,) in raw["flows"][0]["stages"][0]["tasks"][0]["lanes"] if s["id"] == "plain"
    ]
    plain["performer"] = {"from_field": "payer"}
    if by == "the start form":  # the step's own shows it to everybody
        shown = {"key": "who", "title": "Who", "rows": [[{"field": "payer"}]]}
        raw["forms"]["plain"] = {"sections": [shown]}
        plain["form"] = "plain"

    async def check(w: World, p: People) -> None:
        t = await task(w, "plain")
        await w.op.set_assignee(t["id"], str(p.omar))
        (bina,) = w.vault.execute(
            "insert into app.users (email, name, status) values (%s, 'Bina', 'active')"
            " returning id",
            [f"bina-{uuid.uuid4().hex[:8]}@example.test"],
        ).fetchone()
        p.ids["bina"] = bina
        w.vault.execute(
            "insert into app.memberships (user_id, department, level) values (%s, 'bd', 1)", [bina]
        )
        await more_time.give(w.ctx, p.omar, t["id"], Ask(False, days=20), WHY)
        people = ((bina, None), (p.admin, None), (p.omar, "Omar"), (p.meena, "Omar"))
        for who, name in people:
            request = (await routes.get_more_time(w.ctx, who, t["id"])).request
            assert request and request.by_name == name, who
        for who, kind, name in ((p.admin, "decide", None), (p.omar, "asked", "Omar")):
            (waits,) = await routes.my_needs_attention(w.ctx, who)
            assert waits.request and (waits.kind, waits.request.by_name) == (kind, name)

    for level in raw["org"]["departments"][0]["levels"]:
        level["scope"] = "department"
    run(raw, check, payer=str(uuid.uuid4()))


def test_what_each_person_is_shown() -> None:
    """The dialog's reads, the history and Needs attention; nothing of a site one may not see."""
    sla = {"due": "P1D", "on_breach": {"after": "PT1H", "from": "due", "do": "close_case"}}

    async def check(w: World, p: People) -> None:
        t = await task(w, "plain")
        w.vault.execute("update app.releases set active = version = %s", [w.case.release_version])

        async def attention(who: UUID, now: datetime | None = None) -> list[tuple[str, str]]:
            return [(i.kind, i.task.name) for i in await my_attention.items(w.ctx, who, now)]

        seen = await routes.get_more_time(w.ctx, p.meena, t["id"])
        assert seen.may and seen.left == 3 and seen.ending_does == "close_case"
        assert seen.agreed is None and not seen.skip_days_off
        want = await routes.preview_more_time(w.ctx, p.omar, t["id"], days=3)
        assert (want.gives, want.deciders, want.days) == (False, ["Meena", "Ravi"], 2)
        assert want.due == ends(today() + 3 * DAY, w) and want.ending == want.due + DAY / 24
        sent = await routes.give_more_time(
            w.ctx, p.omar, t["id"], routes.MoreTimeIn(days=3, reason=WHY)
        )
        assert sent.state == "asked" and sent.deciders == ["Meena", "Ravi"]
        assert await attention(p.meena) == [("decide", "plain")]
        assert await attention(p.omar) == [("asked", "plain")]
        assert await attention(p.admin) == []  # not asked
        (waits,) = await routes.my_needs_attention(w.ctx, p.ravi)
        assert waits.request and waits.request.may_answer and waits.request.by_name == "Omar"
        answer = routes.MoreTimeAnswer(
            yes=True, when=routes.MoreTimeWhen(days=2), note="two will do"
        )
        done = await routes.answer_more_time(w.ctx, p.meena, waits.request.id, answer)
        assert done.state == "done" and await attention(p.ravi) == []
        line = (await routes.get_more_time(w.ctx, p.omar, t["id"])).agreed
        assert line and line.by_name == "Meena" and line.due == ends(today() + 2 * DAY, w)
        assert abs(line.was - _at(t["due"])) < SAME
        # as its days go by: about to end, late, and never taken
        assert ("ending", "plain") in await attention(p.meena, line.due - DAY / 2)
        assert ("ending", "plain") in await attention(p.omar, line.due + DAY)
        assert ("not_taken", "worked") in await attention(p.meena, datetime.now(UTC) + 9 * DAY)
        async with w.ctx.db.connect() as conn:
            rows = await cases._more_time(conn, w.case.id)
        events = cases.more_time_events(rows, flow(), flow()["flows"][0], ())
        assert [(e.action, e.by_name) for e in events] == [("asked", "Omar"), ("given", "Meena")]
        dates = [datetime.fromisoformat(e.new) for e in events]
        assert dates == [ends(today() + 3 * DAY, w), line.due]  # what was asked for, and given
        found = await cases.get_case(w.ctx, p.meena, w.case.code)
        assert sum(e.kind == "more_time" for e in found.events) == 2

        async def offered(who: UUID) -> set[str]:
            found = await cases.get_case(w.ctx, who, w.case.code)
            return {x["name"] for x in cases_routes._steps(found) if x["more_time"]}

        # the last rung is the client admins', who have no part in the step itself
        assert "plain" in await offered(p.admin) and "plain" in await offered(p.meena)
        count = await my_attention.extended(w.ctx)
        assert count.open >= 1 and count.month >= 1
        # someone who may not see the site
        w.vault.execute("update app.memberships set department = 'hr' where user_id = %s", [p.ravi])
        assert await attention(p.ravi, datetime.now(UTC) + 9 * DAY) == []
        with pytest.raises(NotFound):
            await routes.get_more_time(w.ctx, p.ravi, t["id"])
        with pytest.raises(NotFound):
            await more_time.answer(w.ctx, p.ravi, waits.request.id, Answer(True))

    no_due = {"escalate": [{"after": "P1D", "from": "created", "to": "next_level"}]}
    raw = flow(extend=LIMITS, plain=sla, worked=no_due)
    for level in raw["org"]["departments"][0]["levels"]:
        level["scope"] = "department"
    run(raw, check)


def test_the_notices() -> None:
    """Each reaches the people it names, in the app and by mail, with words and a link."""
    sla = {"due": "P1D"}

    async def check(w: World, p: People) -> None:
        t = await task(w, "plain")
        row, _ = await more_time.give(w.ctx, p.omar, t["id"], Ask(False, days=3), WHY)
        await more_time.answer(w.ctx, p.ravi, row.id, Answer(False, note="ask legal first"))
        await more_time.give(w.ctx, p.ravi, t["id"], Ask(False, days=9), "a second look")
        await notify.fan_out(w.ctx, Counter())
        rows = w.vault.execute(
            "select u.name, n.channel, n.title, n.link, e.kind from app.notifications n"
            " join app.events e on e.id = n.event_id join app.users u on u.id = n.user_id"
            " where e.case_id = %s and e.kind like 'more_time%%' and u.id = any(%s)",
            [w.case.id, list(p.ids.values())],
        ).fetchall()
        by = {(name, channel, kind): (title, link) for name, channel, title, link, kind in rows}
        step, until = f"plain ({w.case.code})", ends(today() + 3 * DAY, w)
        day = until.astimezone(ZoneInfo("Asia/Kolkata"))
        asked = f"More time asked for {step}, until {day.day} {day:%b}: {WHY}"
        for name in ("Meena", "Ravi"):
            for channel in ("in_app", "email"):
                assert by[name, channel, "more_time_asked"] == (asked, "/app/needs-attention")
        assert by["Omar", "email", "more_time_refused"][0] == (
            f"No more time for {step}: ask legal first"
        )
        # nobody holds it: whoever may do it; and the lower rung
        given = {name for name, _, kind in by if kind == "more_time_given"}
        assert given == {"Omar", "Meena"}
        assert by["Omar", "in_app", "more_time_given"][1] == f"/app/cases/{w.case.code}"

    run(flow(extend=LIMITS, plain=sla), check)


def days_pass(w: World, days: int | timedelta) -> None:
    """Everything of the case so far lies so much further back, and the clock reads the same."""
    time = days if isinstance(days, timedelta) else timedelta(days=days)
    shift = {"n": time, "c": w.case.id, "code": w.case.code}
    of = (
        " where proc_inst_id_ in (select e.proc_inst_id_ from operaton.act_ru_execution e"
        " join operaton.act_ru_execution r on r.id_ = e.root_proc_inst_id_"
        " where r.business_key_ = %(code)s)"
    )
    mine = of.replace("proc_inst_id_ in", "process_instance_id_ in", 1)
    for table, names, where in (
        ("operaton.act_ru_task", ("create_time_", "due_date_"), of),
        ("operaton.act_ru_job", ("create_time_", "duedate_"), mine),
        ("app.case_controls", ("at",), " where case_id = %(c)s"),
        (
            "app.deadline_extensions",
            ("asked_at", "decided_at", "rung_at", "answer_by", "ending_at", "new_due", "old_due"),
            " where case_id = %(c)s",
        ),
        ("app.events", ("processed_at",), " where case_id = %(c)s"),
    ):
        sets = ", ".join(f"{x} = {x} - %(n)s" for x in names)
        w.vault.execute(f"update {table} set {sets}{where}", shift)


@pytest.mark.parametrize("held_first", [True, False])
def test_a_no_on_hold_leaves_the_ending_where_the_hold_alone_puts_it(held_first: bool) -> None:
    """The time held counts once, in calendar days for a step that counts those."""
    sla = {"due": "P20D", "on_breach": {"after": "P3D", "from": "due", "do": "close_case"}}

    async def check(w: World, p: People) -> None:
        t, ending = await task(w, "plain"), (await w.dues())["plain_breach/DURATION"]

        async def hold() -> None:
            await case_controls.hold_case(w.ctx, w.case, "landlord", None)
            days_pass(w, 5)

        if held_first:
            await hold()
        row, given = await more_time.give(w.ctx, p.omar, t["id"], Ask(False, days=90), WHY)
        assert not given and abs(row.ending_at - ending) < SAME  # as if it went on now
        if not held_first:
            await hold()
            await more_time.follow(w.ctx)
        no = await more_time.answer(w.ctx, p.admin, row.id, Answer(False, note="no"))
        assert no.state == "refused"
        seen = await routes.get_more_time(w.ctx, p.omar, t["id"])
        assert abs(seen.ending - ending) < SAME
        days_pass(w, 3)
        await case_controls.resume_case(w.ctx, w.case, None, None)
        dues = await w.dues()
        assert abs(dues["plain_breach/DURATION"] - ending) < SAME
        assert abs(dues["plain"] - ending + 3 * DAY) < SAME

    run(flow(plain=sla), check)


def test_what_was_sent_is_forgotten_for_a_new_date_not_for_a_hold() -> None:
    sla = {"due": "P9D", "remind": [{"before": "P3D"}]}

    async def check(w: World, p: People) -> None:
        t = await task(w, "plain")
        found = (await more_time.look(w.ctx, p.meena, t["id"])).step.sla
        kind = f"remind:{more_time.remind_key(found, found.reminders[0])}"

        async def sent(again: bool = False) -> int:
            if again:
                add = "insert into app.sla_notices (operaton_task_id, kind) values (%s, %s)"
                w.vault.execute(add, [t["id"], kind])
            count = "select count(*) from app.sla_notices where operaton_task_id = %s"
            return w.vault.execute(count, [t["id"]]).fetchone()[0]

        try:
            assert await sent(again=True) == 1
            await more_time.give(w.ctx, p.meena, t["id"], Ask(False, days=20), WHY)
            assert await sent() == 0
            assert await sent(again=True) == 1
            days_pass(w, 2)  # sure by now
            await more_time.follow(w.ctx)
            await case_controls.hold_case(w.ctx, w.case, "landlord", None)
            days_pass(w, 2)
            await case_controls.resume_case(w.ctx, w.case, None, None)
            assert await sent() == 1
            await case_controls.hold_case(w.ctx, w.case, "landlord", None)
            await more_time.give(w.ctx, p.admin, t["id"], Ask(False, days=40), WHY)
            await case_controls.resume_case(w.ctx, w.case, None, None)
            assert await sent() == 0  # one given on hold is a new date as well
        finally:
            w.vault.execute("delete from app.sla_notices where operaton_task_id = %s", [t["id"]])

    run(flow(plain=sla), check)


def test_a_holiday_added_while_a_request_waits_counts_once_it_is_refused() -> None:
    sla = {
        "due": "P2D",
        "count": "working",
        "on_breach": {"after": "PT0S", "from": "due", "do": "close_case"},
    }

    async def check(w: World, p: People) -> None:
        await wd.adjust(w.ctx)
        t = await task(w, "worked")
        row, _ = await more_time.give(w.ctx, p.omar, t["id"], Ask(False, days=20), WHY)
        with holiday(w, _at(t["due"]).astimezone(UTC).date()):
            await wd.follow_holidays(w.ctx)
            due = (await w.dues())["worked"]
            assert due - _at(t["due"]) > DAY / 2
            await more_time.answer(w.ctx, p.meena, row.id, Answer(False, note="no"))
            assert (await w.dues())["worked_breach/DURATION"] >= due - SAME  # never before it
            await wd.adjust(w.ctx)
            await wd.follow_holidays(w.ctx)
            assert abs((await w.dues())["worked_breach/DURATION"] - due) < SAME

    run(flow(worked=sla), check)


def test_no_ending_can_fire_while_a_held_case_is_restored() -> None:
    """It is awake for a moment, and the ending of an agreed date went by during the hold."""
    sla = {"due": "P20D", "on_breach": {"after": "PT0S", "from": "due", "do": "close_case"}}

    async def check(w: World, p: People) -> None:
        t = await task(w, "plain")
        await more_time.give(w.ctx, p.meena, t["id"], Ask(False, days=30), WHY)
        await case_controls.hold_case(w.ctx, w.case, "landlord", None)
        days_pass(w, 40)
        awake: list[datetime] = []
        wakes = case_controls.activate_case

        async def watched(*args: Any) -> None:
            awake.append(min([v for k, v in (await w.dues()).items() if "_breach" in k]))
            await wakes(*args)

        async def may(*_: Any, **__: Any) -> dict[str, Any]:
            return {"open": True}

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(archives, "allowed", may)
            patch.setattr(case_controls, "activate_case", watched)
            await archives.archive_case(w.ctx, w.case.code, "on ice", by=uuid.uuid4())
            await archives.restore_case(w.ctx, w.case.code, None, by=None)
        assert len(awake) == 1 and awake[0] > datetime.now(UTC)
        assert (await w.dues())["plain_breach/DURATION"] < datetime.now(UTC)  # when it resumes
        found = await w.op.find_instances({"businessKey": w.case.code})
        assert found and all(i["suspended"] for i in found)

    other = {"due": "P60D", "on_breach": {"after": "PT0S", "from": "due", "do": "close_case"}}
    run(flow("keep_running", plain=sla, worked=other), check)


def test_nothing_tells_of_a_field_someone_may_not_see() -> None:
    raw = flow()
    raw["fields"]["shops"] = {
        "type": "multi_select",
        "label": "Shops",
        "options": [{"id": "a", "label": "Acme"}],
    }
    start = raw["forms"]["start"]["sections"]
    (day_row,) = [
        r
        for s in start
        for r in s["rows"]
        if any(raw["fields"][c["field"]]["label"] == "Inspection" for c in r)
    ]
    for s in start:
        s["rows"] = [r for r in s["rows"] if r is not day_row]
    raw["forms"]["start"]["sections"] = [s for s in start if s["rows"]] + [
        {
            "key": "heads",
            "title": "Heads",
            "rows": [day_row, [{"field": "shops"}]],
            "hidden_below_level": {"department": "bd", "level": 2},
        }
    ]
    sla = {"due": "P2D"}
    visit = {"id": "visit", "name": "Visit", "performer": L1, "sla": sla}
    stage = raw["flows"][0]["stages"][0]
    stage["tasks"][0]["lanes"][0] = [{"key": "each", "for_each": "shops", "steps": [visit]}]

    async def check(w: World, p: People) -> None:
        w.vault.execute(
            "insert into app.case_values (case_id, field, value, release_version)"
            " values (%s, 'shops', '[\"a\"]', %s)",
            [w.case.id, w.case.release_version],
        )
        dated, t = await task(w, "dated"), await task(w, "visit")
        low = await routes.get_more_time(w.ctx, p.omar, dated["id"])
        assert low.due is None and low.ending is None and "Inspection" not in (low.why_not or "")
        high = await routes.get_more_time(w.ctx, p.meena, dated["id"])
        assert high.due is not None and "Inspection" in (high.why_not or "")
        await more_time.give(w.ctx, p.omar, t["id"], Ask(False, days=9), WHY)
        for who, item in ((p.omar, None), (p.meena, "Acme")):
            (i,) = [i for i in await my_attention.items(w.ctx, who) if i.request]
            assert i.task.item == item
            events = (await cases.get_case(w.ctx, who, w.case.code)).events
            (e,) = [e for e in events if e.kind == "more_time"]
            assert e.task_name == ("Visit (Acme)" if item else "Visit")

    run(raw, check, shops_count="1")


def test_a_lead_cant_refuse_what_only_someone_higher_up_can_give() -> None:
    async def check(w: World, p: People) -> None:
        t = await task(w, "plain")
        row, _ = await more_time.give(w.ctx, p.omar, t["id"], Ask(False, days=12), WHY)
        assert told(w, "more_time_asked") == [{str(p.ravi)}]
        with pytest.raises(Forbidden, match="higher up"):
            await more_time.answer(w.ctx, p.meena, row.id, Answer(False, note="no"))
        no = await more_time.answer(w.ctx, p.ravi, row.id, Answer(False, note="no"))
        assert no.state == "refused"

    run(flow(extend=LIMITS), check)


def test_the_placeholder_of_a_step_that_just_opened_is_never_used() -> None:
    sla = {
        "due": "P2D",
        "count": "working",
        "on_breach": {"after": "PT0S", "from": "due", "do": "close_case"},
    }

    async def check(w: World, p: People) -> None:
        t, was = await task(w, "worked"), await w.dues()
        far = datetime.now(UTC) + 3650 * DAY  # as the engine opens it, before the worker's pass
        await w.op.set_task_due(t["id"], far)
        job = next(j for j in await w.jobs() if abs(_at(j["dueDate"]) - was["worked"]) < SAME)
        await w.op.set_job_due(job["id"], far)
        seen = await routes.get_more_time(w.ctx, p.meena, t["id"])
        assert abs(seen.due - was["worked"]) < SAME and abs(seen.ending - was["worked"]) < SAME
        row, _ = await more_time.give(w.ctx, p.meena, t["id"], Ask(False, days=20), WHY)
        assert abs(row.first_due - was["worked"]) < SAME
        now = await w.dues()
        assert abs(now["worked"] - row.new_due) < SAME
        assert abs(now["worked_breach/DURATION"] - row.new_due) < SAME

    run(flow(worked=sla), check)


@pytest.mark.parametrize("waits", [False, True])
def test_an_ending_a_new_release_adds_is_never_before_the_agreed_date(waits: bool) -> None:
    """Nor does it happen while a request waits for an answer (issue 856)."""
    ends_it = {"after": "P2D", "from": "created", "do": "close_case"}
    later = flow(plain={"due": "P1D", "on_breach": ends_it})

    async def check(w: World, p: People) -> None:
        t = await task(w, "plain")
        who = p.omar if waits else p.meena
        row, given = await more_time.give(w.ctx, who, t["id"], Ask(False, days=9), WHY)
        assert given is not waits and not any("plain_breach" in k for k in await w.dues())
        slug, version = w.ctx.client.slug, w.case.release_version + 1
        built = compile(WorkflowV1.model_validate(copy.deepcopy(later)), slug)
        files = {n: (n, xml, "application/xml") for n, xml in built.bpmn.items()}
        async with httpx.AsyncClient(base_url=REST, auth=AUTH, timeout=30) as rest:
            made = await rest.post(
                "/deployment/create", data={"deployment-name": slug}, files=files
            )
            assert made.status_code == 200, made.text
            deployed = made.json()
            try:
                w.vault.execute(
                    "insert into app.releases (version, deployment_id, workflow, forms, ui,"
                    " routing_vars, process_keys, sha256)"
                    " values (%s, %s, %s, '{}', '{}', '{}', '{}', 'x')",
                    [version, deployed["id"], json.dumps(later)],
                )
                now_on = {
                    d["key"]: d["id"] for d in deployed["deployedProcessDefinitions"].values()
                }
                for i in await w.op.find_instances({"businessKey": w.case.code}):
                    target = now_on[i["definitionId"].split(":")[0]]
                    plan = await w.op.generate_migration(i["definitionId"], target)
                    await rest.post(
                        "/migration/execute",
                        json={"migrationPlan": plan, "processInstanceIds": [i["id"]]},
                    )
                w.vault.execute(
                    "update app.cases set release_version = %s where id = %s", [version, w.case.id]
                )
                moved = (await w.dues())["plain_breach/DURATION"]
                assert moved < row.new_due - DAY  # where the new release alone puts it
                await more_time.follow(w.ctx)
                dues = await w.dues()
                if waits:
                    until = request(w, row.id)[1] + more_time.OUTAGE
                    assert abs(dues["plain_breach/DURATION"] - until) < SAME
                    seen = await routes.get_more_time(w.ctx, p.omar, t["id"])
                    assert seen.request is not None and abs(seen.ending - moved) < SAME
                    await more_time.answer(w.ctx, p.meena, row.id, Answer(False, note="no"))
                    assert abs((await w.dues())["plain_breach/DURATION"] - moved) < SAME
                    return
                assert abs(dues["plain_breach/DURATION"] - row.new_due) < SAME
                assert abs(dues["plain"] - row.new_due) < SAME
            finally:
                w.vault.execute(
                    "update app.cases set release_version = %s where id = %s",
                    [w.case.release_version, w.case.id],
                )
                w.vault.execute("delete from app.releases where version = %s", [version])
                await rest.delete(f"/deployment/{deployed['id']}", params={"cascade": "true"})

    run(flow(plain={"due": "P1D"}), check)


def test_a_long_list_of_requests_is_read_in_one_go() -> None:
    """Everybody's menu counts them: as many reads for five as for one, and the engine not asked.
    The worker's pass over steps with nothing to do reads once for all of them too."""

    async def check(w: World, p: People) -> None:
        async def reads(what: Callable[[], Awaitable[Any]]) -> tuple[Any, int, int]:
            engine, sql, every = 0, 0, type(w.op).__getattr__

            def counted(self: Any, name: str) -> Any:
                nonlocal engine
                engine += 1
                return every(self, name)

            def query(*_: Any) -> None:
                nonlocal sql
                sql += 1

            event.listen(w.ctx.db.sync_engine, "before_cursor_execute", query)
            try:
                with pytest.MonkeyPatch.context() as patch:
                    patch.setattr(type(w.op), "__getattr__", counted)
                    return await what(), engine, sql
            finally:
                event.remove(w.ctx.db.sync_engine, "before_cursor_execute", query)

        def count() -> Awaitable[Any]:
            return routes.count_my_attention(w.ctx, p.ravi)

        def follow() -> Awaitable[Any]:
            return more_time.follow(w.ctx)

        none, *_ = await reads(count)
        assert none.decide == 0
        await more_time.give(w.ctx, p.omar, (await task(w, "plain"))["id"], Ask(False, days=3), WHY)
        await follow()
        one, one_pass = await reads(count), await reads(follow)
        await more_time.give(
            w.ctx, p.omar, (await task(w, "worked"))["id"], Ask(False, days=12), WHY
        )
        await follow()
        two, two_pass = await reads(count), await reads(follow)
        assert (one[0].decide, two[0].decide) == (1, 2)
        assert one[1] == two[1] == 0 and one[2] == two[2]
        assert one_pass[1] == two_pass[1] == 0 and one_pass[2] == two_pass[2]

        async def locks(*_: Any, **__: Any) -> None:
            raise AssertionError("nothing to do: no case is locked")

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(more_time, "settle", locks)
            assert (await follow())["time_failed"] == 0

    run(flow(), check)


def add_person(w: World, p: People, name: str, **levels: int) -> UUID:
    (uid,) = w.vault.execute(
        "insert into app.users (email, name, status) values (%s, %s, 'active') returning id",
        [f"{name}-{uuid.uuid4().hex[:8]}@example.test", name.title()],
    ).fetchone()
    p.ids[name] = uid
    for department, level in levels.items():
        w.vault.execute(
            "insert into app.memberships (user_id, department, level) values (%s, %s, %s)",
            [uid, department, level],
        )
    return uid


def test_a_request_is_shown_to_whoever_decides_now() -> None:
    """Somebody who came to the level since it was asked has it; somebody who left has not."""

    async def check(w: World, p: People) -> None:
        async def waits(who: UUID) -> int:
            return (await routes.count_my_attention(w.ctx, who)).decide

        t = await task(w, "plain")
        row, _ = await more_time.give(w.ctx, p.omar, t["id"], Ask(False, days=9), WHY)
        assert row.told == [p.ravi] and await waits(p.ravi) == 1
        assert await waits(p.meena) == 0  # so many days aren't hers to give
        asha = add_person(w, p, "asha", bd=3)
        assert await waits(asha) == 1
        assert [i.kind for i in await my_attention.items(w.ctx, asha)][0] == "decide"
        w.vault.execute("update app.memberships set level = 1 where user_id = %s", [p.ravi])
        assert await waits(p.ravi) == 0

    run(flow(extend=LIMITS), check)


def test_a_request_only_the_admins_can_decide_waits_for_nobody_else() -> None:
    """Nobody is on the rung that gives so many days: it went past Meena, who gives three."""

    async def check(w: World, p: People) -> None:
        w.vault.execute("delete from app.memberships where user_id = %s", [p.ravi])
        t = await task(w, "plain")
        row, _ = await more_time.give(w.ctx, p.omar, t["id"], Ask(False, days=9), WHY)
        assert (row.rung, row.told) == (2, [p.admin])
        count = routes.count_my_attention
        assert [(await count(w.ctx, who)).decide for who in (p.admin, p.meena)] == [1, 0]

    run(flow(extend={"rungs": LIMITS["rungs"][:2]}), check)


def test_a_date_a_newer_release_hides_is_no_longer_told() -> None:
    """A running case follows the active release's rule too, as on its page (issue 56)."""
    sla = {"due": {"field": "inspection_date"}, "on_breach": {"after": "PT1H", "do": "close_case"}}
    raw = flow(extend=LIMITS, plain=sla)

    async def check(w: World, p: People) -> None:
        t, late = await task(w, "plain"), datetime.now(UTC) + 9 * DAY
        w.vault.execute("update app.releases set active = version = %s", [w.case.release_version])
        seen = await routes.get_more_time(w.ctx, p.meena, t["id"])
        assert seen.due is not None and seen.ending is not None

        async def told_of(who: UUID) -> list[Any]:
            found = await my_attention.items(w.ctx, who, late)
            return [(i.kind, i.task.due, i.ending) for i in found if i.task.name == "plain"]

        assert [k for k, *_ in await told_of(p.meena)] == ["ending"]
        # asked while an older release still gave the step a duration
        w.vault.execute(
            "insert into app.deadline_extensions (case_id, task_ids, task_key, step_name, state,"
            " first_due, old_due, asked_due, new_due, days, skip_days_off, asked_by, reason,"
            " on_hold, rung, answer_by, waits, told) values (%s, %s, 'plain', 'plain', 'asked',"
            " now(), now(), now() + interval '9 days', now() + interval '9 days', 3, false, %s,"
            " 'x', false, 0, now() + interval '1 day', true, %s)",
            [w.case.id, [t["id"]], p.omar, [p.meena]],
        )
        for who, kind in ((p.meena, "decide"), (p.omar, "asked")):
            (i,) = [x for x in await told_of(who) if x[0] == kind]
            assert None not in i

        def hides(workflow: dict[str, Any], levels: Any) -> set[str]:
            return {"inspection_date"} if workflow.get("newer") else set()

        newer, version = {**copy.deepcopy(raw), "newer": True}, w.case.release_version + 1
        w.vault.execute("update app.releases set active = false")
        w.vault.execute(
            "insert into app.releases (version, deployment_id, workflow, forms, ui, routing_vars,"
            " process_keys, sha256, active)"
            " values (%s, 'x', %s, '{}', '{}', '{}', '{}', 'x', true)",
            [version, json.dumps(newer)],
        )
        try:
            with pytest.MonkeyPatch.context() as patch:
                patch.setattr(tasks, "hidden_fields", hides)
                seen = await routes.get_more_time(w.ctx, p.meena, t["id"])
                assert (seen.due, seen.ending) == (None, None)
                assert "nspection" not in (seen.why_not or "")
                for who in (p.meena, p.omar):
                    found = await told_of(who)
                    assert found and all(due is None and at is None for _, due, at in found)
        finally:
            w.vault.execute("delete from app.releases where version = %s", [version])

    run(raw, check)


def test_who_is_asked_is_who_may_see_the_case_however_it_is_worked_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A level that shows the case is told from the releases alone: never more people, or fewer,
    than by asking for each (`cases.visible`)."""
    raw = flow(extend={"rungs": [{"who": "level_above"}]})
    for level, sees in zip(
        raw["org"]["departments"][0]["levels"], ("own", "own", "department"), strict=True
    ):
        level["scope"] = sees

    async def check(w: World, p: People) -> None:
        w.vault.execute("update app.releases set active = version = %s", [w.case.release_version])
        add_person(w, p, "asha", bd=3)
        t = await task(w, "plain")
        step = await more_time.read_step(w.ctx, w.case, t["id"])

        async def asked() -> set[UUID]:
            return await (await more_time.ladder(w.ctx, raw, step)).members({"who": "level_above"})

        quick = await asked()
        monkeypatch.setattr(scope, "by_level", lambda *_: False)
        assert quick == await asked() == {p.ravi, p.asha}  # Meena sees her own cases alone

    run(raw, check)


def test_the_teams_named_candidates_are_those_the_engine_finds() -> None:
    """By name or through a group of theirs: what one `candidateUser` query a person found."""

    async def check(w: World, p: People) -> None:
        plain, worked = await task(w, "plain"), await task(w, "worked")
        group = f"g{uuid.uuid4().hex[:8]}"
        await w.op.create_group(group, "A group")
        person = {"first_name": "O", "last_name": "M", "email": "o@example.test"}
        await w.op.create_user(str(p.omar), **person, password=uuid.uuid4().hex)
        try:
            await w.op.add_member(group, str(p.omar))
            await w.op.add_candidate_user(plain["id"], str(p.ravi))
            w.vault.execute(
                "insert into operaton.act_ru_identitylink (id_, rev_, type_, group_id_, task_id_)"
                " values (%s, 1, 'candidate', %s, %s)",
                [uuid.uuid4().hex, group, worked["id"]],
            )
            people = [p.omar, p.ravi, p.meena]
            async with w.ctx.db.connect() as conn:

                async def named(groups: set[str], case: str | None) -> set[str]:
                    return set(await team._offered_by_name(conn, people, groups, case))

                found = await named(set(), None)
                assert await named(set(), w.case.code) == found
                assert await named(set(), "MX-9999") == set()
                # what the engine is asked for by its group isn't sent to it by its id too
                assert await named({group}, None) == {plain["id"]}
            one_by_one = [
                await w.op.all_tasks({"candidateUser": str(u), "includeAssignedTasks": True})
                for u in people
            ]
            assert (
                found == {t["id"] for ts in one_by_one for t in ts} == {plain["id"], worked["id"]}
            )
        finally:
            await w.op.delete_user(str(p.omar))
            w.vault.execute("delete from operaton.act_id_group where id_ = %s", [group])

    run(flow(), check)


def test_the_engine_is_never_waited_for_with_a_connection_in_hand() -> None:
    """Opening a step takes no connection from everybody else while the engine is slow."""

    async def check(w: World, p: People) -> None:
        t, every, held = await task(w, "plain"), type(w.op).__getattr__, list[str]()

        def watched(self: Any, name: str) -> Any:
            if w.ctx.db.pool.checkedout():
                held.append(name)
            return every(self, name)

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(type(w.op), "__getattr__", watched)
            await routes.preview_more_time(w.ctx, p.omar, t["id"], days=3)
            await more_time.follow(w.ctx)
        assert held == []

    run(flow(), check)


def test_an_engine_that_is_away_is_asked_once_a_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    """Not once for each case, as each would wait for it; any other failure is that case's own."""

    async def check(w: World, p: People) -> None:
        t = await task(w, "plain")
        await more_time.give(w.ctx, p.omar, t["id"], Ask(False, days=20), WHY)
        step, tried = await more_time.read_step(w.ctx, w.case, t["id"]), 0
        both = [w.case, replace(w.case, id=uuid.uuid4(), code="other")]
        failure: Exception = OperatonError("jobs", None, None)

        async def cases_of(*_: Any) -> dict[UUID, Any]:
            return {c.id: c for c in both}

        async def steps(*_: Any) -> list[more_time.Step]:
            return [replace(step, case=c) for c in both]

        async def fails(*_: Any) -> None:
            nonlocal tried
            tried += 1
            raise failure

        monkeypatch.setattr(more_time, "cases_of", cases_of)
        monkeypatch.setattr(more_time, "_steps", steps)
        monkeypatch.setattr(more_time, "_ask_on", fails)
        assert (await more_time.follow(w.ctx))["time_failed"] == tried == 1
        failure, tried = ValueError("only this one"), 0
        assert (await more_time.follow(w.ctx))["time_failed"] == tried == 2

    run(flow(), check)


# --- issue 856: the worker was away -------------------------------------------------------------

ENDS = {"due": "P1D", "on_breach": {"after": "PT1H", "from": "due", "do": "close_case"}}


async def tell(w: World) -> None:
    """The bells are made, and the worker's next pass counts from then."""
    await notify.fan_out(w.ctx, Counter())
    await more_time.follow(w.ctx)


def request(w: World, row: UUID) -> Any:
    return w.vault.execute(
        "select rung, answer_by, waits, state from app.deadline_extensions where id = %s", [row]
    ).fetchone()


async def a_working_day(w: World, row: UUID) -> None:
    """Whoever was asked has all of one from now."""
    by = workdays.add(datetime.now(UTC), "P1D", workdays.WorkCalendar.of(doc(flow()).org.calendar))
    assert abs(request(w, row)[1] - by) < SAME


async def stays_open(w: World) -> None:
    """The engine has nothing of it to do for a while, whether or not it has looked already."""
    assert (await w.dues())["plain_breach/DURATION"] - datetime.now(UTC) > DAY
    assert await cases.status_of(w.ctx, w.case) == "open"


async def closes(w: World) -> None:
    for _ in range(60):
        if await cases.status_of(w.ctx, w.case) == "closed":
            return
        await asyncio.sleep(0.5)
    raise AssertionError("the step did not end")


def test_a_worker_that_was_away_ends_nothing_and_asks_whoever_is_next() -> None:
    async def check(w: World, p: People) -> None:
        t = await task(w, "plain")
        row, _ = await more_time.give(w.ctx, p.omar, t["id"], Ask(False, days=3), WHY)
        await tell(w)
        days_pass(w, 5)
        await stays_open(w)
        assert (await more_time.follow(w.ctx))["time_asked_on"] == 1
        assert told(w, "more_time_asked")[1] == {str(p.admin)}
        # the next one's time doesn't run before they are told either
        w.vault.execute(
            "update app.deadline_extensions set answer_by = now() - interval '1 second'"
            " where id = %s",
            [row.id],
        )
        assert (await more_time.follow(w.ctx))["time_asked_on"] == 0
        assert request(w, row.id)[2]
        await tell(w)
        await a_working_day(w, row.id)
        await stays_open(w)

    run(flow(extend=LIMITS, plain=ENDS), check)


@pytest.mark.parametrize("rungs", [LIMITS["rungs"], [{"who": "client_admins"}]])
def test_who_was_never_told_has_a_full_working_day_from_then(rungs: list[Any]) -> None:
    """Not the next one asked, nor the ending at once when there is nobody else."""

    async def check(w: World, p: People) -> None:
        t = await task(w, "plain")
        row, _ = await more_time.give(w.ctx, p.omar, t["id"], Ask(False, days=3), WHY)
        days_pass(w, 5)
        await stays_open(w)
        assert (await more_time.follow(w.ctx))["time_asked_on"] == 0
        await stays_open(w)
        seen = await routes.get_more_time(w.ctx, p.omar, t["id"])
        assert seen.request.answer_by is None  # not a time that has gone by
        await tell(w)
        bells = w.vault.execute(
            "select distinct user_id from app.notifications where case_id = %s", [w.case.id]
        ).fetchall()
        last = len(rungs) == 1
        assert ((p.ravi,) in bells, (p.admin,) in bells) == (not last, last)
        await a_working_day(w, row.id)
        assert request(w, row.id)[0] == row.rung
        if not last:
            return
        # told now, and nobody answers: it ends as set, on the next pass
        days_pass(w, 5)
        await more_time.follow(w.ctx)
        await closes(w)

    run(flow(extend={"rungs": rungs}, plain=ENDS), check)


def test_no_screen_shows_how_long_the_ending_waits_for_the_worker() -> None:
    async def check(w: World, p: People) -> None:
        t, ending = await task(w, "plain"), (await w.dues())["plain_breach/DURATION"]
        row, _ = await more_time.give(w.ctx, p.omar, t["id"], Ask(False, days=3), WHY)
        await tell(w)
        assert (await w.dues())["plain_breach/DURATION"] - ending > 5 * DAY
        by = request(w, row.id)[1]
        for who, kind in ((p.meena, "decide"), (p.omar, "asked")):
            seen = await routes.get_more_time(w.ctx, who, t["id"])
            assert abs(seen.ending - ending) < SAME and seen.request.answer_by == by
            (item,) = [
                i for i in await routes.my_needs_attention(w.ctx, who) if i.request is not None
            ]
            assert item.kind == kind and item.request.answer_by == by
            assert abs(item.ending - ending) < SAME and item.ending_does == "close_case"
        would = await routes.preview_more_time(w.ctx, p.meena, t["id"], days=3)
        assert abs(would.ending - would.due - DAY / 24) < SAME

    run(flow(extend=LIMITS, plain=ENDS), check)


@pytest.mark.parametrize("hours", [3, -3])
def test_whoever_holds_the_step_still_sees_it_is_about_to_end(hours: int) -> None:
    """Somebody else asked, and somebody else decides. `hours`: to its ending, without the wait."""

    async def check(w: World, p: People) -> None:
        t, ending = await task(w, "plain"), (await w.dues())["plain_breach/DURATION"]
        await w.op.set_assignee(t["id"], str(p.omar))

        async def seen() -> list[Any]:
            return [i for i in await routes.my_needs_attention(w.ctx, p.omar) if i.kind == "ending"]

        assert await seen() == []  # a day and an hour away
        row, given = await more_time.give(w.ctx, p.meena, t["id"], Ask(False, days=9), WHY)
        assert not given and await seen() == []
        days_pass(w, ending - datetime.now(UTC) - timedelta(hours=hours))
        by = datetime.now(UTC) + timedelta(hours=2)
        w.vault.execute(
            "update app.deadline_extensions set answer_by = %s where id = %s", [by, row.id]
        )
        # never before the answer is waited for
        (item,) = await seen()
        real = datetime.now(UTC) + timedelta(hours=hours)
        assert item.mine and item.ending_does == "close_case"
        assert abs(item.ending - max(real, by)) < SAME

    run(flow(extend=LIMITS, plain=ENDS), check)


def test_one_case_whose_release_cant_be_read_stops_no_other() -> None:
    """Neither the requests, nor the worker's checks before them, which leave its timers alone."""
    raw = flow(extend=LIMITS, plain=ENDS)

    async def check(w: World, p: People) -> None:
        async def other(w2: World) -> None:
            rows = []
            for x in (w, w2):
                t = await task(x, "plain")
                rows.append(
                    (await more_time.give(x.ctx, p.omar, t["id"], Ask(False, days=3), WHY))[0]
                )
            await tell(w)
            for x in (w, w2):
                days_pass(x, 2)
            broken, every = (await task(w2, "plain"))["processDefinitionId"], Calendars.plan

            async def plan(self: Any, definition: str) -> Any:
                if definition == broken:
                    raise ValueError("this release can't be read")
                return await every(self, definition)

            with pytest.MonkeyPatch.context() as patch:
                patch.setattr(Calendars, "plan", plan)
                done = await more_time.follow(w.ctx)
                assert (done["time_asked_on"], done["time_failed"]) == (1, 1)
                async with w.ctx.db.connect() as conn:
                    owned = await more_time.owned(more_time.within(w.ctx, conn), conn)
            for x in (w, w2):
                ending = next(
                    j["id"]
                    for j in await x.jobs()
                    if _at(j["dueDate"]) - datetime.now(UTC) > DAY and j["id"] in owned
                )
                assert ending
            assert [request(w, r.id)[0] for r in rows] == [2, 0]

        await _with_case(raw, other)

    run(raw, check)


def test_a_step_without_a_request_ends_at_its_time_while_the_worker_is_away() -> None:
    async def check(w: World, p: People) -> None:
        days_pass(w, (await w.dues())["plain_breach/DURATION"] - datetime.now(UTC))
        await closes(w)

    run(flow(extend=LIMITS, plain=ENDS), check)


@pytest.mark.parametrize("how", ["hold", "archive"])
def test_while_a_request_waits_a_pause_moves_its_ending_by_as_much(how: str) -> None:
    async def check(w: World, p: People) -> None:
        t, ending = await task(w, "plain"), (await w.dues())["plain_breach/DURATION"]
        row, _ = await more_time.give(w.ctx, p.omar, t["id"], Ask(False, days=90), WHY)
        await tell(w)
        if how == "hold":
            await case_controls.hold_case(w.ctx, w.case, "landlord", None)
            days_pass(w, 4)
            await more_time.follow(w.ctx)
            await case_controls.resume_case(w.ctx, w.case, None, None)
            moved = timedelta(0)  # `days_pass` took the rest back by as much
        else:
            moved = 4 * DAY
            with pytest.MonkeyPatch.context() as patch:

                async def may(*_: Any, **__: Any) -> dict[str, Any]:
                    return {"open": True}

                patch.setattr(archives, "allowed", may)
                await archives.archive_case(w.ctx, w.case.code, "on ice", by=uuid.uuid4())
                for sql in (
                    "update app.cases set archived_at = archived_at - interval '4 days'"
                    " where id = %s",
                    "update app.deadline_extensions set asked_at = asked_at - interval '5 days',"
                    " rung_at = rung_at - interval '5 days' where case_id = %s",
                ):
                    w.vault.execute(sql, [w.case.id])
                await archives.restore_case(w.ctx, w.case.code, None, by=None)
        await more_time.follow(w.ctx)
        seen = await routes.get_more_time(w.ctx, p.omar, t["id"])
        assert abs(seen.ending - ending - moved) < SAME
        assert (await w.dues())["plain_breach/DURATION"] - datetime.now(UTC) > 5 * DAY
        await more_time.answer(w.ctx, p.ravi, row.id, Answer(False, note="no"))
        assert abs((await w.dues())["plain_breach/DURATION"] - ending - moved) < SAME

    run(flow(plain=ENDS | {"due": "P3D"}), check)


# --- the engine and the saved row come apart ------------------------------------------------------


def test_what_was_sent_is_forgotten_though_the_engines_answer_is_lost() -> None:
    """It took the new date, so nothing about the date itself says that it is new."""
    sla = {"due": "P9D", "remind": [{"before": "P3D"}]}

    async def check(w: World, p: People) -> None:
        t, every = await task(w, "plain"), type(w.op).__getattr__
        found = (await more_time.look(w.ctx, p.meena, t["id"])).step.sla
        w.vault.execute(
            "insert into app.sla_notices (operaton_task_id, kind) values (%s, %s)",
            [t["id"], f"remind:{more_time.remind_key(found, found.reminders[0])}"],
        )

        def lost(self: Any, name: str) -> Any:
            call = every(self, name)
            if name != "set_task_due":
                return call

            async def unheard(*args: Any) -> None:
                await call(*args)
                raise OperatonError(name, None, None)

            return unheard

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(type(w.op), "__getattr__", lost)
            row, _ = await more_time.give(w.ctx, p.meena, t["id"], Ask(False, days=20), WHY)
        assert row.state == "agreed"
        await more_time.follow(w.ctx)
        assert request(w, row.id)[3] == "done"
        count = "select count(*) from app.sla_notices where operaton_task_id = %s"
        assert w.vault.execute(count, [t["id"]]).fetchone() == (0,)

    run(flow(plain=sla), check)


@pytest.mark.parametrize("held", [False, True])
def test_an_ending_refused_before_the_workers_first_pass_follows_a_holiday(held: bool) -> None:
    sla = {
        "due": "P2D",
        "count": "working",
        "on_breach": {"after": "PT0S", "from": "due", "do": "close_case"},
    }

    async def check(w: World, p: People) -> None:
        t = await task(w, "worked")
        row, _ = await more_time.give(w.ctx, p.omar, t["id"], Ask(False, days=20), WHY)
        if held:
            await case_controls.hold_case(w.ctx, w.case, "landlord", None)
            await more_time.follow(w.ctx)
        who = p.admin if held else p.meena
        await more_time.answer(w.ctx, who, row.id, Answer(False, note="no"))
        if held:
            await case_controls.resume_case(w.ctx, w.case, None, None)
        await wd.adjust(w.ctx)
        due = (await w.dues())["worked"]
        assert abs((await w.dues())["worked_breach/DURATION"] - due) < SAME
        with holiday(w, due.astimezone(UTC).date()):
            await wd.follow_holidays(w.ctx)
            dues = await w.dues()
            assert dues["worked"] - due > DAY / 2
            assert abs(dues["worked_breach/DURATION"] - dues["worked"]) < SAME

    run(flow(worked=sla), check, adjusted=False)


@pytest.mark.parametrize("held", [False, True])
def test_an_ending_that_isnt_found_is_never_taken_as_moved(
    held: bool, caplog: pytest.LogCaptureFixture
) -> None:
    """The engine's table may read otherwise after an upgrade."""

    async def check(w: World, p: People) -> None:
        t = await task(w, "plain")
        if held:
            await case_controls.hold_case(w.ctx, w.case, "landlord", None)
        with pytest.MonkeyPatch.context() as patch:

            async def none(*_: Any) -> dict[str, Any]:
                return {}

            patch.setattr(more_time, "_timers", none)
            who = p.admin if held else p.meena
            row, _ = await more_time.give(w.ctx, who, t["id"], Ask(False, days=20), WHY)
            await more_time.follow(w.ctx)
        assert request(w, row.id)[3] == "agreed"
        assert "ending not found" in caplog.text
        if held:
            return
        await more_time.follow(w.ctx)
        assert request(w, row.id)[3] == "done"
        assert (await w.dues())["plain_breach/DURATION"] >= row.new_due

    run(flow(plain=ENDS), check)
