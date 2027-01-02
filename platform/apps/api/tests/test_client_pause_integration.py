"""Pausing a client (issue 732) against a real database, engine and worker process:
`pytest -m integration` after dev-up.sh. On qsr, as `test_close_case_integration.py`."""

import asyncio
import os
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from datetime import date, datetime, timedelta
from typing import Any

import pytest

from zm_api.context import PlatformRegistry
from zm_worker import client_pauses
from zm_worker.__main__ import pauses_loop

from . import test_close_case_integration as base
from .conftest import eventually, with_flow_pages
from .test_close_case_integration import EXEC, World, env, flow, step, world  # noqa: F401
from .test_publish import engine_client, platform_sql, vault_sql

pytestmark = pytest.mark.integration

DUE = 15  # seconds: the approval and the wait step end inside the pause
WHO = {"who": [{"initiator": True}]}


def workflow(**_: Any) -> dict[str, Any]:
    late = step("check") | {
        "approval": {
            "chain": [
                {
                    "approver": {"department": "bd", "level": 2},
                    "sla": {
                        "due": f"PT{DUE}S",
                        "on_breach": {"after": "PT0S", "do": "approve", "reason": "late"},
                    },
                }
            ],
            "on_reject": "reject_case",
        }
    }
    typed = step("typed") | {
        "sla": {
            "due": {"field": "opening"},
            "on_breach": {"after": "PT0S", "do": "reject_case", "reason": "date passed"},
        }
    }
    wait = {"id": "cool_off", "name": "Cooling off", "wait": {"after": f"PT{DUE}S"}}
    plain = step("plain") | {"sla": {"due": "P2D"}}
    refund = step("refund") | {"sla": {"due": "P2D"}}
    runs_on = {"controls": {"hold": WHO | {"clock": "keep_running"}}}
    flows = [
        flow("late", [{"key": "a", "tasks": [late, step("sign")]}], "LA-{seq:4}"),
        flow("waits", [{"key": "a", "tasks": [step("visit"), wait, step("sign_2")]}], "WA-{seq:4}"),
        flow("stops", [{"key": "a", "tasks": [plain]}], "ST-{seq:4}") | {"controls": {"hold": WHO}},
        flow("runs", [{"key": "a", "tasks": [plain | {"id": "plain_2"}]}], "RU-{seq:4}") | runs_on,
        flow("typed", [{"key": "a", "tasks": [typed]}], "TY-{seq:4}"),
        flow(
            "clean",
            [
                {"key": "a", "tasks": [step("visit_2")], "cleanup": [refund]},
                {"key": "b", "after": ["a"], "tasks": [step("draw")]},
            ],
            "CL-{seq:4}",
        ),
    ]
    levels = [{"n": 1, "name": "Exec"}, {"n": 2, "name": "Head"}]
    rows = [[{"field": "site_name"}], [{"field": "opening"}]]
    return with_flow_pages(
        {
            "schema_version": 9,
            "org": {"departments": [{"key": "bd", "name": "BD", "levels": levels}]},
            "flows": flows,
            "fields": {
                "site_name": {"type": "text", "label": "Site name", "required": True},
                "opening": {"type": "date", "label": "Opening"},
            },
            "forms": {"start": {"sections": [{"key": "s", "title": "Site", "rows": rows}]}},
        }
    )


@pytest.fixture(scope="module", autouse=True)
def own_workflow() -> Iterator[None]:
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(base, "workflow", workflow)
        yield


@pytest.fixture(autouse=True)
def clean(own_workflow: None, world: World) -> Iterator[None]:  # noqa: F811
    """Each test has the worker to itself: no case of another, and a client people can use."""
    yield
    sql = "update platform.client_pauses set ended_at = now() where ended_at is null"
    asyncio.run(platform_sql(f"{sql} and client_id = :i", i=world.client_id))
    status(world, "ready")
    vault_sql("qsr", "delete from app.cases")
    with engine_client("qsr") as op:
        for i in op.get("process-instance", params={"rootProcessInstances": "true"}).json():
            op.delete(f"process-instance/{i['id']}")


WORKER = """
import asyncio, os, sys
from zm_api import case_controls
from zm_api.context import PlatformRegistry
from zm_worker import client_pauses

def patch(name, fault):
    if at := os.environ.get(name):
        setattr(case_controls, at, fault)

async def die(*_, **__):
    os._exit(9)

async def away(*_, **__):
    raise ConnectionError

async def one_pass():
    platform = PlatformRegistry().engine()
    for client in await client_pauses.paused_clients(platform):
        if client.slug == sys.argv[1]:
            await client_pauses.run_client(platform, client)

patch("DIES_BEFORE", die)
patch("AWAY", away)
asyncio.run(one_pass())
"""


def start_worker(w: World, **fault: str) -> subprocess.Popen[bytes]:
    """One pass in a process of its own; DIES_BEFORE: killed right before it calls that."""
    return subprocess.Popen([sys.executable, "-c", WORKER, w.slug], env={**os.environ, **fault})


def worker(w: World, **fault: str) -> None:
    assert start_worker(w, **fault).wait(timeout=60) == (9 if "DIES_BEFORE" in fault else 0)


def pause_row(w: World) -> dict[str, Any]:
    sql = "select * from platform.client_pauses where client_id = :i order by id desc limit 1"
    return asyncio.run(platform_sql(sql, i=w.client_id))[0]


def status(w: World, to: str | None = None) -> str:
    if to:
        sql = "update platform.clients set status = cast(:s as platform.client_status) where id=:i"
        asyncio.run(platform_sql(sql, s=to, i=w.client_id))
        w.http.app.state.resolver.forget(w.slug)  # type: ignore[attr-defined]
    sql = "select status::text from platform.clients where id = :i"
    return asyncio.run(platform_sql(sql, i=w.client_id))[0]["status"]


def pause(w: World) -> None:
    w.call("owner", "POST", "/revoke", json={"reason": "unpaid bill"})


def resume(w: World) -> None:
    w.call("owner", "POST", "/resume", 202)


def opened(w: World) -> None:
    assert status(w) == "ready"
    w.http.app.state.resolver.forget(w.slug)  # type: ignore[attr-defined]


def at(value: str) -> datetime:
    return datetime.strptime(value, "%Y-%m-%dT%H:%M:%S.%f%z")


def look(code: str) -> tuple[list[str], set[bool], dict[str, datetime]]:
    """The engine's view: open steps, whether its instances stand still, due dates and timers."""
    with engine_client("qsr") as op:
        found = op.get("process-instance", params={"businessKey": code}).json()
        steps = op.get("task", params={"processInstanceBusinessKey": code}).json()
        jobs = [
            j
            for i in found
            for j in op.get("job", params={"processInstanceId": i["id"], "timers": "true"}).json()
        ]
    dates = {t["id"]: at(t["due"]) for t in steps if t["due"]}
    dates |= {j["id"]: at(j["dueDate"]) for j in jobs if j["dueDate"]}
    return sorted(t["name"] for t in steps), {i["suspended"] for i in found}, dates


def controls(code: str) -> list[tuple[Any, ...]]:
    return vault_sql(
        "qsr",
        "select r.action, r.by_kind, r.at from app.case_controls r join app.cases c"
        " on c.id = r.case_id where c.code = %s order by r.at, r.id",
        code,
    )


def moved(before: dict[str, datetime], after: dict[str, datetime]) -> list[float]:
    return [(after[k] - v).total_seconds() for k, v in before.items() if k in after]


def test_nothing_happens_while_paused_and_each_date_moves_once_through_every_crash(
    world: World,  # noqa: F811
) -> None:
    w = world
    # the worker takes four at a time, oldest first: `runs`, which needs no stopping, comes after
    clean, free, waits, late = (w.start(f) for f in ("clean", "stops", "waits", "late"))
    stops, runs = w.start("stops"), w.start("runs")
    w.submit(clean, "Visit 2")
    eventually(lambda: look(clean)[0] == ["Draw"])
    w.close(clean)
    eventually(lambda: look(clean)[0] == ["Refund"])
    for code in (stops, runs):
        w.call("asha", "POST", f"/app/cases/{code}/hold", json={"reason": "landlord"})
    w.submit(waits, "Visit")
    w.submit(late, "Check")
    eventually(lambda: look(late)[2] and look(waits)[2])
    timed = time.monotonic()
    codes = [clean, free, waits, late, stops, runs]
    before = {c: look(c) for c in codes}

    pause(w)
    worker(w, DIES_BEFORE="_record")
    held = [c for c in codes if look(c)[1] == {True} and c not in (stops, runs)]
    stranded = [c for c in held if "owner" not in [r[1] for r in controls(c) if r[0] == "hold"]]
    assert stranded  # stopped, and nothing says so
    worker(w)
    row = pause_row(w)
    assert (row["reason"], row["total"], row["done"]) == ("unpaid bill", 6, 6)
    status(w, "ready")  # an API process that still has the old row in its cache
    started = w.start("runs")
    status(w, "revoked")
    worker(w)
    assert all(look(c)[1] == {True} for c in [*codes, started])
    time.sleep(max(0, DUE + 5 - (time.monotonic() - timed)))
    assert all(look(c)[0] == before[c][0] for c in codes)

    resume(w)
    worker(w, DIES_BEFORE="activate_case")  # the timers have moved, the case still stands still
    worker(w, DIES_BEFORE="_record")  # the case is awake, the resume isn't recorded
    assert status(w) == "revoked"
    worker(w)
    opened(w)
    for code in (clean, free, waits, late):
        steps, still, dates = look(code)
        ours = [r[2] for r in controls(code) if r[1] == "owner" and r[0] != "close"]
        stood = (ours[-1] - ours[0]).total_seconds()
        gaps = moved(before[code][2], dates)
        assert steps == before[code][0] and still == {False}
        # by the time up to the try that moved it: never twice
        assert gaps and all(stood / 2 < g <= stood + 1 for g in gaps), (code, stood, gaps)
    assert look(started)[1] == {False}
    for code in (stops, runs):
        assert look(code)[1] == {True} and look(code)[0] == before[code][0]
    went_on = [["Sign"], ["Sign 2"]]
    # an idle engine looks for due timers once a minute at worst
    eventually(lambda: [look(late)[0], look(waits)[0]] == went_on, wait=DUE + 65)
    assert [look(late)[0], look(waits)[0]] == went_on

    w.call("asha", "POST", f"/app/cases/{runs}/resume", json={})
    assert look(runs)[1] == {False}
    assert all(g > DUE for g in moved(before[runs][2], look(runs)[2]))  # stopped since the pause
    history = str(w.detail(late))
    assert "Workspace paused" in history and "unpaid bill" not in history


def test_two_workers_and_a_resume_pressed_while_pausing(world: World) -> None:  # noqa: F811
    w = world
    codes = [w.start("runs") for _ in range(30)]
    eventually(lambda: all(look(c)[2] for c in codes))
    before = {c: look(c)[2] for c in codes}
    pause(w)
    pausing = [start_worker(w), start_worker(w)]
    eventually(lambda: pause_row(w)["total"])
    resume(w)
    assert [p.wait(timeout=60) for p in pausing] == [0, 0]
    assert [p.wait(timeout=60) for p in [start_worker(w), start_worker(w)]] == [0, 0]
    worker(w)
    opened(w)
    for code in codes:
        _, still, dates = look(code)
        assert still == {False}
        assert [r[0] for r in controls(code)].count("resume") <= 1
        # the engine gets whole seconds, and a case may have stood still for less than one
        assert all(-1 < g < 60 for g in moved(before[code], dates)), (before[code], dates)


def test_a_resume_pressed_right_after_a_worker_died_leaves_no_case_behind(
    world: World,  # noqa: F811
) -> None:
    w = world
    code = w.start("runs")
    eventually(lambda: look(code)[2])
    pause(w)
    worker(w, DIES_BEFORE="_record")
    assert look(code)[1] == {True} and not controls(code)
    resume(w)  # before any pass could record it
    worker(w)
    opened(w)
    assert look(code)[1] == {False}
    assert [r[:2] for r in controls(code)] == [("hold", "owner"), ("resume", "owner")]


@pytest.mark.parametrize(
    ("by", "clock", "passes_first"),
    [("owner", "pause", True), ("owner", "pause", False), ("client", "keep_running", True)],
)
def test_a_case_that_runs_though_its_record_says_held_goes_on(
    world: World,  # noqa: F811
    by: str,
    clock: str,
    passes_first: bool,
) -> None:
    """A worker that stops while it saves the hold wakes the case, but the row may be there. A
    person's resume that died before its record looks the same."""
    w = world
    code = w.start("runs")
    eventually(lambda: look(code)[2])
    pause(w)
    vault_sql(
        "qsr",
        "insert into app.case_controls (case_id, action, by_kind, clock)"
        " select id, 'hold', %s, %s from app.cases where code = %s",
        by,
        clock,
        code,
    )
    if passes_first:
        worker(w)
        assert look(code)[1] == {True}
    resume(w)
    worker(w)
    opened(w)
    assert look(code)[1] == {False} and controls(code)[-1][0] == "resume"


def test_a_held_case_that_changed_flow_stays_on_hold(world: World) -> None:  # noqa: F811
    w = world
    code = w.start("runs")
    w.call("asha", "POST", f"/app/cases/{code}/hold", json={"reason": "landlord"})
    vault_sql(  # as `dropped` records it; it suspends the new instance
        "qsr",
        "insert into app.case_controls (case_id, action, by_kind)"
        " select id, 'change_flow', 'owner' from app.cases where code = %s",
        code,
    )
    pause(w)
    worker(w)
    resume(w)
    worker(w)
    opened(w)
    assert look(code)[1] == {True}


def test_pressing_either_button_during_the_deploy_leaves_no_client_stuck(
    world: World,  # noqa: F811
) -> None:
    """The API from before issue 732 changed the status alone."""
    w = world
    status(w, "revoked")
    resume(w)
    worker(w)
    assert status(w) == "ready"
    pause(w)
    status(w, "ready")
    pause(w)
    worker(w)
    resume(w)
    worker(w)
    opened(w)


def test_an_engine_that_is_away_is_shown_and_waited_for(world: World) -> None:  # noqa: F811
    w = world
    code = w.start("runs")
    eventually(lambda: look(code)[2])

    def both(act: str) -> None:
        worker(w, AWAY=act)
        shown = w.call("owner", "GET", "")["pause"]
        assert "ConnectionError" in shown["error"] and status(w) == "revoked"
        worker(w)

    pause(w)
    both("suspend_case")
    assert look(code)[1] == {True} and pause_row(w)["error"] is None
    resume(w)
    both("activate_case")
    assert look(code)[1] == {False} and pause_row(w)["error"] is None
    opened(w)


def test_a_typed_date_that_passes_during_the_pause_counts_right_after(
    world: World,  # noqa: F811
) -> None:
    w = world
    code = w.start("typed", opening=str(date.today() + timedelta(days=1)))
    eventually(lambda: look(code)[2])
    pause(w)
    worker(w)
    past = {"value": str(date.today() - timedelta(days=2)), "type": "String"}
    with engine_client("qsr") as op:  # time can't be moved, so the date is
        for i in op.get("process-instance", params={"businessKey": code}).json():
            op.put(f"process-instance/{i['id']}/variables/opening", json=past)
    worker(w)
    assert look(code)[0] == ["Typed"]
    resume(w)
    stop = threading.Event()  # the worker's own loop this time
    loop = threading.Thread(target=pauses_loop, args=(stop, 0.5))
    loop.start()
    eventually(lambda: status(w) == "ready")
    stop.set()
    loop.join(timeout=30)
    assert not loop.is_alive()
    opened(w)
    assert eventually(lambda: not look(code)[0], wait=30)
    assert w.detail(code)["status"] == "rejected"


def test_a_held_case_that_changed_flow_keeps_the_time_of_the_pause(world: World) -> None:  # noqa: F811
    """Its flow change ended the first hold's clock, so the pause has to stop it again."""
    w = world
    code = w.start("stops")
    eventually(lambda: look(code)[2])
    w.call("asha", "POST", f"/app/cases/{code}/hold", json={"reason": "landlord"})
    sql = (
        "insert into app.case_controls (case_id, action, by_kind)"
        " select id, 'change_flow', 'owner' from app.cases where code = %s"
    )
    vault_sql("qsr", sql, code)
    before = look(code)[2]
    pause(w)
    worker(w)
    time.sleep(3)
    resume(w)
    worker(w)
    opened(w)
    assert look(code)[1] == {True}
    w.call("asha", "POST", f"/app/cases/{code}/resume", json={"reason": "signed"})
    gaps = moved(before, look(code)[2])
    assert gaps and all(2 < g < 60 for g in gaps), gaps


def test_a_stage_that_stood_still_alone_goes_on_too(world: World) -> None:  # noqa: F811
    """The engine stopped it, but its answer was lost and Resume came before the next pass."""
    w = world
    code = w.start("stops")
    eventually(lambda: look(code)[2])
    pause(w)
    main = vault_sql("qsr", "select process_instance_id from app.cases where code = %s", code)[0][0]
    with engine_client("qsr") as op:
        found = op.get("process-instance", params={"businessKey": code}).json()
        stage = next(i["id"] for i in found if i["id"] != main)
        op.put(f"process-instance/{stage}/suspended", json={"suspended": True}).raise_for_status()
    assert look(code)[1] == {True, False}
    resume(w)
    worker(w)
    opened(w)
    assert look(code)[1] == {False}


def test_a_client_whose_cases_all_stand_still_is_left_alone(world: World) -> None:  # noqa: F811
    w = world
    w.start("stops")

    def watched() -> bool:
        async def read() -> bool:
            platform = PlatformRegistry()
            try:
                found = await client_pauses.paused_clients(platform.engine())
                return w.slug in [c.slug for c in found]
            finally:
                await platform.aclose()

        return asyncio.run(read())

    def change(what: str) -> None:
        sql = f"update platform.client_pauses set {what} where client_id = :i and ended_at is null"
        asyncio.run(platform_sql(sql, i=w.client_id))

    pause(w)
    change("at = now() - interval '1 hour'")
    assert watched()  # not counted yet
    worker(w)
    assert not watched()
    change("at = now()")
    assert watched()  # a start that was under way may still come
    change("at = now() - interval '1 hour', error = 'S-1: OperatonError'")
    assert watched()
    change("error = null")
    resume(w)
    assert watched()
    worker(w)
    opened(w)


def test_the_time_between_a_crash_and_the_next_pass_counts(world: World) -> None:  # noqa: F811
    """The case stood still from the moment the engine stopped it, not from when it was recorded."""
    w = world
    code = w.start("stops")
    eventually(lambda: look(code)[2])
    before = look(code)[2]
    pause(w)
    worker(w, DIES_BEFORE="_record")
    time.sleep(5)  # the worker is away
    worker(w, DIES_BEFORE="_record")  # and dies again as it finishes the hold
    worker(w)
    resume(w)
    worker(w)
    opened(w)
    gaps = moved(before, look(code)[2])
    assert gaps and all(4 < g < 60 for g in gaps), gaps


def test_a_case_that_changed_flow_while_paused_goes_on(world: World) -> None:  # noqa: F811
    """The move was under way as Pause was pressed. Nobody held the case but this pause, which has
    to hold it again, as the move ended its clock."""
    w = world
    code = w.start("stops")
    eventually(lambda: look(code)[2])
    pause(w)
    worker(w)
    sql = (
        "insert into app.case_controls (case_id, action, by_kind)"
        " select id, 'change_flow', 'owner' from app.cases where code = %s"
    )
    vault_sql("qsr", sql, code)
    worker(w)
    resume(w)
    worker(w)
    opened(w)
    assert look(code)[1] == {False}


def test_a_hold_cut_short_right_after_a_resume_is_still_a_hold(world: World) -> None:  # noqa: F811
    """The engine's clock and the database's differ a little: by them the resume came last."""
    w = world
    code = w.start("stops")
    pause(w)
    worker(w, DIES_BEFORE="_record")
    vault_sql(
        "qsr",
        "insert into app.case_controls (case_id, action, by_kind)"
        " select id, 'resume', 'client' from app.cases where code = %s",
        code,
    )
    worker(w)
    resume(w)
    worker(w)
    opened(w)
    assert look(code)[1] == {False}
