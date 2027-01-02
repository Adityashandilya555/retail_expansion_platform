"""Issue 514 on the engine (`-m integration`): the worker's pass over a real case, with a stand-in
for the client's database. The mock engine of test_working_days.py can't show which timer is which
in the engine's own job definitions."""

import asyncio
import os
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest

from zm_api import more_time, releases
from zm_api.operaton import OperatonClient
from zm_compiler import compile
from zm_schema import WorkflowV1
from zm_worker import working_days as wd

from .test_working_days import IST, Db, from_due

pytestmark = pytest.mark.integration
REST = f"http://localhost:{os.environ.get('OPERATON_PILOT_PORT', '8080')}/engine-rest"
AUTH = (
    os.environ.get("ZM_ADMIN_USER_ID", "zm-service"),
    os.environ.get("ZM_ADMIN_USER_PASSWORD", "zm-local-only"),
)


@pytest.fixture(autouse=True)
def nobody_gave_more_time(monkeypatch: pytest.MonkeyPatch) -> None:
    """The stand-in for the client's database has no extensions (issue 720)."""

    async def none(*_: object) -> list[object]:
        return []

    monkeypatch.setattr(more_time, "open_rows", none)


def _at(value: str) -> datetime:
    return datetime.strptime(value, "%Y-%m-%dT%H:%M:%S.%f%z")


async def _case(workflow: dict[str, Any], day: str, check: Callable[..., Awaitable[None]]) -> None:
    """Deploys `workflow`, starts a case due on `day` and hands `check` the engine and its task."""
    slug, code = f"t{uuid.uuid4().hex[:6]}", f"T-{uuid.uuid4().hex[:6]}"
    release = compile(WorkflowV1.model_validate(workflow), slug)
    async with httpx.AsyncClient(base_url=REST, auth=AUTH, timeout=30) as rest:
        files = {n: (n, xml, "application/xml") for n, xml in release.bpmn.items()}
        made = await rest.post("/deployment/create", data={"deployment-name": slug}, files=files)
        assert made.status_code == 200, made.text
        try:
            values = {"initiator_groups": ",bd__L1,", "inspection_date": day}
            body = {
                "businessKey": code,
                "variables": {k: {"value": v, "type": "String"} for k, v in values.items()},
            }
            key = release.process_keys["f"]
            started = await rest.post(f"/process-definition/key/{key}/start", json=body)
            assert started.status_code == 200, started.text
            query = {"processInstanceBusinessKey": code, "taskDefinitionKey": "check"}
            for _ in range(100):  # a stage starts as an async job
                if found := (await rest.get("/task", params=query)).json():
                    break
                await asyncio.sleep(0.2)
            await check(rest, found[0])
        finally:
            await rest.delete(f"/deployment/{made.json()['id']}", params={"cascade": "true"})


class Mine:
    """The engine, seeing one case only: others may be on it."""

    def __init__(self, op: OperatonClient, mine: dict[str, str]) -> None:
        self.op, self.mine = op, mine

    def __getattr__(self, name: str) -> Any:
        return getattr(self.op, name)

    async def all_jobs(self, query: dict[str, Any]) -> list[dict[str, Any]]:
        return await self.op.all_jobs({**query, **self.mine})

    async def all_tasks(self, query: dict[str, Any]) -> list[dict[str, Any]]:
        only = {"processInstanceId": self.mine["processInstanceId"]}
        return await self.op.all_tasks({**query, **only})


@pytest.mark.parametrize("count", ["calendar", "working"])
def test_a_corrected_date_moves_the_due_and_its_escalations(
    monkeypatch: pytest.MonkeyPatch, count: str
) -> None:
    workflow = from_due(count, {"field": "inspection_date"})
    # two that only their place in the list tells apart, the second a handover (several timers)
    workflow["flows"][0]["stages"][0]["tasks"][0]["sla"]["escalate"] = [
        {"after": "P1D", "to": "initiator"},
        {"after": "P3D", "to": {"department": "bd", "level": 2}, "action": "reassign"},
    ]

    async def lookup(ctx: Any, definition: str) -> SimpleNamespace:
        return SimpleNamespace(version=1, workflow=workflow)

    monkeypatch.setattr(releases, "release_for_task", lookup)
    # a Wednesday some weeks ahead: neither it nor the next day meets the weekend
    day = datetime.now(IST).replace(hour=23, minute=59, second=0, microsecond=0)
    day += timedelta(days=21 + (2 - day.weekday()) % 7)

    async def check(rest: httpx.AsyncClient, task: dict[str, Any]) -> None:
        op = OperatonClient(REST, auth=AUTH, client="test")
        mine = {"processInstanceId": task["processInstanceId"], "timers": "true"}

        ctx = SimpleNamespace(db=Db(), operaton=Mine(op, mine), client=SimpleNamespace(slug="p"))

        async def late() -> list[timedelta]:
            """How long after the day each escalation timer fires."""
            jobs = await op.all_jobs({**mine, "activityId": "check"})
            return sorted({_at(j["dueDate"]) - day for j in jobs})

        async def breach() -> datetime:
            (job,) = await op.all_jobs({**mine, "activityId": "check_breach"})
            return _at(job["dueDate"])

        await wd.adjust(ctx)
        # 3 working days from a Wednesday, with Saturday and Sunday off, are 5 in the calendar
        days = [timedelta(days=1), timedelta(days=3 if count == "calendar" else 5)]
        assert await late() == days
        opened = await breach()
        assert await wd.follow_dates(ctx) == {}  # nothing moved

        week = timedelta(days=7)
        await op.set_variables(
            task["processInstanceId"], {"inspection_date": f"{day + week:%Y-%m-%d}"}
        )
        assert await wd.follow_dates(ctx) == {"date_followed": 1}
        await wd.adjust(ctx)
        assert _at((await op.get_task(task["id"]))["due"]) == day + week
        assert await late() == [d + week for d in days]
        assert abs(await breach() - opened) < timedelta(seconds=1)  # counted from the opening
        assert await wd.follow_dates(ctx) == {}
        await op.aclose()

    asyncio.run(_case(workflow, f"{day:%Y-%m-%d}", check))


def _lookup(monkeypatch: pytest.MonkeyPatch, workflow: dict[str, Any]) -> None:
    async def lookup(ctx: Any, definition: str) -> SimpleNamespace:
        return SimpleNamespace(version=1, workflow=workflow)

    monkeypatch.setattr(releases, "release_for_task", lookup)


def test_a_date_on_a_sunday_is_due_on_monday_when_the_day_ends(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Issue 515, in a timezone with summer time: the engine sets the day's end, the worker moves
    it off the weekend, and an escalation a day after counts from there."""
    workflow = from_due("working", {"field": "inspection_date"})
    london = {"timezone": "Europe/London", "weekly_off": ["sat", "sun"], "day_end": "18:00"}
    workflow["org"]["calendar"] = london
    _lookup(monkeypatch, workflow)

    for month in (1, 7):
        sunday = datetime(2028, month, 9, 18, tzinfo=ZoneInfo("Europe/London"))
        assert sunday.weekday() == 6
        monday = sunday + timedelta(days=1)

        async def check(
            rest: httpx.AsyncClient,
            task: dict[str, Any],
            sunday: datetime = sunday,
            monday: datetime = monday,
        ) -> None:
            assert _at(task["due"]) == sunday  # what the engine makes of it
            op = OperatonClient(REST, auth=AUTH, client="test")
            mine = {"processInstanceId": task["processInstanceId"], "timers": "true"}
            ctx = SimpleNamespace(
                db=Db(), operaton=Mine(op, mine), client=SimpleNamespace(slug="p")
            )
            assert await wd.follow_dates(ctx) == {"date_followed": 1}
            await wd.adjust(ctx)
            assert _at((await op.get_task(task["id"]))["due"]) == monday
            jobs = await op.all_jobs({**mine, "activityId": "check"})
            assert {_at(j["dueDate"]) for j in jobs} == {monday + timedelta(days=1)}
            assert await wd.follow_dates(ctx) == {}
            await op.aclose()

        asyncio.run(_case(workflow, f"{sunday:%Y-%m-%d}", check))


def test_a_step_is_not_overdue_on_its_due_day(monkeypatch: pytest.MonkeyPatch) -> None:
    """Issue 515: due today, in a timezone where it is about noon now. Neither the engine nor the
    worker's pass has it late, and its breach at the due date hasn't ended it."""
    ahead = 12 - datetime.now(UTC).hour
    zone = f"Etc/GMT{-ahead:+d}"  # named the other way round: Etc/GMT-5 is UTC+5
    today = datetime.now(ZoneInfo(zone))
    assert today.hour == 12
    workflow = from_due("calendar", {"field": "inspection_date"})
    workflow["org"]["calendar"] = {"timezone": zone}
    sla = workflow["flows"][0]["stages"][0]["tasks"][0]["sla"]
    sla |= {"escalate": [], "on_breach": {"after": "PT0S", "do": "close_case"}}
    _lookup(monkeypatch, workflow)

    async def check(rest: httpx.AsyncClient, task: dict[str, Any]) -> None:
        end = today.replace(hour=23, minute=59, second=0, microsecond=0)
        assert _at(task["due"]) == end
        op = OperatonClient(REST, auth=AUTH, client="test")
        mine = {"processInstanceId": task["processInstanceId"], "timers": "true"}
        ctx = SimpleNamespace(db=Db(), operaton=Mine(op, mine), client=SimpleNamespace(slug="p"))
        assert await wd.follow_dates(ctx) == {}  # the worker agrees with the engine
        (breach,) = await op.all_jobs({**mine, "activityId": "check_breach"})
        assert _at(breach["dueDate"]) == end
        for moment, late in ((datetime.now(UTC), 0), (end + timedelta(minutes=1), 1)):
            before = f"{moment.astimezone(UTC):%Y-%m-%dT%H:%M:%S}.000+0000"
            found = await op.all_tasks(
                {"processInstanceId": mine["processInstanceId"], "dueBefore": before}
            )
            assert len(found) == late
        await op.aclose()

    asyncio.run(_case(workflow, f"{today:%Y-%m-%d}", check))


def test_a_breach_at_a_date_kept_on_a_sunday_fires_on_that_sunday(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Issue 515, `date_on_day_off: keep`: the breach and the due date are one moment."""
    workflow = from_due("working", {"field": "inspection_date"})
    workflow["org"]["calendar"] = {"weekly_off": ["sun"], "date_on_day_off": "keep"}
    sla = workflow["flows"][0]["stages"][0]["tasks"][0]["sla"]
    sla |= {"escalate": [], "on_breach": {"after": "PT0S", "do": "close_case"}}
    _lookup(monkeypatch, workflow)
    sunday = datetime(2028, 1, 9, 23, 59, tzinfo=IST)

    async def check(rest: httpx.AsyncClient, task: dict[str, Any]) -> None:
        op = OperatonClient(REST, auth=AUTH, client="test")
        mine = {"processInstanceId": task["processInstanceId"], "timers": "true"}
        ctx = SimpleNamespace(db=Db(), operaton=Mine(op, mine), client=SimpleNamespace(slug="p"))
        assert await wd.follow_dates(ctx) == {}
        await wd.adjust(ctx)
        (breach,) = await op.all_jobs({**mine, "activityId": "check_breach"})
        assert _at(task["due"]) == _at(breach["dueDate"]) == sunday
        await op.aclose()

    asyncio.run(_case(workflow, f"{sunday:%Y-%m-%d}", check))
