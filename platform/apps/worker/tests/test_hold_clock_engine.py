"""Issue 521 on the engine and a client's vault (`-m integration`): a case held for ten days, then
resumed. Its timers and due dates are put where ten days would have left them, and the hold's row
is dated back, so nothing has to wait."""

import asyncio
import copy
import json
import os
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import httpx
import psycopg
import pytest
from sqlalchemy.ext.asyncio import create_async_engine

from zm_api import archives, case_controls, cases, endings, pauses, tasks, workdays
from zm_api.errors import Conflict
from zm_api.operaton import OperatonClient
from zm_compiler import compile
from zm_schema import WorkflowV1
from zm_worker import reminders
from zm_worker import working_days as wd

from .test_working_days import WORKFLOW, doc
from .test_working_days_engine import _at

pytestmark = pytest.mark.integration
# one client's engine and its own vault: what reads the engine's tables needs the two together
REST = f"http://localhost:{os.environ.get('OPERATON_ISO_PORT', 8081)}/engine-rest"
AUTH = (
    os.environ.get("ZM_ADMIN_USER_ID", "zm-service"),
    os.environ.get("ZM_ISO_ADMIN_USER_PASSWORD", "zm-iso-local-only"),
)
PG = f"localhost:{os.environ.get('PG_ISO_PORT', 5434)}/postgres"
PASSWORD = os.environ.get("ZM_ISO_API_DB_PASSWORD", "zm-api-iso-local")
DAY = timedelta(days=1)
HELD = 10 * DAY
L1 = {"department": "bd", "level": 1}


def workflow(clock: str | None) -> dict[str, Any]:
    """Four steps at once and a wait, each with a deadline of its own kind."""
    raw = doc(WORKFLOW).model_dump(mode="json", by_alias=True, exclude_unset=True)
    raw["fields"]["inspection_date"] = {"type": "date", "label": "Inspection"}
    raw["forms"]["start"]["sections"][0]["rows"].append([{"field": "inspection_date"}])
    up = {"after": "P1D", "to": "next_level"}
    slas = {
        "plain": {
            "due": "P2D",
            "escalate": [up],
            "on_breach": {"after": "P3D", "do": "close_case"},
        },
        "worked": {"due": "P2D", "count": "working", "escalate": [up]},
        "dated": {
            "due": {"field": "inspection_date"},
            "escalate": [up, {**up, "from": "created"}],
        },
    }
    lanes = [[{"id": k, "name": k, "performer": L1, "sla": s}] for k, s in slas.items()]
    lanes.append([{"id": "pause", "name": "Pause", "wait": {"after": "P5D"}}])
    flow = raw["flows"][0]
    flow["stages"][0]["tasks"] = [{"key": "all", "lanes": lanes}]
    hold: dict[str, Any] = {"who": [{"initiator": True}]}
    flow["controls"] = {"hold": hold | ({"clock": clock} if clock else {})}
    return raw


class World:
    def __init__(self, ctx: Any, case: tasks.Case, vault: Any) -> None:
        self.ctx, self.case, self.vault, self.op = ctx, case, vault, ctx.operaton

    async def dues(self) -> dict[str, datetime]:
        """Each open step's due date, and each timer's, by name."""
        out: dict[str, datetime] = {}
        for t in await self.op.all_tasks({"processInstanceBusinessKey": self.case.code}):
            out[t["taskDefinitionKey"]] = _at(t["due"])
        for j in await self.jobs():
            jd = await self.op.job_definition(j["jobDefinitionId"])
            kind = jd["jobConfiguration"].split(":")[0]
            out[f"{jd['activityId']}/{kind}"] = _at(j["dueDate"])
        return out

    async def jobs(self) -> list[dict[str, Any]]:
        found = await self.op.find_instances({"businessKey": self.case.code})
        ids = ",".join(i["id"] for i in found)
        return await self.op.all_jobs({"processInstanceIds": ids, "timers": "true"}) if ids else []

    async def inbox(self) -> list[tasks.TaskItem]:
        found = await self.op.all_tasks({"processInstanceBusinessKey": self.case.code})
        return [item for item, _, _ in await tasks._items(self.ctx, found, None)]

    async def ten_days_on_hold(self) -> None:
        """Holds the case as it was ten days ago: what hangs on its opening moves back with it."""
        for t in await self.op.all_tasks({"processInstanceBusinessKey": self.case.code}):
            if t["taskDefinitionKey"] != "dated":  # a real date stays where it is
                await self.op.set_task_due(t["id"], _at(t["due"]) - HELD)
        await case_controls.hold_case(self.ctx, self.case, "landlord", None)
        for j in await self.jobs():
            jd = await self.op.job_definition(j["jobDefinitionId"])
            if jd["jobConfiguration"].startswith("DURATION"):
                await self.op.set_job_due(j["id"], _at(j["dueDate"]) - HELD)
        self.vault.execute(
            "update app.case_controls set at = at - interval '10 days' where case_id = %s",
            [self.case.id],
        )


async def _with_case(
    raw: dict[str, Any],
    check: Callable[[World], Awaitable[None]],
    steps: int = 3,
    adjusted: bool = True,
    **values: str,
) -> None:
    """`adjusted` False: as a case is until the worker's first pass."""
    slug, code = f"t{uuid.uuid4().hex[:6]}", f"T-{uuid.uuid4().hex[:6]}"
    version = uuid.uuid4().int % 10**9
    release = compile(WorkflowV1.model_validate(copy.deepcopy(raw)), slug)
    db = create_async_engine(
        # one connection: an action that asked for a second beside its lock's would hang
        f"postgresql+asyncpg://zm_api:{PASSWORD}@{PG}",
        pool_size=1,
        max_overflow=0,
        pool_timeout=5,
    )
    op = OperatonClient(REST, auth=AUTH, client="test")
    async with httpx.AsyncClient(base_url=REST, auth=AUTH, timeout=30) as rest:
        files = {n: (n, xml, "application/xml") for n, xml in release.bpmn.items()}
        made = await rest.post("/deployment/create", data={"deployment-name": slug}, files=files)
        assert made.status_code == 200, made.text
        deployment = made.json()["id"]
        with psycopg.connect(f"postgresql://postgres:postgres@{PG}", autocommit=True) as vault:
            try:
                tomorrow = f"{datetime.now(UTC) + DAY:%Y-%m-%d}"
                given = {"initiator_groups": ",bd__L1,", "inspection_date": tomorrow} | values
                body = {
                    "businessKey": code,
                    "variables": {k: {"value": v, "type": "String"} for k, v in given.items()},
                }
                key = release.process_keys["f"]
                started = await rest.post(f"/process-definition/key/{key}/start", json=body)
                assert started.status_code == 200, started.text
                forms = {
                    k: {"schema": f.schema, "layout": f.layout} for k, f in release.forms.items()
                }
                vault.execute(
                    "insert into app.releases (version, deployment_id, workflow, forms, ui,"
                    " routing_vars, process_keys, sha256)"
                    " values (%s, %s, %s, %s, '{}', '{}', '{}', 'x')",
                    [version, deployment, json.dumps(raw), json.dumps(forms)],
                )
                vault.execute(
                    "insert into app.cases (flow_key, code, release_version, process_instance_id,"
                    " created_by) values ('f', %s, %s, %s, gen_random_uuid())",
                    [code, version, started.json()["id"]],
                )
                async with db.connect() as conn:
                    case = (await tasks._cases_by_code(conn, [code]))[code]

                class Mine:
                    """The engine, seeing this case only: others may be on it."""

                    def __getattr__(self, name: str) -> Any:
                        return getattr(op, name)

                    async def all_tasks(
                        self, query: dict[str, Any], **page: Any
                    ) -> list[dict[str, Any]]:
                        mine = {**query, "processInstanceBusinessKey": code}
                        return await op.all_tasks(mine, **page)

                    async def all_jobs(self, query: dict[str, Any]) -> list[dict[str, Any]]:
                        if "processInstanceId" in query:
                            return await op.all_jobs(query)
                        found = await op.find_instances({"businessKey": code})
                        ids = ",".join(i["id"] for i in found)
                        return await op.all_jobs({"processInstanceIds": ids, **query})

                client = SimpleNamespace(slug=slug, stage="live")
                ctx = SimpleNamespace(db=db, operaton=Mine(), client=client)
                for _ in range(100):  # a stage starts as an async job
                    if len(await op.all_tasks({"processInstanceBusinessKey": code})) == steps:
                        break
                    await asyncio.sleep(0.2)
                if adjusted:
                    await wd.adjust(ctx)
                await check(World(ctx, case, vault))
            finally:
                vault.execute("delete from app.cases where code = %s", [code])
                vault.execute("delete from app.releases where version = %s", [version])
                await rest.delete(f"/deployment/{deployment}", params={"cascade": "true"})
                await op.aclose()
                await db.dispose()


def test_ten_days_on_hold_leave_every_deadline_as_far_away_as_it_was() -> None:
    async def check(w: World) -> None:
        before = await w.dues()
        assert len(before) == 3 + 6, before
        await w.ten_days_on_hold()
        shown = {t.name: t.due for t in await w.inbox()}  # held: moves on with the hold
        assert all(abs(shown[k] - before[k]) < timedelta(minutes=2) for k in ("plain", "dated"))
        await case_controls.resume_case(w.ctx, w.case, None, None)
        with pytest.raises(Conflict):
            await case_controls.resume_case(w.ctx, w.case, None, None)
        await asyncio.sleep(8)  # the engine takes a due timer within seconds
        await wd.follow_dates(w.ctx)
        await wd.adjust(w.ctx)
        after = await w.dues()
        assert after.keys() == before.keys()  # nothing fired
        for name, was in before.items():
            slack = DAY * 5 if name.startswith("worked") else timedelta(minutes=2)
            assert abs(after[name] - was) < slack, (name, was, after[name])
        assert await cases.status_of(w.ctx, w.case) == "open"
        # held again, and a resume fails at its very end: the inbox counts the hold once
        await w.ten_days_on_hold()

        async def refuse(*_: Any, **__: Any) -> None:
            raise RuntimeError("database down")

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(case_controls, "_record", refuse)
            with pytest.raises(RuntimeError):
                await case_controls.resume_case(w.ctx, w.case, None, None)
        shown = {t.name: t.due for t in await w.inbox()}
        for name in ("plain", "dated", "worked"):
            slack = DAY * 5 if name == "worked" else timedelta(minutes=2)
            assert abs(shown[name] - before[name]) < slack, name
        # tried again, and the process dies between waking the case and moving its due dates
        instances = await case_controls._running(w.ctx, w.case)
        await case_controls.activate_case(w.op, w.case.process_instance_id, instances)
        assert await case_controls.finish_resumes(w.ctx) == {"resumed": 1}
        assert await case_controls.finish_resumes(w.ctx) == {}
        await wd.adjust(w.ctx)
        again = await w.dues()
        assert again.keys() == before.keys()
        for name in ("plain", "dated"):
            assert abs(again[name] - before[name]) < timedelta(minutes=2), name

    asyncio.run(_with_case(workflow(None), check))


def test_keep_running_fires_what_fell_due_meanwhile() -> None:
    async def check(w: World) -> None:
        await w.ten_days_on_hold()
        await case_controls.resume_case(w.ctx, w.case, None, None)
        for _ in range(60):
            if await cases.status_of(w.ctx, w.case) == "closed":  # the breach
                return
            await asyncio.sleep(0.5)
        raise AssertionError("the overdue breach never fired")

    asyncio.run(_with_case(workflow("keep_running"), check))


def test_a_held_case_archived_for_four_of_the_ten_days_counts_them_once() -> None:
    """Issue 555 with this one: the restore moves the dates by its four days, the resume by the
    other six."""

    async def check(w: World) -> None:
        before = await w.dues()
        await w.ten_days_on_hold()
        code, away = w.case.code, "interval '4 days'"
        with pytest.MonkeyPatch.context() as patch:

            async def may(*_: Any, **__: Any) -> dict[str, Any]:
                return {"open": True}

            patch.setattr(archives, "allowed", may)
            await archives.archive_case(w.ctx, code, "lease on ice", by=uuid.uuid4())
            w.vault.execute(
                f"update app.cases set archived_at = archived_at - {away} where code = %s", [code]
            )
            await archives.restore_case(w.ctx, code, None, by=None)
        shown = {t.name: t.due for t in await w.inbox()}
        assert all(abs(shown[k] - before[k]) < timedelta(minutes=2) for k in ("plain", "dated"))
        async with w.ctx.db.connect() as conn:
            [pause] = (await pauses.of_cases(conn, [w.case.id]))[w.case.id]
            assert pause.end is None  # one, still on: the archive was inside the hold
        await case_controls.resume_case(w.ctx, w.case, None, None)
        await wd.adjust(w.ctx)
        after = await w.dues()
        assert after.keys() == before.keys()  # nothing fired
        for name, was in before.items():
            slack = DAY * 5 if name.startswith("worked") else timedelta(minutes=2)
            assert abs(after[name] - was) < slack, (name, was, after[name])
        async with w.ctx.db.connect() as conn:
            [pause] = (await pauses.by_code(conn))[code]
        assert pause.end is not None and abs(pause.end - pause.start - HELD) < timedelta(minutes=2)

    asyncio.run(_with_case(workflow(None), check))


def test_closing_a_held_case_ends_its_pause() -> None:
    """Issue 526 with this one: a case closed on hold and reopened later isn't on hold any more."""

    async def check(w: World) -> None:
        await w.ten_days_on_hold()
        code = w.case.code
        await endings.end_case(w.ctx, code, "lease fell through", by=None, by_kind="owner")
        assert await cases.status_of(w.ctx, w.case) == "closed"
        async with w.ctx.db.connect() as conn:
            [pause] = (await pauses.by_code(conn))[code]
            assert await pauses.holds(conn, [w.case.id]) == {}
        assert pause.end is not None and abs(pause.end - pause.start - HELD) < timedelta(minutes=2)

    asyncio.run(_with_case(workflow(None), check))


def _next_holiday(cal: workdays.WorkCalendar) -> tuple[date, workdays.WorkCalendar]:
    """The next working day, and the calendar once it is a holiday."""
    day = datetime.now(cal.tz).date() + DAY
    while not cal.working(day):
        day += DAY
    return day, replace(cal, holidays=frozenset({day}))


def test_a_holiday_added_later_moves_the_open_working_day_deadlines() -> None:
    """Issue 522, against the vault and the engine: the next working day becomes a holiday."""
    raw = workflow(None)
    (worked,) = raw["flows"][0]["stages"][0]["tasks"][0]["lanes"][1]
    worked["sla"]["on_breach"] = {"after": "P3D", "from": "created", "do": "close_case"}

    async def check(w: World) -> None:
        cal = workdays.WorkCalendar.of(doc(raw).org.calendar)
        day, off = _next_holiday(cal)
        (opened,) = [
            _at(t["created"])
            for t in await w.op.all_tasks({"processInstanceBusinessKey": w.case.code})
            if t["taskDefinitionKey"] == "worked"
        ]

        def counted(cal: workdays.WorkCalendar) -> dict[str, datetime]:
            due = workdays.add(opened, "P2D", cal)
            return {
                "worked": due,
                "worked/DURATION": workdays.add(due, "P1D", cal),
                "worked_breach/DURATION": workdays.add(opened, "P3D", cal),
            }

        def same(found: dict[str, datetime], cal: workdays.WorkCalendar) -> bool:
            return all(abs(found[k] - v) < timedelta(seconds=2) for k, v in counted(cal).items())

        async def shown() -> datetime | None:
            (due,) = [t.due for t in await w.inbox() if t.name == "worked"]
            return due

        before = await w.dues()
        assert same(before, cal) and await shown() == before["worked"]
        w.vault.execute("insert into app.holidays (date, name) values (%s, 'Bandh')", [day])
        try:
            assert await wd.follow_holidays(w.ctx) == {"holiday_moved": 3}
            after = await w.dues()
            assert same(after, off) and after["worked"] > before["worked"]
            assert await shown() == after["worked"]  # what people see
            still = before.keys() - counted(cal).keys()  # those that count every day
            assert {k: after[k] for k in still} == {k: before[k] for k in still}
            assert await wd.follow_holidays(w.ctx) == {}
            assert await w.dues() == after
        finally:
            w.vault.execute("delete from app.holidays where date = %s", [day])
        assert await wd.follow_holidays(w.ctx) == {"holiday_moved": 3}
        assert await w.dues() == before

    asyncio.run(_with_case(raw, check))


def test_a_holiday_moves_an_approval_by_two_people_and_its_one_breach() -> None:
    raw = workflow(None)
    (worked,) = raw["flows"][0]["stages"][0]["tasks"][0]["lanes"][1]
    worked["approval"] = {
        "chain": [{"approver": L1, "mode": "all", "of": 2}],
        "sla": {"due": "P2D", "count": "working", "on_breach": {"after": "P1D", "do": "reject"}},
    }

    async def check(w: World) -> None:
        mine = {"processInstanceBusinessKey": w.case.code}
        (task,) = await w.op.all_tasks({**mine, "taskDefinitionKey": "worked"})
        await w.op.complete(task["id"], {})
        await wd.adjust(w.ctx)

        async def step() -> tuple[list[datetime], datetime]:
            found = await w.op.all_tasks({**mine, "taskDefinitionKeyLike": "worked__appr%"})
            (breach,) = [
                v
                for k, v in (await w.dues()).items()
                if k.startswith("worked__appr") and "_breach/" in k
            ]
            return [_at(t["due"]) for t in found], breach

        cal = workdays.WorkCalendar.of(doc(raw).org.calendar)
        day, off = _next_holiday(cal)
        dues, breach = await step()
        assert len(dues) == 2
        w.vault.execute("insert into app.holidays (date, name) values (%s, 'Bandh')", [day])
        try:
            assert await wd.follow_holidays(w.ctx) == {"holiday_moved": 3}
            moved, late = await step()
            assert min(moved) > max(dues) and late > breach
            assert abs(late - workdays.add(moved[0], "P1D", off)) < timedelta(seconds=2)
        finally:
            w.vault.execute("delete from app.holidays where date = %s", [day])

    asyncio.run(_with_case(raw, check))


def test_a_deadline_whose_parts_count_other_days() -> None:
    """Issue 518: 30 calendar days with working-day parts, and a working-day due date with calendar
    ones; then a holiday, which moves only what working days decide."""
    raw = workflow(None)
    lanes = raw["flows"][0]["stages"][0]["tasks"][0]["lanes"]
    up = {"to": "next_level", "from": "due"}
    end = {"after": "P40D", "from": "created", "do": "close_case"}
    lanes[0][0]["sla"] = {
        "due": "P30D",
        "remind": [{"before": "P30D", "count": "working"}, {"before": "P2D", "count": "working"}],
        "escalate": [{**up, "after": "P2D", "count": "working"}],
        "on_breach": end,
    }
    lanes[1][0]["sla"] = {
        "due": "P2D",
        "count": "working",
        "escalate": [{**up, "after": "P5D", "count": "calendar"}],
        "on_breach": {**end, "count": "calendar"},
    }

    async def check(w: World) -> None:
        cal = workdays.WorkCalendar.of(doc(raw).org.calendar)
        mine = {"processInstanceBusinessKey": w.case.code}
        opened = {t["taskDefinitionKey"]: _at(t["created"]) for t in await w.op.all_tasks(mine)}
        plain, worked = opened["plain"], opened["worked"]

        def counted(cal: workdays.WorkCalendar) -> dict[str, datetime]:
            due = workdays.add(worked, "P2D", cal)
            return {
                "plain": plain + 30 * DAY,
                "plain/DURATION": workdays.add(plain + 30 * DAY, "P2D", cal),
                "plain_breach/DURATION": plain + 40 * DAY,
                "worked": due,
                "worked/DURATION": due + 5 * DAY,
                "worked_breach/DURATION": worked + 40 * DAY,
            }

        async def same(cal: workdays.WorkCalendar) -> None:
            found = await w.dues()
            for name, at in counted(cal).items():
                assert abs(found[name] - at) < timedelta(seconds=2), (name, found[name], at)

        await same(cal)
        # the reminder thirty working days before is due already, the one two before isn't
        assert (await reminders.send(w.ctx, None))["remind_failed"] == 0
        told = "select dedupe from app.events where case_id = %s and kind = 'due_soon'"
        keys = [k.split(":", 2)[2] for (k,) in w.vault.execute(told, [w.case.id])]
        assert keys == ["2592000:working"]
        # the first working day after the 30 days, and the next one from today, become holidays
        after = (plain + 30 * DAY).astimezone(cal.tz).date() + DAY
        while not cal.working(after):
            after += DAY
        day, _ = _next_holiday(cal)
        add = "insert into app.holidays (date, name) values (%s, 'Bandh')"
        for d in (day, after):
            w.vault.execute(add, [d])
        try:
            assert await wd.follow_holidays(w.ctx) == {"holiday_moved": 3}
            await same(replace(cal, holidays=frozenset({day, after})))
            assert await wd.follow_holidays(w.ctx) == {}
        finally:
            w.vault.execute("delete from app.holidays where date = any(%s)", [[day, after]])
        assert await wd.follow_holidays(w.ctx) == {"holiday_moved": 3}
        # a hold of ten days, as if it had begun ten days ago
        await w.ten_days_on_hold()
        await case_controls.resume_case(w.ctx, w.case, None, None)
        await wd.adjust(w.ctx)
        found = await w.dues()
        assert abs(found["plain"] - counted(cal)["plain"]) < timedelta(minutes=2)
        for name in ("plain", "worked"):
            days = "P2D" if name == "plain" else "P5D"
            want = (
                workdays.add(found[name], days, cal) if name == "plain" else found[name] + 5 * DAY
            )
            assert abs(found[f"{name}/DURATION"] - want) < timedelta(minutes=2), name

    asyncio.run(_with_case(raw, check))
