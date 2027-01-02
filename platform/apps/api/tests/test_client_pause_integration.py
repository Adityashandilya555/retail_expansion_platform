"""Pausing a client (issue 732) against a real database, engine and worker process:
`pytest -m integration` after dev-up.sh. On qsr, as `test_close_case_integration.py`."""

import asyncio
import os
import subprocess
import sys
import time
from collections.abc import Iterator
from datetime import date, datetime, timedelta
from typing import Any

import pytest

from zm_api import case_controls
from zm_worker import client_pauses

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


WORKER = """
import os
from zm_api import case_controls
from zm_worker import client_pauses

if name := os.environ.get("DIES_BEFORE"):
    async def die(*_, **__):
        os._exit(9)
    setattr(case_controls, name, die)
client_pauses.run_once()
"""


def start_worker(dies_before: str = "") -> subprocess.Popen[bytes]:
    """One pass in a process of its own, killed right before it calls `dies_before`."""
    return subprocess.Popen(
        [sys.executable, "-c", WORKER], env={**os.environ, "DIES_BEFORE": dies_before}
    )


def worker(dies_before: str = "") -> None:
    assert start_worker(dies_before).wait(timeout=60) == (9 if dies_before else 0)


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
    worker(dies_before="_record")
    held = [c for c in codes if look(c)[1] == {True} and c not in (stops, runs)]
    stranded = [c for c in held if "owner" not in [r[1] for r in controls(c) if r[0] == "hold"]]
    assert stranded  # stopped, and nothing says so
    worker()
    row = pause_row(w)
    assert (row["reason"], row["total"], row["done"]) == ("unpaid bill", 6, 6)
    status(w, "ready")  # an API process that still has the old row in its cache
    started = w.start("runs")
    status(w, "revoked")
    worker()
    assert all(look(c)[1] == {True} for c in [*codes, started])
    time.sleep(max(0, DUE + 5 - (time.monotonic() - timed)))
    assert all(look(c)[0] == before[c][0] for c in codes)

    resume(w)
    worker(dies_before="activate_case")  # the timers have moved, the case still stands still
    worker(dies_before="_record")  # the case is awake, the resume isn't recorded
    assert status(w) == "revoked"
    worker()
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
    pausing = [start_worker(), start_worker()]
    eventually(lambda: pause_row(w)["total"])
    resume(w)
    assert [p.wait(timeout=60) for p in pausing] == [0, 0]
    assert [p.wait(timeout=60) for p in [start_worker(), start_worker()]] == [0, 0]
    worker()
    opened(w)
    for code in codes:
        _, still, dates = look(code)
        assert still == {False}
        assert [r[0] for r in controls(code)].count("resume") <= 1
        assert all(0 <= g < 60 for g in moved(before[code], dates))


def test_an_engine_that_is_away_is_shown_and_waited_for(
    world: World,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    w = world
    code = w.start("runs")
    eventually(lambda: look(code)[2])

    async def away(*_: Any, **__: Any) -> None:
        raise ConnectionError

    def both(act: str) -> None:
        with monkeypatch.context() as mp:
            mp.setattr(case_controls, act, away)
            client_pauses.run_once()
        shown = w.call("owner", "GET", "")["pause"]
        assert "ConnectionError" in shown["error"] and status(w) == "revoked"
        client_pauses.run_once()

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
    worker()
    past = {"value": str(date.today() - timedelta(days=2)), "type": "String"}
    with engine_client("qsr") as op:  # time can't be moved, so the date is
        for i in op.get("process-instance", params={"businessKey": code}).json():
            op.put(f"process-instance/{i['id']}/variables/opening", json=past)
    worker()
    assert look(code)[0] == ["Typed"]
    resume(w)
    worker()
    opened(w)
    assert eventually(lambda: not look(code)[0], wait=30)
    assert w.detail(code)["status"] == "rejected"
