"""Issue 858 on the engine and a client's vault (`-m integration`): Meena holds a step, and it is
given to Ravi between our read of it and our write of its new date."""

import asyncio
import json
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import create_async_engine

from zm_api import archives, case_controls, handovers, reassign, tasks, uniques
from zm_api.operaton import OperatonClient
from zm_compiler import compile
from zm_schema import WorkflowV1
from zm_worker import working_days as wd

from .test_hold_clock_engine import DAY, PASSWORD, PG, World, _with_case, workflow
from .test_more_time_engine import People, holiday, run, task, today, wd_next, workdays
from .test_working_days import doc
from .test_working_days_engine import _at

pytestmark = pytest.mark.integration
MEENA, RAVI = str(uuid.uuid4()), str(uuid.uuid4())
LATER = datetime(2030, 1, 7, 9, tzinfo=UTC)


@asynccontextmanager
async def somebody_else(w: World) -> AsyncIterator[Any]:
    """Another process, with connections of its own: `w.ctx` has one."""
    db = create_async_engine(f"postgresql+asyncpg://zm_api:{PASSWORD}@{PG}")
    try:
        yield SimpleNamespace(db=db, operaton=w.op, client=w.ctx.client)
    finally:
        await db.dispose()


async def raced(
    w: World, key: str, act: Callable[[], Awaitable[Any]], call: str = "set_task_due"
) -> tuple[Any, dict[str, Any]]:
    """What `act` returned, and the step, which went to Ravi as it was about to be written."""
    step, real, moves = await task(w, key), OperatonClient._call, list[asyncio.Task[None]]()
    async with somebody_else(w) as other:

        async def give() -> None:
            async with reassign.moving(other, w.case.id):
                await w.op.set_assignee(step["id"], RAVI)

        async def racing(op: Any, name: str, method: str, path: str, **sent: Any) -> Any:
            if name == call and path == f"task/{step['id']}" and not moves:
                moves.append(asyncio.create_task(give()))
                await asyncio.wait(moves, timeout=1)  # done by then, unless the lock is taken
            return await real(op, name, method, path, **sent)

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(OperatonClient, "_call", racing)
            out = await act()
        assert moves, "the step was never written"
        await moves[0]
    return out, await task(w, key)


async def correct(w: World) -> None:
    """The inspection is five days later than it was."""
    step = await task(w, "dated")
    await w.op.set_variables(
        step["processInstanceId"], {"inspection_date": f"{today() + 6 * DAY:%Y-%m-%d}"}
    )


def test_a_corrected_date() -> None:
    async def check(w: World) -> None:
        was = await task(w, "dated")
        await w.op.set_assignee(was["id"], MEENA)
        await correct(w)
        out, now = await raced(w, "dated", lambda: wd.follow_dates(w.ctx))
        assert out == {"date_followed": 1}
        assert now["assignee"] == RAVI and _at(now["due"]) - _at(was["due"]) >= 4 * DAY

    asyncio.run(_with_case(workflow(None), check))


def test_a_working_day_date() -> None:
    async def check(w: World) -> None:
        await w.op.set_assignee((await task(w, "worked"))["id"], MEENA)
        out, now = await raced(w, "worked", lambda: wd.adjust(w.ctx))
        assert out["due_adjusted"] == 1 and "adjust_failed" not in out
        assert now["assignee"] == RAVI and _at(now["due"]) < datetime.now(UTC) + 30 * DAY

    asyncio.run(_with_case(workflow(None), check, adjusted=False))


def test_a_new_holiday() -> None:
    async def check(w: World) -> None:
        was = await task(w, "worked")
        await w.op.set_assignee(was["id"], MEENA)
        cal = workdays.WorkCalendar.of(doc(workflow(None)).org.calendar)
        with holiday(w, wd_next(cal)):
            out, now = await raced(w, "worked", lambda: wd.follow_holidays(w.ctx))
        assert out["holiday_moved"] >= 1 and "holiday_failed" not in out
        assert now["assignee"] == RAVI and _at(now["due"]) > _at(was["due"])

    asyncio.run(_with_case(workflow(None), check))


def test_a_resume() -> None:
    async def check(w: World) -> None:
        was = await task(w, "plain")
        await w.op.set_assignee(was["id"], MEENA)
        await w.ten_days_on_hold()
        _, now = await raced(
            w, "plain", lambda: case_controls.resume_case(w.ctx, w.case, None, None)
        )
        assert now["assignee"] == RAVI and not now["suspended"]
        assert abs(_at(now["due"]) - _at(was["due"])) < timedelta(minutes=2)

    asyncio.run(_with_case(workflow(None), check))


async def archived(w: World) -> None:
    """For two days by now."""

    async def may(*_: Any, **__: Any) -> dict[str, Any]:
        return {"open": True}

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(archives, "allowed", may)
        await archives.archive_case(w.ctx, w.case.code, "on ice", by=uuid.uuid4())
    w.vault.execute(
        "update app.cases set archived_at = archived_at - interval '2 days' where id = %s",
        [w.case.id],
    )


def test_a_restore() -> None:
    async def check(w: World) -> None:
        was = await task(w, "plain")
        await w.op.set_assignee(was["id"], MEENA)
        await archived(w)
        _, now = await raced(
            w, "plain", lambda: archives.restore_case(w.ctx, w.case.code, None, by=None)
        )
        assert now["assignee"] == RAVI and not now["suspended"]
        assert abs(_at(now["due"]) - _at(was["due"]) - 2 * DAY) < timedelta(minutes=2)

    asyncio.run(_with_case(workflow(None), check))


async def omars(w: World, p: People) -> dict[str, Any]:
    """A step Omar holds and can open: with its form."""
    release = compile(WorkflowV1.model_validate(workflow(None)), w.ctx.client.slug)
    forms = {k: {"schema": f.schema, "layout": f.layout} for k, f in release.forms.items()}
    w.vault.execute(
        "update app.releases set forms = %s where version = %s",
        [json.dumps(forms), w.case.release_version],
    )
    step = await task(w, "plain")
    await w.op.set_assignee(step["id"], str(p.omar))
    return step


def test_put_aside() -> None:
    async def check(w: World, p: People) -> None:
        step = await omars(w, p)
        _, now = await raced(
            w,
            "plain",
            lambda: tasks.set_follow_up(w.ctx, p.omar, step["id"], LATER),
            "set_follow_up",
        )
        assert now["assignee"] == RAVI and _at(now["followUp"]) == LATER

    run(workflow(None), check, adjusted=False)


def test_nobody_puts_aside_a_step_they_just_lost() -> None:
    async def check(w: World, p: People) -> None:
        step, real = await omars(w, p), reassign.moving

        @asynccontextmanager
        async def after_ravi_got_it(*args: Any) -> AsyncIterator[Any]:
            await w.op.set_assignee(step["id"], RAVI)
            async with real(*args) as held:
                yield held

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(reassign, "moving", after_ravi_got_it)
            with pytest.raises(handovers.HandedOn):
                await tasks.set_follow_up(w.ctx, p.omar, step["id"], LATER)
        now = await task(w, "plain")
        assert now["assignee"] == RAVI and now["followUp"] is None

    run(workflow(None), check, adjusted=False)


def test_a_busy_case_waits_for_the_next_pass() -> None:
    """Also a date that was corrected as a holiday was added: that one's pass doesn't write down a
    date the engine never got."""
    raw = workflow(None)
    (dated,) = raw["flows"][0]["stages"][0]["tasks"][0]["lanes"][2]
    dated["sla"]["count"] = "working"

    async def check(w: World) -> None:
        await wd.follow_dates(w.ctx)
        was = await task(w, "dated")
        cal = workdays.WorkCalendar.of(doc(raw).org.calendar)
        await correct(w)
        with holiday(w, wd_next(cal)):
            async with somebody_else(w) as other, reassign.moving(other, w.case.id):
                assert await wd.follow_dates(w.ctx) == {"busy": 1}
                assert (await wd.follow_holidays(w.ctx))["busy"] == 1  # `worked`
                assert (await task(w, "dated"))["due"] == was["due"]
            assert await wd.follow_dates(w.ctx) == {"date_followed": 1}
            assert _at((await task(w, "dated"))["due"]) - _at(was["due"]) >= 2 * DAY
            assert (await wd.follow_holidays(w.ctx))["holiday_moved"] == 1
            assert await wd.follow_dates(w.ctx) + await wd.follow_holidays(w.ctx) == {}

    asyncio.run(_with_case(raw, check))


def test_a_date_that_moved_meanwhile_is_left_to_the_next_pass() -> None:
    """Worked out from a step somebody gave more time since."""

    async def check(w: World) -> None:
        step, real = await task(w, "worked"), reassign.moving

        @asynccontextmanager
        async def after_more_time(*args: Any) -> AsyncIterator[Any]:
            await w.op.set_task_due(step["id"], LATER)
            async with real(*args) as held:
                yield held

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(reassign, "moving", after_more_time)
            assert (await wd.adjust(w.ctx))["busy"] == 1
        assert _at((await task(w, "worked"))["due"]) == LATER

    asyncio.run(_with_case(workflow(None), check, adjusted=False))


def test_a_new_due_date_leaves_a_step_put_aside() -> None:
    async def check(w: World) -> None:
        step = await task(w, "plain")
        await w.op.set_follow_up(step["id"], LATER)
        await w.op.set_task_due(step["id"], LATER + DAY)
        now = await task(w, "plain")
        assert _at(now["due"]) == LATER + DAY and _at(now["followUp"]) == LATER

    asyncio.run(_with_case(workflow(None), check))


@pytest.mark.parametrize("breaks", ["taken", "unsaved"])
def test_a_restore_that_fails_lets_go_of_the_case(
    monkeypatch: pytest.MonkeyPatch, breaks: str
) -> None:
    """With one connection: what comes after a failure asks for it again."""

    async def fails(*_: Any, **__: Any) -> Any:
        raise RuntimeError("database down")

    async def check(w: World) -> None:
        await archived(w)
        with monkeypatch.context() as patch:
            patch.setattr(uniques, "recheck" if breaks == "taken" else "settle", fails)
            with pytest.raises(RuntimeError):
                await archives.restore_case(w.ctx, w.case.code, None, by=None)
        found = await w.op.find_instances({"businessKey": w.case.code})
        assert found and all(i["suspended"] for i in found)
        await archives.restore_case(w.ctx, w.case.code, None, by=None)
        assert not (await task(w, "plain"))["suspended"]

    asyncio.run(_with_case(workflow(None), check))
